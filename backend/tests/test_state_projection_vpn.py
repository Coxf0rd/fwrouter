from __future__ import annotations

import pytest

from fwrouter_api.services.state_projection import build_vpn_state_projection
from fwrouter_api.services.state_snapshot import StateSnapshot


def _register_custom_vpn(monkeypatch, *, adapter_id="custom-health-test", capabilities=None, operations=None, resolver=None):
    from fwrouter_api.services.runtime_adapters import (
        RUNTIME_CAPABILITY_HEALTH,
        RUNTIME_ROLE_VPN_DATAPLANE,
        RuntimeAdapterRegistration,
        register_runtime_adapter,
        registered_runtime_adapters,
    )

    monkeypatch.setattr(
        "fwrouter_api.services.runtime_adapters._RUNTIME_ADAPTER_REGISTRY",
        list(registered_runtime_adapters()),
    )
    descriptor_resolver = resolver or (
        lambda: {
            "role": RUNTIME_ROLE_VPN_DATAPLANE,
            "adapter_id": adapter_id,
            "lifecycle_mode": "external",
            "ready": True,
            "source": {"connection_id": "custom-connection", "endpoint": "secret.example"},
        }
    )
    register_runtime_adapter(
        RuntimeAdapterRegistration(
            role=RUNTIME_ROLE_VPN_DATAPLANE,
            adapter_id=adapter_id,
            capabilities=frozenset(capabilities if capabilities is not None else {RUNTIME_CAPABILITY_HEALTH}),
            priority=200,
            replacement_targets=frozenset({"mihomo"}),
            resolver=descriptor_resolver,
            operations_factory=lambda _descriptor: operations,
        )
    )


def test_unconfigured_vpn_projection_does_not_probe_or_fabricate_health(monkeypatch) -> None:
    from fwrouter_api.db.connection import db_session

    with db_session() as connection:
        connection.execute("DELETE FROM modules WHERE module_name IN ('vpn', 'xray')")
    calls = {"health": 0}

    def forbidden_health(_adapter):
        calls["health"] += 1
        raise AssertionError("unconfigured VPN must not be probed")

    monkeypatch.setattr("fwrouter_api.services.state_projection._safe_health", forbidden_health)

    vpn = build_vpn_state_projection()["vpn"]

    assert calls["health"] == 0
    assert vpn["observation"]["state"] == "not_configured"
    assert vpn["observation"]["source"] == "configuration"
    assert vpn["observation"]["observed_at"] is None
    assert vpn["reconcile"]["state"] == "not_applicable"
    assert vpn["projection"]["state"] == "unknown"
    assert vpn["projection"]["severity"] == "none"
    assert vpn["intent"]["mode"] is None
    assert vpn["intent"]["source"] == "configuration"
    assert vpn["intent"]["mode"] is None
    assert vpn["intent"]["source"] == "configuration"


