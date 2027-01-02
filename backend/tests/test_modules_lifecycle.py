from __future__ import annotations
from _test_support import configure_test_state_dir_and_clear_live_probe_cache as _configure_env

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from fwrouter_api.db.connection import connect, initialize_database
from fwrouter_api.db.connection import db_session
from fwrouter_api.main import app
from fwrouter_api.services import mihomo_config as mihomo_config_service
from fwrouter_api.services import xray as xray_service
from fwrouter_api.services.modules import (
    get_module_state,
    set_module_lifecycle_mode,
)




def test_modules_schema_defaults_lifecycle_modes(mesh_ingress, monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    schema_state = initialize_database()

    assert schema_state["ok"] is True
    from fwrouter_api.db.schema_state import EXPECTED_SCHEMA_VERSION

    assert schema_state["actual_schema_version"] == EXPECTED_SCHEMA_VERSION

    with connect() as connection:
        rows = {
            row["module_name"]: row["lifecycle_mode"]
            for row in connection.execute(
                "SELECT module_name, lifecycle_mode FROM modules"
            ).fetchall()
        }

    assert rows["core"] == "managed"
    assert rows["vpn"] == "managed"
    assert rows["watchdog"] == "managed"
    assert "xray" not in rows
    assert "mesh" not in rows


def test_core_explicit_requests_advance_revision_even_when_repeated(monkeypatch, tmp_path: Path) -> None:
    from fwrouter_api.services.core_intent import read_core_intent_revision
    from fwrouter_api.services.modules import set_module_desired_state

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    with db_session() as connection:
        before = read_core_intent_revision(connection)
    disabled = set_module_desired_state("core", "disabled", requested_by="pytest", run_now=False)
    first_enable = set_module_desired_state("core", "enabled", requested_by="pytest", run_now=False)
    second_enable = set_module_desired_state("core", "enabled", requested_by="pytest", run_now=False)
    with db_session() as connection:
        after = read_core_intent_revision(connection)
    assert disabled["module"]["apply_state"] == "clean"
    assert first_enable["module"]["apply_state"] == "pending"
    assert second_enable["module"]["apply_state"] == "pending"
    assert after == before + 3


def test_malformed_core_revision_fails_closed_without_desired_state_write(monkeypatch, tmp_path: Path) -> None:
    import pytest
    from fwrouter_api.services.core_intent import read_core_intent_revision
    from fwrouter_api.services.modules import set_module_desired_state

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    with db_session() as connection:
        connection.execute(
            "UPDATE settings SET value_json='true' WHERE key='core.intent_revision'",
        )
    with pytest.raises(ValueError, match="CORE_INTENT_REVISION_INVALID"):
        set_module_desired_state("core", "enabled", requested_by="pytest", run_now=False)
    with db_session() as connection:
        state = connection.execute(
            "SELECT desired_state, apply_state FROM modules WHERE module_name='core'",
        ).fetchone()
        with pytest.raises(ValueError, match="CORE_INTENT_REVISION_INVALID"):
            read_core_intent_revision(connection)
    assert tuple(state) == ("enabled", "clean")


def test_set_module_lifecycle_mode_marks_absent_integration(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    module = set_module_lifecycle_mode("xray", "none")

    assert module["lifecycle_mode"] == "none"
    assert module["installed"] is False
    assert module["runtime_state"] == "not_configured"
    assert module["apply_state"] == "clean"


def test_modules_api_exposes_lifecycle_and_install_fields(mesh_ingress, monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    response = TestClient(app).get("/api/v2/modules")

    assert response.status_code == 200
    payload = response.json()
    assert payload["ok"] is True
    modules = {item["module_name"]: item for item in payload["data"]["modules"]}
    assert "mesh" not in modules
    assert "xray" not in modules
    assert "installed" in modules["core"]


def test_lifecycle_endpoint_rejects_external_mode_for_core(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    response = TestClient(app).post(
        "/api/v2/modules/core/lifecycle-mode",
        json={"lifecycle_mode": "external"},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["ok"] is False
    assert payload["error"]["code"] == "MODULE_STATE_INVALID"
    assert get_module_state("core")["lifecycle_mode"] == "managed"


def test_external_ingress_module_probe_requires_every_active_connection(mesh_ingress, monkeypatch) -> None:
    from fwrouter_api.services import modules

    calls = []

    def fake_probe(provider, *, connection_id, collector_config):
        calls.append((provider, connection_id, collector_config))
        if connection_id == "connection-b":
            raise RuntimeError("private adapter diagnostic")
        return {"ok": True, "connection_id": connection_id, "error_code": None}

    monkeypatch.setattr(modules, "probe_external_ingress_runtime", fake_probe)
    result = modules._probe_external_ingress_connections(
        "mesh",
        [
            {"connection_id": "connection-a", "collector_config": {"extra_args": ["a"]}},
            {"connection_id": "connection-b", "collector_config": {"extra_args": ["b"]}},
        ],
    )

    assert result["ok"] is False
    assert result["failure"]["connection_id"] == "connection-b"
    assert result["failure"]["error_code"] == "EXTERNAL_INGRESS_PROBE_UNAVAILABLE"
    assert [item[1] for item in calls] == ["connection-a", "connection-b"]


def test_external_xray_rejects_managed_runtime_mutation(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    set_module_lifecycle_mode("xray", "external")

    response = TestClient(app).post(
        "/api/v2/xray/clients",
        json={"alias": "External client", "requested_by": "pytest"},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["ok"] is False
    assert payload["error"]["code"] == "XRAY_MANAGED_RUNTIME_REQUIRED"
    assert "lifecycle_mode=managed" in payload["error"]["message"]


def test_external_xray_service_blocks_before_adapter(monkeypatch, tmp_path: Path) -> None:
    from fwrouter_api.services import modules, xray_clients, xray_subscription_service

    _configure_env(monkeypatch, tmp_path)
    monkeypatch.setattr(modules, "MANAGED_INSTALL_MARKERS", {})
    initialize_database()
    set_module_lifecycle_mode("xray", "external")

    def unexpected_downstream(*_args, **_kwargs):
        pytest.fail("External Xray must not enter managed checkpoint or client preflight")

    monkeypatch.setattr(
        xray_subscription_service, "subscription_inventory_checkpoint_write_gate", unexpected_downstream,
    )
    monkeypatch.setattr(xray_clients, "_xray_client_create_preflight", unexpected_downstream)

    class _UnexpectedAdapter:
        def create_client(self, **kwargs):  # noqa: ANN003, ANN202
            raise AssertionError("external Xray must not call managed adapter mutations")

    monkeypatch.setattr(xray_service, "DEFAULT_XRAY_ADAPTER", _UnexpectedAdapter())

    result = xray_service.create_xray_client(alias="External client", requested_by="pytest")

    assert result["ok"] is False
    assert result["error_code"] == "XRAY_MANAGED_RUNTIME_REQUIRED"
    assert result["error"] == {"code": result["error_code"], "message": result["error_message"]}
    assert result["result"] == {
        "error_code": result["error_code"],
        "message": result["error_message"],
        "details": {"module_name": "xray", "operation": "xray_client_create", "lifecycle_mode": "external"},
    }


def test_external_mihomo_rejects_managed_runtime_mutation(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    set_module_lifecycle_mode("vpn", "external")

    def _unexpected_validation() -> dict[str, object]:
        raise AssertionError("external Mihomo must not run Docker validation")

    monkeypatch.setattr(
        mihomo_config_service,
        "validate_mihomo_candidate_config",
        _unexpected_validation,
    )

    response = TestClient(app).post("/api/v2/mihomo/config/promote")

    assert response.status_code == 200
    payload = response.json()
    assert payload["ok"] is False
    assert payload["error"]["code"] == "MIHOMO_MANAGED_RUNTIME_REQUIRED"
    assert "lifecycle_mode=managed" in payload["error"]["message"]


def test_external_mihomo_service_blocks_before_validation(monkeypatch, tmp_path: Path) -> None:
    from fwrouter_api.services import mihomo_reconcile, modules

    _configure_env(monkeypatch, tmp_path)
    monkeypatch.setattr(modules, "MANAGED_INSTALL_MARKERS", {})
    monkeypatch.setattr(mihomo_reconcile, "get_mihomo_config_status", lambda: {})
    initialize_database()
    set_module_lifecycle_mode("vpn", "external")

    def _unexpected_validation() -> dict[str, object]:
        raise AssertionError("external Mihomo must not run managed config validation")

    monkeypatch.setattr(
        mihomo_config_service,
        "validate_mihomo_candidate_config",
        _unexpected_validation,
    )

    result = mihomo_config_service.validate_and_promote_mihomo_candidate_config()

    assert result["ok"] is False
    assert result["error_code"] == "MIHOMO_MANAGED_RUNTIME_REQUIRED"
    assert result["error"] == {"code": result["error_code"], "message": result["error_message"]}
    assert result["result"] == {
        "error_code": result["error_code"],
        "message": result["error_message"],
        "details": {
            "module_name": "vpn", "operation": "mihomo_config_validate_and_promote", "lifecycle_mode": "external",
        },
    }


@pytest.mark.parametrize("case", ["missing", "none", "reread-missing"])
def test_mihomo_service_blocked_receipt_distinguishes_missing_and_lifecycle(monkeypatch, tmp_path: Path, case):
    from fwrouter_api.db.connection import get_db_path, readonly_db_session_scope
    from fwrouter_api.services import mihomo_reconcile, modules

    _configure_env(monkeypatch, tmp_path)
    monkeypatch.setattr(modules, "MANAGED_INSTALL_MARKERS", {})
    initialize_database()
    assert get_db_path().is_relative_to(tmp_path)
    if case == "missing":
        with db_session() as connection:
            connection.execute("DELETE FROM modules WHERE module_name = 'vpn'")
    else:
        set_module_lifecycle_mode("vpn", "none" if case == "none" else "external")

    read_module = modules.get_module_state
    before = read_module("vpn")
    calls = []

    def observe_module(module_name):
        calls.append(("read", module_name))
        assert module_name == "vpn"
        if case == "reread-missing" and len(calls) == 3:
            return None
        return read_module(module_name)

    def config_status():
        calls.append(("status", None))
        return {"source": "synthetic-config-status"}

    def unexpected_mutation(*_args, **_kwargs):
        pytest.fail("Blocked Mihomo operation must not validate or promote a candidate")

    monkeypatch.setattr(modules, "get_module_state", observe_module)
    monkeypatch.setattr(mihomo_reconcile, "get_mihomo_config_status", config_status)
    monkeypatch.setattr(mihomo_reconcile, "validate_mihomo_candidate_config", unexpected_mutation)
    monkeypatch.setattr(mihomo_reconcile, "promote_mihomo_candidate_config", unexpected_mutation)

    with readonly_db_session_scope():
        blocked = mihomo_reconcile.validate_and_promote_mihomo_candidate_config()

    operation = "mihomo_config_validate_and_promote"
    details = {"module_name": "vpn", "operation": operation}
    if case == "missing":
        assert before is None
        code, message = "MODULE_NOT_FOUND", "Module not found: vpn"
    else:
        assert before["lifecycle_mode"] == ("none" if case == "none" else "external")
        code = "MIHOMO_MANAGED_RUNTIME_REQUIRED"
        message = (
            "Managed runtime operation requires lifecycle_mode=managed. "
            "External integrations are user-managed and FWRouter must not "
            "create runtime files, restart services, or reload containers for them."
        )
        details["lifecycle_mode"] = "none" if case == "none" else None
    assert blocked == {
        "ok": False, "status": "blocked", "stage": "lifecycle", "operation": operation,
        "module": before if case == "none" else None,
        "error_code": code, "error_message": message,
        "error": {"code": code, "message": message},
        "result": {"error_code": code, "message": message, "details": details},
        "config": {"source": "synthetic-config-status"},
        "config_validation": None, "container_restarted": False,
    }
    assert calls == [("read", "vpn")] * (2 if case == "missing" else 3) + [("status", None)]
    assert read_module("vpn") == before


def test_missing_optional_xray_registers_on_explicit_lifecycle_gate(monkeypatch, tmp_path: Path) -> None:
    from fwrouter_api.services import modules
    from fwrouter_api.services.xray_common import _xray_managed_runtime_blocked

    _configure_env(monkeypatch, tmp_path)
    monkeypatch.setattr(modules, "MANAGED_INSTALL_MARKERS", {})
    initialize_database()
    assert get_module_state("xray") is None

    assert _xray_managed_runtime_blocked("xray_reload") is None

    module = get_module_state("xray")
    assert module is not None
    assert (module["lifecycle_mode"], module["desired_state"], module["runtime_state"], module["apply_state"]) == (
        "managed", "enabled", "not_configured", "clean",
    )
    assert module["installed"] is False


def test_ready_external_vpn_contour_does_not_authorize_core_selector_switch(
    monkeypatch, tmp_path: Path, isolated_host_observations,
) -> None:
    from unittest.mock import Mock

    from fwrouter_api.adapters.mihomo import MihomoHealth, MihomoRuntimeState
    from fwrouter_api.main import create_app
    from fwrouter_api.services import (
        dataplane_global, dnsmasq, external_vpn, modules, runtime_adapters, selector, vpn_runtime_control,
    )
    from fwrouter_api.services.core_intent import read_core_intent_revision
    from fwrouter_api.services.external_connections_registry import upsert_external_connection_record
    from fwrouter_api.services.vpn_auto_selection_state import commit_active_selection, read_selection_fence

    _configure_env(monkeypatch, tmp_path)
    monkeypatch.setattr(modules, "MANAGED_INSTALL_MARKERS", {})
    monkeypatch.setattr(dnsmasq, "inspect_dnsmasq_selective_status", lambda: {"ok": False})
    tcp_ready = Mock(side_effect=lambda port: port == 16080)
    monkeypatch.setattr(external_vpn, "_tcp_port_ready", tcp_ready)
    forbidden = Mock(side_effect=AssertionError("Unexpected controller, probe or managed runtime call"))
    for owner in (external_vpn, vpn_runtime_control):
        monkeypatch.setattr(owner, "urlopen", forbidden)
    for owner in (selector, vpn_runtime_control):
        monkeypatch.setattr(owner, "check_server_delay", forbidden)
    monkeypatch.setattr(selector, "check_server_delays", forbidden)
    for name in (
        "health", "runtime_incarnation", "list_servers", "get_active_server_id",
        "apply_server", "apply_server_to_selector",
    ):
        monkeypatch.setattr(runtime_adapters.DEFAULT_MIHOMO_ADAPTER, name, forbidden)

    initialize_database()
    selector_urls = {
        "selector_state_url": "https://edge.invalid/state",
        "selector_failover_url": "https://edge.invalid/failover",
    }
    upsert_external_connection_record({
        "connection_id": "edge-a", "system_id": "edge-a", "label": "Edge A",
        "connection_type": "external_vpn_module", "replacement_target": "mihomo",
        "runtime_type": "provider-a", "location": "host",
        "endpoints": {"tcp_redir_port": "16080", "udp_tproxy_port": "16081", **selector_urls},
        "capabilities": {"supports_selector_api": True},
    })
    with db_session() as connection:
        connection.execute(
            "INSERT INTO servers (server_id, server_name, provider_name, inventory_state) "
            "VALUES ('db-target', 'db-target', 'pytest', 'active')"
        )
        connection.execute(
            "INSERT INTO server_preferences (server_id, vpn_auto, vpn_auto_priority) VALUES ('db-target', 1, 1)"
        )
        connection.execute(
            "INSERT INTO routing_global_state (id, desired_mode, applied_mode, server_mode) "
            "VALUES (1, 'vpn', 'vpn', 'auto')"
        )
        revision = commit_active_selection(
            connection, expected_revision=0, expected_active_server_id=None,
            expected_provenance_decision_id=None, server_id="db-target",
            provenance={"decision_id": "initial", "selected_server_id": "db-target"},
        )
    with db_session() as connection:
        before = read_selection_fence(connection)
        core_revision = read_core_intent_revision(connection)
    assert before["revision"] == revision == 1
    assert before["active_server_id"] == before["provenance_server_id"] == "db-target"
    assert before["decision_id"] == "initial"

    preflight = dataplane_global.build_global_preflight(
        routing={"desired_mode": "vpn"}, effective_rules_artifact={}, require_runtime_verify=True,
        mihomo_health=MihomoHealth(runtime_state=MihomoRuntimeState.STOPPED),
    )
    tcp_ready.assert_called_with(16080)
    assert preflight["vpn_adapter"]["adapter"] == preflight["vpn_contour"]["adapter"] == "external_vpn_module"
    source = preflight["vpn_adapter"]["source"]
    assert source["connection_id"] == "edge-a"
    assert preflight["can_enforce_global_vpn"] is preflight["vpn_policy_installed"] is True
    assert preflight["vpn_egress_target_present"] is True
    assert preflight["vpn_external_path_verified"] is preflight["vpn_egress_ready"] is False
    assert preflight["vpn_egress_missing"] == [dataplane_global.MISSING_VPN_VERIFY]

    client = TestClient(create_app(enable_startup_tasks=False))
    response = client.post("/api/v2/selector/vpn-auto/switch", follow_redirects=False, json={
        "confirm_switch": True, "requested_by": "external_client",
        "management_context": {"client_name": "pytest", "action": "switch_best_vpn_auto_server"},
    })
    assert response.status_code == 200
    payload = response.json()
    assert payload["ok"] is False and payload["error"] is None
    result = payload["data"]["selector"]
    adapter = result["runtime_adapter"]
    assert adapter["ready"] is True and adapter["lifecycle_mode"] == "external"
    assert result["runtime_adapter_id"] == preflight["vpn_adapter"]["adapter"]
    assert adapter["source"]["connection_id"] == source["connection_id"]
    assert adapter["source"]["capabilities"]["supports_selector_api"] is True
    for key, url in selector_urls.items():
        assert adapter["source"]["endpoints"][key] == url
    assert result["requested_by"] == "external_client"
    assert result["management_attribution"]["attribution_complete"] is True
    assert result["apply"] is True and result["applied"] is False
    assert result["ok"] is False and result["error_code"] == "VPN_RUNTIME_HEALTH_UNAVAILABLE"
    assert result["selection_outcome"] == "failed"
    assert result["auto_transition"]["actor_attribution"] == "caller_supplied_unverified"
    assert result["auto_transition"]["selector_readback"] == "unconfirmed"
    assert result["auto_transition"]["changed"] is result["effective_route"]["changed"] is None
    assert result["effective_route"]["traffic_impact_confirmed"] is False
    assert result["post_check"]["status"] == "not_run"
    forbidden.assert_not_called()
    with db_session() as connection:
        assert read_selection_fence(connection) == before
        assert read_core_intent_revision(connection) == core_revision




def test_logical_automation_toggles_settle_without_runtime_jobs(monkeypatch, tmp_path: Path) -> None:
    from fwrouter_api.services import modules as modules_service
    from fwrouter_api.services.modules import set_module_desired_state

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    monkeypatch.setattr(
        modules_service, "get_default_job_manager",
        lambda: (_ for _ in ()).throw(AssertionError("automation toggles must not create jobs")),
    )

    for module_name in ("selector", "subscription"):
        enabled = set_module_desired_state(module_name, "enabled", requested_by="pytest", run_now=False)
        assert enabled["job"] is None
        assert enabled["module"]["apply_state"] == "clean"
        assert enabled["module"]["runtime_state"] == "paused"
        assert "manual operations remain available" in enabled["module"]["status_text"]

        disabled = set_module_desired_state(module_name, "disabled", requested_by="pytest", run_now=False)
        assert disabled["job"] is None
        assert disabled["module"]["apply_state"] == "clean"
        assert disabled["module"]["runtime_state"] == "stopped"
        assert "manual operations remain available" in disabled["module"]["status_text"]


def test_vpn_enable_still_queues_refresh_when_subscription_automation_disabled(
    monkeypatch, tmp_path: Path,
) -> None:
    from fwrouter_api.services import modules as modules_service
    from fwrouter_api.services.modules import set_module_desired_state

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    with db_session() as connection:
        connection.execute(
            "UPDATE modules SET desired_state = 'disabled' WHERE module_name = 'subscription'",
        )

    class JobManagerFixture:
        created: list[dict[str, object]] = []

        def create(self, job_type: str, **kwargs):
            job = {"job_type": job_type, "status": "queued", **kwargs}
            self.created.append(job)
            return job

        def register_handler(self, *_args, **_kwargs):
            return None

    manager = JobManagerFixture()
    monkeypatch.setattr(modules_service, "get_default_job_manager", lambda: manager)

    result = set_module_desired_state("vpn", "enabled", requested_by="pytest", run_now=False)

    assert result["job"]["job_type"] == "subscription_refresh"
    assert result["job"]["input_data"]["reason"] == "vpn_module_enable"
    assert len(manager.created) == 1


@pytest.mark.parametrize("case", ["external", "none", "disabled", "removed"])
def test_split_queued_vpn_enable_rechecks_lifecycle_before_refresh(monkeypatch, case):
    from fwrouter_api.adapters import managed_components
    from fwrouter_api.services import subscription_refresh_job as refresh

    monkeypatch.setattr(managed_components, "MIHOMO_AVAILABLE", True)
    set_module_lifecycle_mode("vpn", "managed")
    with db_session() as connection:
        connection.execute("UPDATE modules SET desired_state='enabled' WHERE module_name='vpn'")
    if case in {"external", "none"}:
        set_module_lifecycle_mode("vpn", case)
    elif case == "disabled":
        with db_session() as connection:
            connection.execute("UPDATE modules SET desired_state='disabled' WHERE module_name='vpn'")
    else:
        monkeypatch.setattr(managed_components, "MIHOMO_AVAILABLE", False)
    monkeypatch.setattr(refresh, "apply_subscription_refresh", lambda: pytest.fail("managed refresh"))
    monkeypatch.setattr(refresh, "update_job_running_result", lambda *a, **k: pytest.fail("download"))
    result = refresh.run_subscription_refresh_job({
        "job_id": "queued-vpn-enable", "input": {"reason": "vpn_module_enable", "module_name": "vpn"},
    })
    assert result["job_status"] == "failed" and result["stage"] == "preflight"
    assert result["error_code"] == "VPN_MODULE_ENABLE_SUPERSEDED" and result["last_good_retained"]


def test_split_late_enable_result_cannot_overwrite_external_handoff(monkeypatch):
    from fwrouter_api.adapters import managed_components
    from fwrouter_api.services import modules

    monkeypatch.setattr(managed_components, "MIHOMO_AVAILABLE", True)
    set_module_lifecycle_mode("vpn", "managed")

    class Manager:
        def register_handler(self, *_args, **_kwargs):
            pass

        def create(self, *_args, **_kwargs):
            return {"job_id": "handoff", "status": "queued"}

        def start_job_and_wait(self, _job_id):
            set_module_lifecycle_mode("vpn", "external")
            return {"status": "success"}

    monkeypatch.setattr(modules, "get_default_job_manager", Manager)
    with pytest.raises(modules.ModuleStateError, match="ownership"):
        modules.set_module_desired_state("vpn", "enabled")
    saved = get_module_state("vpn")
    assert saved["lifecycle_mode"] == "external" and saved["runtime_state"] != "running"


def test_split_external_lifecycle_without_contour_ignores_stale_managed_health(monkeypatch):
    from fwrouter_api.adapters.mihomo import MihomoHealth, MihomoRuntimeState
    from fwrouter_api.services import dataplane_global, dnsmasq

    set_module_lifecycle_mode("vpn", "external")
    monkeypatch.setattr(dataplane_global, "_mihomo_health", lambda: pytest.fail("managed probe"))
    monkeypatch.setattr(dnsmasq, "inspect_dnsmasq_selective_status", lambda: {"ok": True})
    stale = MihomoHealth(MihomoRuntimeState.RUNNING, active_server_id="old", details={
        "config": {"tproxy_port": 5203, "redir_port": 5202}, "vpn_udp_policy": {"policy_installed": True},
        "selectors": {"vpn_global_exists": True, "vpn_global_now": "old"},
    })
    for health in (None, stale):
        before = dataplane_global.build_global_preflight(
            routing={"desired_mode": "vpn"}, mihomo_health=health,
            effective_rules_artifact={"rules": []}, check_details={"vpn_external_path_verified": True},
        )
        assert before["vpn_adapter"]["adapter"] == "none"
        assert not before["can_enforce_global_vpn"] and not before["vpn_egress_ready"]
        assert before["can_enforce_global_direct"]


@pytest.mark.parametrize("mode", ["external", "none"])
def test_split_handoff_retires_managed_observations_and_cache(monkeypatch, mode):
    from fwrouter_api.adapters import managed_components
    from fwrouter_api.services import live_probe_cache, runtime, xray_status

    monkeypatch.setattr(managed_components, "XRAY_AVAILABLE", True)
    monkeypatch.setattr(managed_components, "MIHOMO_AVAILABLE", True)
    for name in ("vpn", "xray"):
        set_module_lifecycle_mode(name, "managed")
        with db_session() as connection:
            connection.execute(
                "UPDATE modules SET desired_state='enabled', runtime_state='running', apply_state='pending' "
                "WHERE module_name=?", (name,),
            )
    live_probe_cache.get_live_probe_cache("xray.status", ttl_seconds=60, loader=lambda: {"forced_vpn_ready": True})
    for name in ("vpn", "xray"):
        result = set_module_lifecycle_mode(name, mode)
        assert result["runtime_state"] == "not_configured" and result["apply_state"] == "clean"

    from fwrouter_api.adapters.xray import XrayHealth, XrayRuntimeState

    def observed():
        return XrayHealth(XrayRuntimeState.RUNNING, message="observed",
                          details={"forced_vpn_ready": True, "traffic_available": True})

    monkeypatch.setattr(xray_status.DEFAULT_XRAY_ADAPTER, "health", observed)
    monkeypatch.setattr(runtime.DEFAULT_XRAY_ADAPTER, "health", observed)
    monkeypatch.setattr("fwrouter_api.adapters.mihomo.DEFAULT_MIHOMO_ADAPTER.health",
                        lambda: pytest.fail("old VPN adapter"))
    monkeypatch.setattr(xray_status, "_xray_config_egress_summary", lambda: {"traffic_available": True})
    before = get_module_state("xray")
    result = xray_status.get_xray_status()
    assert not result["forced_vpn_ready"] and not result["traffic_available"]
    assert result["module"]["lifecycle_mode"] == mode and get_module_state("xray") == before
    assert result["runtime_state"] == "running" and result["message"] == "observed"
    health = runtime._cached_xray_health()
    assert health.runtime_state.value == "running" and not health.details["forced_vpn_ready"]
    assert runtime._cached_mihomo_health().runtime_state.value == "unknown"
    for name in ("vpn", "xray"):
        restored = set_module_lifecycle_mode(name, "managed")
        assert restored["runtime_state"] == "not_configured" and restored["apply_state"] == "pending"


@pytest.mark.parametrize("action", ["external", "none", "disable"])
@pytest.mark.parametrize("needs_write", [True, False])
def test_split_xray_status_discards_late_health(monkeypatch, action, needs_write):
    from fwrouter_api.adapters import managed_components, xray
    from fwrouter_api.services import modules, xray_status

    monkeypatch.setattr(managed_components, "XRAY_AVAILABLE", True)
    set_module_lifecycle_mode("xray", "managed")
    if not needs_write:
        with db_session() as connection:
            connection.execute(
                "UPDATE modules SET runtime_state='running', apply_state='pending', "
                "status_text='Xray runtime and egress are ready, but no clients are configured.' "
                "WHERE module_name='xray'"
            )

    def handoff():
        if action == "disable":
            modules.set_module_desired_state("xray", "disabled")
        else:
            set_module_lifecycle_mode("xray", action)
        with db_session() as connection:
            connection.execute(
                "UPDATE modules SET error_code='NEW_OWNER', status_text='preserve' WHERE module_name='xray'"
            )
        return xray.XrayHealth(xray.XrayRuntimeState.RUNNING, message="old owner", details={})

    monkeypatch.setattr(xray_status.DEFAULT_XRAY_ADAPTER, "health", handoff)
    monkeypatch.setattr(xray_status, "_xray_config_egress_summary", lambda: {"traffic_available": True})
    result = xray_status.get_xray_status()
    assert result["module"]["error_code"] == "NEW_OWNER"
    assert not result["traffic_available"] and not result["egress"]["traffic_available"]
    assert result["runtime_state"] != "running"
    assert get_module_state("xray")["status_text"] == "preserve"