@pytest.mark.parametrize("selective_default", ["direct", "vpn"])
def test_core_only_selective_readback_keeps_unavailable_vpn_distinct_from_peer_health(
    monkeypatch, selective_default,
) -> None:
    from _test_support import database_table_diff, database_table_snapshot
    from fwrouter_api.adapters import mihomo
    from fwrouter_api.db.connection import db_session
    from fwrouter_api.routes.state import get_state_vpn_endpoint
    from fwrouter_api.services import external_vpn, modules
    from fwrouter_api.services.reconcile import VpnReconciler, _summarize

    monkeypatch.setattr(modules, "MANAGED_INSTALL_MARKERS", {})
    with db_session() as connection:
        connection.execute("DELETE FROM modules WHERE module_name IN ('vpn', 'xray')")
        connection.execute("DELETE FROM external_connections")
        connection.execute("DELETE FROM subjects")
        connection.execute("DELETE FROM routing_global_state")
        connection.execute(
            "INSERT INTO servers (server_id, server_name, inventory_state) VALUES ('selected-only', 'Selected', 'active')"
        )
        connection.execute(
            """INSERT INTO routing_global_state (
                id, desired_mode, applied_mode, selective_default, server_mode, active_auto_server_id, apply_state
            ) VALUES (1, 'selective', 'selective', ?, 'auto', 'selected-only', 'clean')""",
            (selective_default,),
        )

    calls = {"mihomo": 0, "external": 0}

    def forbidden_health():
        calls["mihomo"] += 1
        pytest.fail("an unavailable managed adapter must not be probed")

    def forbidden_external(_module):
        calls["external"] += 1
        pytest.fail("no external VPN is registered")

    monkeypatch.setattr(mihomo.DEFAULT_MIHOMO_ADAPTER, "health", forbidden_health)
    monkeypatch.setattr(external_vpn, "_external_vpn_runtime_ready", forbidden_external)
    before = database_table_snapshot()
    assert not before["server_ping_state"]

    snapshot = StateSnapshot(force_refresh=True)
    assert snapshot.vpn_policy_requires_runtime() is True
    assert snapshot.vpn_not_configured() is False
    model, health = snapshot.vpn_dataplane_health_observation()
    assert model.runtime_state == mihomo.MihomoRuntimeState.UNKNOWN
    assert health["runtime_state"] == "unknown"
    assert health["readiness"] == "unavailable"
    assert health["checked_at"] is None
    assert health["active_server_id"] is None

    vpn_item = build_vpn_state_projection(snapshot=snapshot)["vpn"]
    result = VpnReconciler(snapshot=snapshot, projection=vpn_item).check()
    assert result.observed_state["runtime_state"] == "unknown"
    assert result.observed_state["active_server_id"] is None
    assert (result.reconcile_state, result.reason) == ("unknown", "runtime_unverified")
    assert _summarize([result])["healthy"] == 0

    # A missing local dependency degrades the policy, not the selected remote peer.
    response = get_state_vpn_endpoint()
    assert response.ok is True
    assert response.data["vpn"] == vpn_item
    observation = vpn_item["observation"]
    assert observation["state"] == "unknown"
    assert observation["observed_at"] is None
    assert observation["evidence"]["health"] == health
    assert observation["evidence"]["routing"]["selective_default"] == selective_default
    assert vpn_item["intent"]["mode"] == "selective"
    assert vpn_item["reconcile"]["state"] == "runtime_drift"
    assert vpn_item["reconcile"]["reason_code"] == "VPN_ADAPTER_UNAVAILABLE"
    assert vpn_item["projection"]["state"] == "degraded"
    assert vpn_item["projection"]["severity"] == "warning"
    assert vpn_item["effective"]["active_server_id"] is None
    peers = vpn_item["effective"]["server_health"]
    assert peers["active"] is None
    assert peers["selected"]["server_id"] == "selected-only"
    assert peers["selected"]["health_status"] is None
    assert peers["selected"]["checked_at"] is None
    assert snapshot.probe_counts.get("mihomo_health_model", 0) == 0
    assert calls == {"mihomo": 0, "external": 0}
    after = database_table_snapshot()
    assert after == before, database_table_diff(before, after)


def test_module_runtime_context_skips_unconfigured_vpn_probe_but_checks_core(monkeypatch) -> None:
    from fwrouter_api.adapters.mihomo import MihomoRuntimeState
    from fwrouter_api.db.connection import db_session
    from fwrouter_api.services import state_projection

    with db_session() as connection:
        connection.execute("DELETE FROM modules WHERE module_name IN ('vpn', 'xray')")

    calls = {"health": 0, "core": 0}

    def forbidden_health(_adapter):
        calls["health"] += 1
        raise AssertionError("unconfigured VPN must not be probed")

    def core_probe(**kwargs):
        calls["core"] += 1
        assert kwargs["mihomo_health"].runtime_state == MihomoRuntimeState.NOT_CONFIGURED
        return {"traffic_enforcement_guaranteed": False, "enforcement_level": "owned_table_missing"}

    monkeypatch.setattr(state_projection, "_safe_health", forbidden_health)
    monkeypatch.setattr(state_projection, "build_runtime_enforcement_state", core_probe)

    context = state_projection._module_runtime_context()

    assert calls == {"health": 0, "core": 1}
    assert context["vpn"]["observed_state"] == "not_configured"
    assert context["vpn"]["source"] == "configuration"
    assert context["vpn"]["observed_at"] is None


def test_vpn_projection_uses_canonical_runtime_identity(monkeypatch) -> None:
    snapshot = StateSnapshot()
    monkeypatch.setattr(snapshot, "module", lambda _name: {"module_name": "vpn", "desired_state": "enabled"})
    monkeypatch.setattr(
        snapshot,
        "routing_global_state",
        lambda: {"desired_mode": "vpn", "server_mode": "auto", "active_auto_server_id": "canonical-server"},
    )
    monkeypatch.setattr(
        snapshot,
        "mihomo_health",
        lambda: {"runtime_state": "running", "active_server_id": "mihomo-selector-target"},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.state_projection._server_id_for_runtime_target",
        lambda target: "canonical-server" if target == "mihomo-selector-target" else target,
    )
    monkeypatch.setattr(
        "fwrouter_api.services.state_projection._read_server_runtime_summary_readonly",
        lambda server_id: {"server_id": server_id} if server_id else {},
    )

    vpn = build_vpn_state_projection(snapshot=snapshot)["vpn"]

    assert vpn["observation"]["evidence"]["server_health"]["active_matches_selected"] is True
    assert vpn["observation"]["evidence"]["server_health"]["active"] == {"server_id": "canonical-server"}
    assert vpn["effective"]["active_server_id"] == "mihomo-selector-target"


def test_custom_vpn_health_uses_selected_operations_without_bundled_probe(monkeypatch) -> None:
    from types import SimpleNamespace

    from fwrouter_api.adapters import mihomo

    from fwrouter_api.db.connection import db_session

    with db_session() as connection:
        connection.execute("DELETE FROM modules WHERE module_name IN ('vpn', 'xray')")
        connection.execute("DELETE FROM routing_global_state")
        connection.execute("DELETE FROM subjects")
    operations = SimpleNamespace(
        health=lambda: SimpleNamespace(
            runtime_state="running", active_server_id="custom-canonical-id", message="safe", details={}
        )
    )
    _register_custom_vpn(monkeypatch, adapter_id="mihomo", operations=operations)
    monkeypatch.setattr(mihomo.DEFAULT_MIHOMO_ADAPTER, "health", lambda: (_ for _ in ()).throw(AssertionError("bundled health called")))

    observation = StateSnapshot().mihomo_health()

    assert observation["runtime_state"] == "running"
    assert observation["active_server_id"] == "custom-canonical-id"
    assert observation["adapter_id"] == "mihomo"
    assert observation["source"] == "runtime_adapter:mihomo"
    assert observation["checked_at"] is not None
    assert "secret.example" not in str(observation)


@pytest.mark.parametrize("adapter_id", ["mihomo", "external_vpn_module", "custom-egress"])
def test_summary_and_preflight_never_borrow_a_replaced_vpn_owner(monkeypatch, adapter_id, isolated_host_observations):
    from types import SimpleNamespace

    from fwrouter_api.adapters import mihomo
    from fwrouter_api.services import dataplane_global, runtime

    def unexpected_probe():
        pytest.fail("the bundled controller no longer owns this observation")

    monkeypatch.setattr(mihomo.DEFAULT_MIHOMO_ADAPTER, "health", unexpected_probe)
    operations = SimpleNamespace(health=lambda: SimpleNamespace(runtime_state="running", active_server_id="selected"))
    _register_custom_vpn(monkeypatch, adapter_id=adapter_id, operations=operations)
    summary = runtime._build_runtime_summary()
    assert summary["mihomo"]["adapter"] == adapter_id
    assert summary["mihomo"]["active_server_id"] == "selected"
    assert "secret.example" not in repr(summary)
    preflight = dataplane_global.build_global_preflight(routing={"desired_mode": "vpn"})
    assert preflight["can_enforce_global_vpn"] is False
    assert preflight["vpn_adapter"]["adapter"] == adapter_id
    assert "secret.example" not in repr(preflight)


def test_ready_external_adapter_is_not_reported_functionally_running(monkeypatch) -> None:
    from fwrouter_api.adapters import mihomo
    from fwrouter_api.db.connection import db_session
    from fwrouter_api.services.external_connections_registry import upsert_external_connection_record

    with db_session() as connection:
        connection.execute("DELETE FROM modules WHERE module_name IN ('vpn', 'xray')")
        connection.execute("DELETE FROM routing_global_state")
        connection.execute("DELETE FROM subjects")
        connection.execute(
            """INSERT INTO modules (module_name, desired_state, lifecycle_mode, runtime_state, apply_state, error_code)
               VALUES ('vpn', 'enabled', 'managed', 'failed', 'failed', 'MIHOMO_OLD_FAILURE')"""
        )
    upsert_external_connection_record(
        {
            "connection_id": "external-ready",
            "system_id": "external-ready",
            "label": "External ready",
            "connection_type": "external_vpn_module",
            "runtime_type": "provider-a",
            "replacement_target": "mihomo",
            "endpoints": {"tcp_redir_port": "16080", "udp_tproxy_port": "16081", "healthcheck_url": "http://secret.example/health"},
        }
    )
    monkeypatch.setattr("fwrouter_api.services.external_vpn._external_vpn_runtime_ready", lambda _module: True)
    monkeypatch.setattr(mihomo.DEFAULT_MIHOMO_ADAPTER, "health", lambda: (_ for _ in ()).throw(AssertionError("bundled health called")))

    observation = StateSnapshot().mihomo_health()

    assert observation["runtime_state"] == "unknown"
    assert observation["readiness"] == "ready"
    assert observation["checked_at"] is None
    assert observation["active_server_id"] is None
    assert "secret.example" not in str(observation)

    vpn = build_vpn_state_projection(snapshot=StateSnapshot())["vpn"]
    assert vpn["projection"]["state"] != "failed"
    assert vpn["execution"]["error_code"] is None
    assert "MIHOMO_OLD_FAILURE" not in str(vpn)


def test_unknown_external_health_does_not_skip_core_live_readback(monkeypatch) -> None:
    from fwrouter_api.adapters import mihomo
    from fwrouter_api.db.connection import db_session
    from fwrouter_api.services import state_snapshot
    from fwrouter_api.services.external_connections_registry import upsert_external_connection_record

    with db_session() as connection:
        connection.execute("DELETE FROM modules WHERE module_name IN ('vpn', 'xray')")
        connection.execute("DELETE FROM routing_global_state")
        connection.execute("DELETE FROM subjects")
    upsert_external_connection_record(
        {
            "connection_id": "external-core-check",
            "system_id": "external-core-check",
            "label": "External Core check",
            "connection_type": "external_vpn_module",
            "runtime_type": "provider-a",
            "replacement_target": "mihomo",
            "endpoints": {"tcp_redir_port": "16080", "udp_tproxy_port": "16081"},
        }
    )
    monkeypatch.setattr("fwrouter_api.services.external_vpn._external_vpn_runtime_ready", lambda _module: True)
    monkeypatch.setattr(mihomo.DEFAULT_MIHOMO_ADAPTER, "health", lambda: (_ for _ in ()).throw(AssertionError("bundled health called")))
    calls = {}
    monkeypatch.setattr(state_snapshot, "read_live_dataplane_payload", lambda: {"live": "core-policy"})

    def enforcement(**kwargs):
        calls.update(kwargs)
        return {"traffic_enforcement_guaranteed": False}

    monkeypatch.setattr(state_snapshot, "build_runtime_enforcement_state", enforcement)

    assert StateSnapshot().runtime_enforcement() == {"traffic_enforcement_guaranteed": False}
    assert calls["live_payload"] == {"live": "core-policy"}
    assert calls["mihomo_health"].runtime_state.value == "unknown"


def test_custom_vpn_without_declared_health_capability_is_unknown_without_probe(monkeypatch) -> None:
    from types import SimpleNamespace

    calls = {"health": 0}

    def health():
        calls["health"] += 1
        return SimpleNamespace(runtime_state="running")

    _register_custom_vpn(
        monkeypatch,
        capabilities={"transparent_proxy"},
        operations=SimpleNamespace(health=health),
    )

    observation = StateSnapshot().mihomo_health()

    assert observation["runtime_state"] == "unknown"
    assert observation["checked_at"] is None
    assert observation["health_capable"] is False
    assert calls["health"] == 0


@pytest.mark.parametrize("declared", [{"health": False}, ["health", None], "health", 42])
def test_malformed_runtime_capabilities_cannot_authorize_health(monkeypatch, declared) -> None:
    from types import SimpleNamespace
    from fwrouter_api.services import state_snapshot

    def unexpected_health():
        pytest.fail("invalid capability declaration must not authorize a health probe")

    _register_custom_vpn(monkeypatch, operations=SimpleNamespace(health=unexpected_health))
    select = state_snapshot.active_runtime_adapter_selection

    def malformed_selection(role):
        adapter, registration = select(role)
        return {**adapter, "capabilities": declared}, registration

    monkeypatch.setattr(state_snapshot, "active_runtime_adapter_selection", malformed_selection)
    observation = StateSnapshot().mihomo_health()
    assert observation["runtime_state"] == "unknown"
    assert observation["health_capable"] is False
    assert observation["checked_at"] is None


def test_unready_custom_vpn_is_unknown_without_probe(monkeypatch) -> None:
    from types import SimpleNamespace

    from fwrouter_api.services.runtime_adapters import RUNTIME_CAPABILITY_HEALTH

    calls = {"health": 0}

    def health():
        calls["health"] += 1
        return SimpleNamespace(runtime_state="running")

    _register_custom_vpn(
        monkeypatch,
        capabilities={RUNTIME_CAPABILITY_HEALTH},
        operations=SimpleNamespace(health=health),
        resolver=lambda: {
            "role": "vpn_dataplane",
            "adapter_id": "custom-health-test",
            "lifecycle_mode": "external",
            "ready": False,
            "source": {},
        },
    )

    observation = StateSnapshot().mihomo_health()

    assert observation["runtime_state"] == "unknown"
    assert observation["checked_at"] is None
    assert calls["health"] == 0


def test_custom_vpn_health_reuses_cache_and_force_bypasses_it(monkeypatch) -> None:
    from types import SimpleNamespace

    from fwrouter_api.services.live_probe_cache import clear_live_probe_cache

    clear_live_probe_cache()
    calls = {"health": 0}

    def health():
        calls["health"] += 1
        return SimpleNamespace(runtime_state="running")

    _register_custom_vpn(monkeypatch, operations=SimpleNamespace(health=health))

    StateSnapshot().mihomo_health()
    StateSnapshot().mihomo_health()
    assert calls["health"] == 1

    StateSnapshot(force_refresh=True).mihomo_health()
    assert calls["health"] == 2


def test_custom_health_read_model_and_selector_share_typed_cache_contract(monkeypatch) -> None:
    from types import SimpleNamespace

    from fwrouter_api.services.live_probe_cache import clear_live_probe_cache, get_readonly_mihomo_health

    clear_live_probe_cache()
    calls = {"health": 0}

    def health():
        calls["health"] += 1
        return SimpleNamespace(
            runtime_state="running", active_server_id="custom-id", message="safe", details={"private": "token-value"}
        )

    operations = SimpleNamespace(health=health)
    _register_custom_vpn(monkeypatch, adapter_id="shared-health-cache", operations=operations)
    selector_first = get_readonly_mihomo_health(operations)

    observation = StateSnapshot().mihomo_health()

    assert calls["health"] == 1
    assert observation["runtime_state"] == "running"
    assert observation["checked_at"] is None
    assert "token-value" not in str(observation)
    assert get_readonly_mihomo_health(operations) is selector_first

    clear_live_probe_cache()
    read_model_first = StateSnapshot().mihomo_health()
    selector_result = get_readonly_mihomo_health(operations)
    assert calls["health"] == 2
    assert selector_result.runtime_state == "running"
    assert selector_result.active_server_id == read_model_first["active_server_id"]


def test_same_snapshot_observes_reregistration_of_same_adapter_id(monkeypatch) -> None:
    from types import SimpleNamespace

    from fwrouter_api.services.runtime_adapters import (
        RUNTIME_CAPABILITY_HEALTH,
        RUNTIME_ROLE_VPN_DATAPLANE,
        RuntimeAdapterRegistration,
        register_runtime_adapter,
    )

    first_ops = SimpleNamespace(health=lambda: SimpleNamespace(runtime_state="running", active_server_id="first"))
    second_ops = SimpleNamespace(health=lambda: SimpleNamespace(runtime_state="failed", active_server_id="second"))
    _register_custom_vpn(monkeypatch, adapter_id="same-id", operations=first_ops)
    snapshot = StateSnapshot(force_refresh=True)
    first = snapshot.mihomo_health()
    assert first["runtime_state"] == "running"

    register_runtime_adapter(
        RuntimeAdapterRegistration(
            role=RUNTIME_ROLE_VPN_DATAPLANE,
            adapter_id="same-id",
            capabilities=frozenset({RUNTIME_CAPABILITY_HEALTH}),
            priority=200,
            replacement_targets=frozenset({"mihomo"}),
            resolver=lambda: {
                "role": RUNTIME_ROLE_VPN_DATAPLANE,
                "adapter_id": "same-id",
                "lifecycle_mode": "external",
                "ready": True,
                "source": {"connection_id": "replacement"},
            },
            operations_factory=lambda _descriptor: second_ops,
        )
    )

    second = snapshot.mihomo_health()

    assert second["runtime_state"] == "failed"
    assert second["active_server_id"] == "second"


def test_custom_vpn_failed_health_is_preserved_and_probe_errors_are_redacted(monkeypatch) -> None:
    from types import SimpleNamespace

    failed_ops = SimpleNamespace(health=lambda: SimpleNamespace(runtime_state="failed", message="private endpoint"))
    _register_custom_vpn(monkeypatch, adapter_id="custom-failed", operations=failed_ops)
    failed = StateSnapshot(force_refresh=True).mihomo_health()
    assert failed["runtime_state"] == "failed"
    assert failed["error_code"] == "RUNTIME_HEALTH_FAILED"
    assert failed["checked_at"] is not None
    assert "private endpoint" not in str(failed)

    from fwrouter_api.services.runtime_adapters import (
        RUNTIME_CAPABILITY_HEALTH,
        RUNTIME_ROLE_VPN_DATAPLANE,
        RuntimeAdapterRegistration,
        register_runtime_adapter,
    )

    error_ops = SimpleNamespace(health=lambda: (_ for _ in ()).throw(RuntimeError("secret=token-value")))
    register_runtime_adapter(
        RuntimeAdapterRegistration(
            role=RUNTIME_ROLE_VPN_DATAPLANE,
            adapter_id="custom-failed",
            capabilities=frozenset({RUNTIME_CAPABILITY_HEALTH}),
            priority=200,
            replacement_targets=frozenset({"mihomo"}),
            resolver=lambda: {
                "role": RUNTIME_ROLE_VPN_DATAPLANE,
                "adapter_id": "custom-failed",
                "lifecycle_mode": "external",
                "ready": True,
                "source": {},
            },
            operations_factory=lambda _descriptor: error_ops,
        )
    )
    redacted = StateSnapshot(force_refresh=True).mihomo_health()
    assert redacted["runtime_state"] == "unknown"
    assert redacted["error_code"] == "RUNTIME_HEALTH_PROBE_FAILED"
    assert redacted["checked_at"] is not None
    assert "token-value" not in str(redacted)


def test_custom_active_server_id_is_not_mihomo_normalized(monkeypatch) -> None:
    from types import SimpleNamespace

    from fwrouter_api.db.connection import db_session

    with db_session() as connection:
        connection.execute(
            "INSERT INTO servers (server_id, server_name, inventory_state) VALUES ('custom-canonical-id', 'Custom', 'active')"
        )
        connection.execute(
            """INSERT INTO routing_global_state (
                id, desired_mode, applied_mode, selective_default, server_mode,
                active_auto_server_id, apply_state
            ) VALUES (1, 'vpn', 'vpn', 'direct', 'auto', 'custom-canonical-id', 'clean')
            ON CONFLICT(id) DO UPDATE SET desired_mode='vpn', active_auto_server_id='custom-canonical-id'"""
        )
    _register_custom_vpn(
        monkeypatch,
        operations=SimpleNamespace(
            health=lambda: SimpleNamespace(runtime_state="running", active_server_id="custom-canonical-id")
        ),
    )
    monkeypatch.setattr(
        "fwrouter_api.services.state_projection._server_id_for_runtime_target",
        lambda _target: (_ for _ in ()).throw(AssertionError("custom ID must not use Mihomo normalization")),
    )
    monkeypatch.setattr(
        "fwrouter_api.services.state_projection._read_server_runtime_summary_readonly",
        lambda server_id: {"server_id": server_id} if server_id else {},
    )

    vpn = build_vpn_state_projection(snapshot=StateSnapshot())["vpn"]

    assert vpn["effective"]["active_server_id"] == "custom-canonical-id"
    assert vpn["observation"]["evidence"]["server_health"]["active_matches_selected"] is True


def test_custom_malformed_active_target_is_unknown_without_echo(monkeypatch) -> None:
    from types import SimpleNamespace

    secret_target = {"target": "secret-token-value"}
    _register_custom_vpn(
        monkeypatch,
        operations=SimpleNamespace(
            health=lambda: SimpleNamespace(runtime_state="running", active_server_id=secret_target)
        ),
    )

    observation = StateSnapshot(force_refresh=True).mihomo_health()

    assert observation["runtime_state"] == "unknown"
    assert observation["active_server_id"] is None
    assert observation["error_code"] == "RUNTIME_HEALTH_RESPONSE_INVALID"
    assert "secret-token-value" not in str(observation)


@pytest.mark.parametrize(
    ("server_mode", "auto_id", "selected_id"),
    [("fixed", None, "selected-id"), ("fixed", "auto-id", "selected-id"), ("auto", "auto-id", "auto-id")],
)
def test_custom_actual_selector_mismatch_is_reported_as_drift(monkeypatch, server_mode, auto_id, selected_id) -> None:
    from types import SimpleNamespace

    from fwrouter_api.db.connection import db_session

    with db_session() as connection:
        connection.execute(
            "INSERT INTO servers (server_id, server_name, inventory_state) VALUES ('selected-id', 'Selected', 'active')"
        )
        connection.execute(
            "INSERT INTO servers (server_id, server_name, inventory_state) VALUES ('observed-id', 'Observed', 'active')"
        )
        connection.execute(
            "INSERT INTO servers (server_id, server_name, inventory_state) VALUES ('auto-id', 'Auto', 'active')"
        )
        connection.execute(
            """INSERT INTO routing_global_state (
                id, desired_mode, applied_mode, selective_default, server_mode,
                desired_fixed_server_id, active_auto_server_id, apply_state
            ) VALUES (1, 'vpn', 'vpn', 'direct', ?, 'selected-id', ?, 'clean')""",
            (server_mode, auto_id),
        )
    _register_custom_vpn(
        monkeypatch,
        operations=SimpleNamespace(
            health=lambda: SimpleNamespace(runtime_state="running", active_server_id="observed-id")
        ),
    )
    monkeypatch.setattr(
        "fwrouter_api.services.state_projection._read_server_runtime_summary_readonly",
        lambda server_id: {"server_id": server_id} if server_id else {},
    )

    vpn = build_vpn_state_projection(snapshot=StateSnapshot())["vpn"]

    assert vpn["intent"]["target_id"] == selected_id
    assert vpn["intent"]["details"]["selected_server_id"] == selected_id
    assert vpn["effective"]["active_server_id"] == "observed-id"
    assert vpn["effective"]["fallback_state"].get("auto_server_id") == auto_id
    assert vpn["observation"]["evidence"]["server_health"]["active_matches_selected"] is False
    assert vpn["reconcile"]["state"] == "runtime_drift"
    assert vpn["reconcile"]["reason_code"] == "VPN_SELECTED_SERVER_MISMATCH"


def test_registration_switch_during_health_does_not_publish_stale_observation(monkeypatch) -> None:
    from types import SimpleNamespace

    from fwrouter_api.services.runtime_adapters import (
        RUNTIME_CAPABILITY_HEALTH,
        RUNTIME_ROLE_VPN_DATAPLANE,
        RuntimeAdapterRegistration,
        register_runtime_adapter,
    )

    replacement = SimpleNamespace(health=lambda: SimpleNamespace(runtime_state="running", active_server_id="new"))

    def switch_registration():
        register_runtime_adapter(
            RuntimeAdapterRegistration(
                role=RUNTIME_ROLE_VPN_DATAPLANE,
                adapter_id="switching-custom",
                capabilities=frozenset({RUNTIME_CAPABILITY_HEALTH}),
                priority=201,
                replacement_targets=frozenset({"mihomo"}),
                resolver=lambda: {
                    "role": RUNTIME_ROLE_VPN_DATAPLANE,
                    "adapter_id": "switching-custom",
                    "lifecycle_mode": "external",
                    "ready": True,
                    "source": {"connection_id": "new-connection"},
                },
                operations_factory=lambda _descriptor: replacement,
            )
        )
        return SimpleNamespace(runtime_state="running", active_server_id="old")

    _register_custom_vpn(
        monkeypatch,
        adapter_id="switching-custom",
        operations=SimpleNamespace(health=switch_registration),
    )

    observation = StateSnapshot(force_refresh=True).mihomo_health()

    assert observation["runtime_state"] == "unknown"
    assert observation["active_server_id"] is None
    assert observation["checked_at"] is None
    assert "changed during" in observation["message"]


def test_operations_handle_change_during_health_invalidates_observation(monkeypatch) -> None:
    from types import SimpleNamespace

    from fwrouter_api.services.runtime_adapters import (
        RUNTIME_CAPABILITY_HEALTH,
        RUNTIME_ROLE_VPN_DATAPLANE,
        RuntimeAdapterRegistration,
        register_runtime_adapter,
        registered_runtime_adapters,
    )

    replacement = SimpleNamespace(health=lambda: SimpleNamespace(runtime_state="running", active_server_id="new"))
    current_operations: list[object] = []

    def switch_handle():
        current_operations[0] = replacement
        return SimpleNamespace(runtime_state="running", active_server_id="old")

    initial = SimpleNamespace(health=switch_handle)
    current_operations.append(initial)
    monkeypatch.setattr(
        "fwrouter_api.services.runtime_adapters._RUNTIME_ADAPTER_REGISTRY",
        list(registered_runtime_adapters()),
    )
    descriptor = {
        "role": RUNTIME_ROLE_VPN_DATAPLANE,
        "adapter_id": "same-descriptor",
        "lifecycle_mode": "external",
        "ready": True,
        "source": {"connection_id": "same-connection"},
    }
    register_runtime_adapter(
        RuntimeAdapterRegistration(
            role=RUNTIME_ROLE_VPN_DATAPLANE,
            adapter_id="same-descriptor",
            capabilities=frozenset({RUNTIME_CAPABILITY_HEALTH}),
            priority=200,
            replacement_targets=frozenset({"mihomo"}),
            resolver=lambda: dict(descriptor),
            operations_factory=lambda _descriptor: current_operations[0],
        )
    )

    observation = StateSnapshot(force_refresh=True).mihomo_health()

    assert observation["runtime_state"] == "unknown"
    assert observation["active_server_id"] is None
    assert observation["checked_at"] is None
    assert "changed during" in observation["message"]
