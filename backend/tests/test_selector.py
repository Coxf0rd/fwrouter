from __future__ import annotations

import pytest
from _test_support import configure_test_state_dir as _configure_env

import json
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from fwrouter_api.db.connection import db_session, initialize_database
from fwrouter_api.jobs.manager import get_default_job_manager
from fwrouter_api.main import create_app
from fwrouter_api.services.jobs import get_job
from fwrouter_api.services.selector import (
    get_vpn_auto_state,
    restore_mihomo_selector_state,
    select_vpn_auto_server,
)
from fwrouter_api.services import selector as selector_service
from fwrouter_api.services.selector import (
    _load_selector_candidates,
    _runtime_target_identity,
    _select_candidate_with_priority,
    _selector_reason_code,
)
from fwrouter_api.services.runtime_adapters import (
    RUNTIME_CAPABILITY_APPLY_SELECTOR,
    RUNTIME_CAPABILITY_APPLY_SERVER,
    RUNTIME_CAPABILITY_HEALTH,
    RUNTIME_CAPABILITY_LIST_SERVERS,
    RUNTIME_ROLE_VPN_DATAPLANE,
    RuntimeAdapterRegistration,
    register_runtime_adapter,
)
from fwrouter_api.services.servers import (
    apply_global_auto_server,
    ensure_routing_global_state,
    expire_global_fixed_server,
    get_routing_global_state,
    replace_vpn_auto_servers,
    set_global_fixed_server,
    update_server_preferences,
)




def _seed_server(
    server_id: str,
    *,
    server_name: str | None = None,
    raw_json: dict[str, object] | None = None,
    vpn_auto: bool = True,
    global_list: bool = True,
    vpn_auto_priority: int = 0,
    vpn_auto_priority_origin: str = "legacy",
) -> None:
    with db_session() as connection:
        connection.execute(
            """
            INSERT INTO servers (
                server_id,
                server_name,
                provider_name,
                inventory_state,
                raw_json
            )
            VALUES (?, ?, 'pytest', 'active', ?)
            """,
            (
                server_id,
                server_name or server_id,
                json.dumps(raw_json, ensure_ascii=False, sort_keys=True) if raw_json else None,
            ),
        )
        connection.execute(
            """
            INSERT INTO server_preferences (
                server_id,
                vpn_auto,
                vpn_auto_priority,
                vpn_auto_priority_origin,
                global_list
            )
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                server_id,
                1 if vpn_auto else 0,
                vpn_auto_priority,
                vpn_auto_priority_origin,
                1 if global_list else 0,
            ),
        )


def _seed_global_auto_state(active_auto_server_id: str | None = None) -> None:
    ensure_routing_global_state()
    with db_session() as connection:
        connection.execute(
            """
            UPDATE routing_global_state
            SET
                desired_mode = 'vpn',
                applied_mode = 'vpn',
                selective_default = 'direct',
                server_mode = 'auto',
                desired_fixed_server_id = NULL,
                applied_fixed_server_id = NULL,
                active_auto_server_id = ?,
                apply_state = 'clean',
                error_code = NULL,
                error_message = NULL,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = 1
            """,
            (active_auto_server_id,),
        )


def _set_selector_module_enabled(enabled: bool) -> None:
    with db_session() as connection:
        connection.execute(
            "UPDATE modules SET desired_state = ? WHERE module_name = 'selector'",
            ("enabled" if enabled else "disabled",),
        )


def _install_fake_selector_runtime(monkeypatch, *, active_target: str = "srv-1") -> list[str]:
    applied: list[str] = []
    targets = ["srv-1", "srv-2"]
    operations = SimpleNamespace(
        health=lambda: SimpleNamespace(
            runtime_state="running",
            active_server_id=active_target,
            details={"selectors": {"vpn_auto_now": active_target, "vpn_auto_targets": targets}},
        ),
        list_servers=lambda: [SimpleNamespace(server_id=value) for value in targets],
        apply_server=lambda target: (
            applied.append(target)
            or SimpleNamespace(
                ok=True,
                details={"selector_after": target},
                to_dict=lambda: {"ok": True, "selector_after": target},
            )
        ),
    )
    adapter = {
        "adapter_id": "selector-toggle-test",
        "capabilities": ["health", "list_servers", "apply_server"],
    }
    monkeypatch.setattr(selector_service, "_active_selector_runtime", lambda: (adapter, operations))
    return applied


@pytest.mark.parametrize("module_row", ["disabled", "missing"])
def test_disabled_selector_defers_automatic_work_before_runtime_or_probes(
    monkeypatch, tmp_path: Path, module_row: str,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_server("srv-1")
    _seed_global_auto_state("srv-1")
    if module_row == "disabled":
        _set_selector_module_enabled(False)
    else:
        with db_session() as connection:
            connection.execute("DELETE FROM modules WHERE module_name = 'selector'")

    runtime_calls: list[str] = []
    monkeypatch.setattr(
        selector_service, "_active_selector_runtime",
        lambda: runtime_calls.append("runtime") or pytest.fail("disabled automation reached runtime"),
    )
    monkeypatch.setattr(
        selector_service, "check_server_delays",
        lambda *_args, **_kwargs: pytest.fail("disabled automation started probes"),
    )

    result = select_vpn_auto_server(
        apply=True,
        check_on_demand=True,
        origin="subscription",
        reason="automatic_inventory_reselection",
    )

    assert result["ok"] is False
    assert result["applied"] is False
    assert result["selection_outcome"] == "deferred"
    assert result["auto_transition"]["outcome"] == "deferred"
    assert result["error_code"] == "SELECTOR_MODULE_DISABLED"
    assert runtime_calls == []
    assert get_routing_global_state()["active_auto_server_id"] == "srv-1"
    with db_session() as connection:
        provenance = connection.execute(
            "SELECT value_json FROM settings WHERE key='routing.auto_selection_provenance'"
        ).fetchone()
        ping_count = connection.execute("SELECT COUNT(*) FROM server_ping_state").fetchone()[0]
    assert provenance is None
    assert ping_count == 0


@pytest.mark.parametrize("origin,exclude_active,expected_target", [
    ("api", True, "srv-2"),
    ("watchdog", True, "srv-2"),
])
def test_selector_manual_work_remains_available_and_enabled_automation_applies(
    monkeypatch, tmp_path: Path, origin: str, exclude_active: bool, expected_target: str,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_server("srv-1")
    _seed_server("srv-2")
    _seed_global_auto_state("srv-1")
    applied = _install_fake_selector_runtime(monkeypatch)
    monkeypatch.setattr(
        selector_service,
        "check_server_delays",
        lambda server_ids, **_kwargs: [
            {"status": "success", "last_ping_ms": 10 if server_id == "srv-2" else 30,
             "error_code": None, "error_message": None, "latency_label": "ok",
             "updated_state": False, "checked_at": "2026-12-02T00:00:00+00:00"}
            for server_id in server_ids
        ],
    )
    if origin == "api":
        _set_selector_module_enabled(False)

    result = select_vpn_auto_server(
        apply=True,
        check_on_demand=True,
        exclude_active=exclude_active,
        post_check=False,
        origin=origin,
    )

    assert result["ok"] is True
    assert result["selection_outcome"] == "selected"
    assert result["selected_server_id"] == expected_target
    assert applied == [expected_target]


@pytest.mark.parametrize(
    "origin,selector_enabled,execution,expected_outcome,expected_selector_gate",
    [
        ("api", False, {"ok": True, "runtime_verified": True, "changed": True, "actual_member_id": "901"}, "selected", False),
        ("subscription", True, {"ok": False, "outcome": "deferred", "error_code": "SELECTOR_MODULE_DISABLED",
                                 "error_message": "Automatic VPN selection is disabled.", "retryable": False}, "deferred", True),
    ],
)
def test_provider_selector_result_preserves_manual_access_and_deferred_outcome(
    monkeypatch, tmp_path: Path, origin: str, selector_enabled: bool,
    execution: dict[str, object], expected_outcome: str, expected_selector_gate: bool,
) -> None:
    from fwrouter_api.services import provider_managed

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_global_auto_state()
    if not selector_enabled:
        _set_selector_module_enabled(False)

    operations = SimpleNamespace(
        health=lambda: SimpleNamespace(
            runtime_state="running", active_server_id=None,
            details={"selectors": {"vpn_auto_targets": []}},
        ),
        list_servers=lambda: [],
        runtime_incarnation=lambda: "selector-provider-test-incarnation",
    )
    monkeypatch.setattr(selector_service, "_active_selector_runtime", lambda: ({
        "adapter_id": "provider-selector-test",
        "capabilities": ["health", "list_servers", "apply_server"],
    }, operations))
    monkeypatch.setattr(selector_service, "_load_runtime_target_inventory", lambda: [])
    monkeypatch.setattr(selector_service, "_load_selector_candidates", lambda: [])
    monkeypatch.setattr(selector_service, "check_server_delays", lambda *_args, **_kwargs: [])
    candidate = {
        "server_id": "logical-provider", "server_name": "Provider VPN", "source_ref": "source-a",
        "member_id": "901", "execution_capability": "provider_switch", "runtime_evidence": "not_observed",
        "provider_eligible": True, "vpn_auto": True, "vpn_auto_priority": 0,
        "inventory_state": "active", "ping": {"status": "unknown", "last_ping_ms": None},
    }
    monkeypatch.setattr(provider_managed, "provider_candidates", lambda **_kwargs: [candidate])
    captured: dict[str, object] = {}

    def execute(*_args, **kwargs):
        captured.update(kwargs)
        return execution

    monkeypatch.setattr(provider_managed, "execute_provider_operation", execute)
    result = select_vpn_auto_server(
        apply=True, check_on_demand=True, origin=origin, post_check=False,
    )

    assert captured["automatic_switch"] is True
    assert captured["require_selector_automation"] is expected_selector_gate
    assert result["selection_outcome"] == expected_outcome
    if expected_outcome == "deferred":
        assert result["ok"] is False
        assert result["applied"] is False
        assert result["error_code"] == "SELECTOR_MODULE_DISABLED"
        assert result["auto_transition"]["outcome"] == "deferred"
        assert result["retryable"] is False


@pytest.mark.parametrize("exclude_active,expected_probe_ids", [(True, ["srv-2"]), (False, ["srv-1"])])
def test_selector_disable_during_probe_prevents_apply_and_noop_repair(
    monkeypatch, tmp_path: Path, exclude_active: bool, expected_probe_ids: list[str],
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_server("srv-1")
    if exclude_active:
        _seed_server("srv-2")
    _seed_global_auto_state("srv-1")
    applied = _install_fake_selector_runtime(monkeypatch)
    probed_ids: list[str] = []

    def disable_during_probe(server_ids, **_kwargs):
        probed_ids.extend(server_ids)
        # The module setter uses the shared writer guard; emulate its durable
        # state transition after selection's optimistic check/probe phase.
        with selector_service.xray_writer_guard(timeout_seconds=2.0):
            _set_selector_module_enabled(False)
        return [
            {"status": "success", "last_ping_ms": 10 if server_id == "srv-1" else 30,
             "error_code": None, "error_message": None, "latency_label": "ok",
             "updated_state": False, "checked_at": "2026-12-02T00:00:00+00:00"}
            for server_id in server_ids
        ]

    monkeypatch.setattr(selector_service, "check_server_delays", disable_during_probe)
    result = select_vpn_auto_server(
        apply=True,
        check_on_demand=True,
        exclude_active=exclude_active,
        post_check=False,
        origin="watchdog",
    )

    assert result["ok"] is False
    assert result["applied"] is False
    assert result["selection_outcome"] == "deferred"
    assert result["error_code"] == "SELECTOR_MODULE_DISABLED"
    assert result["auto_transition"]["outcome"] == "deferred"
    assert probed_ids == expected_probe_ids
    assert applied == []
    assert get_routing_global_state()["active_auto_server_id"] == "srv-1"
    with db_session() as connection:
        provenance = connection.execute(
            "SELECT value_json FROM settings WHERE key='routing.auto_selection_provenance'"
        ).fetchone()
    assert provenance is None


def _install_synthetic_generation_owner(monkeypatch, tmp_path: Path) -> None:
    """Exercise real fixed generation reservation/publication around fake native I/O."""
    import hashlib
    from uuid import uuid4

    from fwrouter_api.services import core_intent, mihomo_config_paths, mihomo_reconcile, mihomo_runtime
    from fwrouter_api.adapters.xray_common import xray_writer_guard

    context = {
        "boot_id": "00000000-0000-0000-0000-000000000001",
        "network_namespace_inode": "1",
    }
    incarnation = "synthetic-test-incarnation"
    base_config = tmp_path / "managed-mihomo.yaml"
    base_config.write_text("proxy-groups: []\n", encoding="utf-8")
    monkeypatch.setattr(core_intent, "read_core_runtime_context", lambda: dict(context))
    monkeypatch.setattr(mihomo_runtime, "get_mihomo_runtime_incarnation", lambda **_kwargs: incarnation)
    monkeypatch.setattr(mihomo_reconcile, "_mihomo_incarnation", lambda: incarnation)
    monkeypatch.setattr(mihomo_config_paths, "_resolved_base_config_path", lambda: str(base_config))
    monkeypatch.setattr(
        mihomo_config_paths,
        "_resolved_candidate_config_path",
        lambda: str(tmp_path / "managed-mihomo-candidate.yaml"),
    )

    def fake_reconcile(
        *, routing, job_id, verification_callback, generation_materialization_callback=None,
        generation_reservation_callback=None, generation_completion_callback=None,
        fixed_generation_reservation=None,
    ):
        assert fixed_generation_reservation is None, "synthetic owner does not model reservation resume"
        with db_session() as connection:
            from fwrouter_api.services.vpn_auto_selection_state import read_selection_revision

            revision = read_selection_revision(connection)
        operation_id = str(uuid4())
        config_hash = hashlib.sha256(base_config.read_bytes()).hexdigest()
        if callable(generation_reservation_callback) and callable(generation_completion_callback):
            from fwrouter_api.services.server_global_selection import _capture_fixed_apply_context

            owner_token = _capture_fixed_apply_context(routing)
            assert owner_token is not None
            assert owner_token["selection_revision"] == revision
            before_bytes = base_config.read_bytes()
            candidate_path = Path(mihomo_config_paths._resolved_candidate_config_path())
            candidate_path.write_bytes(before_bytes)
            config_hash = hashlib.sha256(before_bytes).hexdigest()
            checkpoint = mihomo_reconcile._write_fixed_generation_checkpoint(operation_id, before_bytes)
            assert checkpoint is not None
            reservation = {
                "schema": "mihomo-fixed-generation-reservation/v1",
                "operation_id": operation_id,
                "job_id": job_id,
                "before_revision": revision,
                "selection_revision": revision + 1,
                "input_fingerprint_hash": owner_token["input_hash"],
                "candidate_config_hash": config_hash,
                "before_active_config_hash": owner_token["active_config_hash"],
                "before_runtime_incarnation": owner_token["runtime_incarnation"],
                "checkpoint_ref": checkpoint,
            }
            with xray_writer_guard(timeout_seconds=30.0):
                reserved = generation_reservation_callback(
                    mode="reserve", reservation=reservation,
                    expected_selection_revision=revision,
                )
            assert reserved == {
                "ok": True, "before_revision": revision,
                "selection_revision": revision + 1,
            }
            revision = revision + 1
        else:
            reservation = None
        verification = verification_callback(
            operation_id=operation_id,
            expected_selection_revision=revision,
        )
        if reservation is not None:
            assert verification.get("ok") is True, verification
        native_proof = {
            "ok": True,
            "native_top_level_rules_match": True,
            "selector_membership_matches": True,
            "guarded_rules_match": True,
        }
        if reservation is not None:
            with xray_writer_guard(timeout_seconds=30.0):
                validated = generation_reservation_callback(
                    mode="validate", operation_id=operation_id, reservation=reservation,
                    expected_selection_revision=revision,
                    candidate_config_hash=config_hash,
                    input_fingerprint_hash=reservation["input_fingerprint_hash"],
                    active_config_hash=owner_token["active_config_hash"],
                    runtime_incarnation=incarnation,
                )
                assert validated == {
                    "ok": True, "before_revision": revision - 1,
                    "selection_revision": revision,
                }
                receipt = {
                    "schema": "mihomo-fixed-generation-receipt/v1",
                    "operation_id": operation_id,
                    "job_id": job_id,
                    "before_revision": revision - 1,
                    "selection_revision": revision,
                    "input_fingerprint_hash": reservation["input_fingerprint_hash"],
                    "candidate_config_hash": config_hash,
                    "active_config_hash": owner_token["active_config_hash"],
                    "runtime_incarnation": incarnation,
                    "native_udp_policy_verified": True,
                    "native_top_level_rules_match": True,
                    "native_selector_membership_matches": True,
                    "guarded_rules_match": True,
                    "publication_verified": True,
                    "unchanged_config": False,
                }
                published = generation_completion_callback(
                    operation_id=operation_id,
                    expected_selection_revision=revision,
                    receipt=receipt,
                )
                assert published == {"ok": True}
        return {
            "ok": bool(verification.get("ok")),
            "operation_id": operation_id,
            "job_id": job_id,
            "verification_callback_result": verification,
            "native_udp_policy_proof": native_proof,
            "reentry_generation_fence": {
                "schema": "mihomo-reentry-generation-fence/v1",
                "operation_id": operation_id,
                "job_id": job_id,
                "before_revision": revision - 1 if reservation is not None else revision,
                "selection_revision": revision,
                "runtime_incarnation": incarnation,
                "active_config_hash": reservation["before_active_config_hash"] if reservation is not None else config_hash,
                "native_proof_verified": True,
                "publication_verified": True,
                "unchanged_config": reservation is None,
            },
        }

    monkeypatch.setattr(mihomo_reconcile, "reconcile_mihomo_runtime", fake_reconcile)
    from fwrouter_api.services import mihomo_config_status

    def synthetic_fixed_membership_proof(_routing, *, require_selected=False):
        from fwrouter_api.adapters.mihomo import DEFAULT_MIHOMO_ADAPTER

        target = "Fixed Display [ab12cd34]"
        selected = DEFAULT_MIHOMO_ADAPTER.get_active_server_id() == target
        return {
            "ok": not require_selected or selected,
            "fixed_runtime_target": target,
            "vpn_global_now": target if selected else "REJECT",
            "vpn_global_selected_target": target if selected else "REJECT",
            "config_membership_ok": True,
            "native_membership_ok": True,
            "logical_group_native_membership_ok": True,
            "selected_fixed_target": selected,
        }

    monkeypatch.setattr(
        mihomo_config_status,
        "mihomo_runtime_satisfies_routing",
        lambda _routing: {"ok": True, "reason": "synthetic isolated owner proof"},
    )
    monkeypatch.setattr(
        mihomo_config_status,
        "mihomo_runtime_fixed_target_materialized",
        synthetic_fixed_membership_proof,
    )


def _seed_ping_state(
    server_id: str,
    *,
    status: str = "success",
    last_ping_ms: int | None = 100,
    checked_by: str = "watchdog",
    source: str = "watchdog",
) -> None:
    with db_session() as connection:
        connection.execute(
            """
            INSERT INTO server_ping_state (
                server_id,
                status,
                last_ping_ms,
                checked_at,
                checked_by,
                metadata_json
            )
            VALUES (?, ?, ?, CURRENT_TIMESTAMP, ?, json(?))
            ON CONFLICT(server_id) DO UPDATE SET
                status = excluded.status,
                last_ping_ms = excluded.last_ping_ms,
                checked_at = excluded.checked_at,
                checked_by = excluded.checked_by,
                metadata_json = excluded.metadata_json
            """,
            (
                server_id,
                status,
                last_ping_ms,
                checked_by,
                json.dumps({"source": source}, ensure_ascii=False, sort_keys=True),
            ),
        )


def test_runtime_health_uses_shared_snapshot_only_for_read_only_calls(monkeypatch) -> None:
    class _Operations:
        def __init__(self):
            self.calls = 0

        def health(self):
            self.calls += 1
            return {"source": "fresh", "call": self.calls}

    operations = _Operations()
    cache_calls = []

    def shared_snapshot(adapter):
        cache_calls.append(adapter)
        return {"source": "cached"}

    monkeypatch.setattr(selector_service, "get_readonly_mihomo_health", shared_snapshot)
    adapter = {"adapter_id": "mihomo", "capabilities": [RUNTIME_CAPABILITY_HEALTH]}

    read_health, read_error = selector_service._runtime_health_or_error(
        adapter, operations, read_only=True,
    )
    fresh_health, fresh_error = selector_service._runtime_health_or_error(adapter, operations)

    assert read_error is None and read_health == {"source": "cached"}
    assert fresh_error is None and fresh_health == {"source": "fresh", "call": 1}
    assert cache_calls == [operations]
    assert operations.calls == 1


def _seed_canonical_health(server_id: str, status: str, latency_ms: int | None, *, lane: str = "background", checked_at: str = "CURRENT_TIMESTAMP") -> None:
    with db_session() as connection:
        connection.execute(
            "INSERT INTO logical_server_topology (logical_server_id, topology_kind, selection_policy, active_member_id) VALUES (?, 'logical_multi', 'fallback', ?)",
            (server_id, f"{server_id}:member"),
        )
        connection.execute(
            "INSERT INTO logical_server_members (logical_server_id, member_id, member_runtime_name, member_config_json, transport_fingerprint, member_order) VALUES (?, ?, ?, '{}', 'test', 0)",
            (server_id, f"{server_id}:member", server_id),
        )
        connection.execute(
            "INSERT INTO logical_server_member_health (logical_server_id, member_id, provider_role, status, latency_ms, checked_at, evidence_json) VALUES (?, ?, 'vpn_dataplane', ?, ?, " + ("datetime('now', '-4000 seconds')" if checked_at == "stale" else "CURRENT_TIMESTAMP") + ", json(?))",
            (server_id, f"{server_id}:member", status, latency_ms, json.dumps({"probe_lane": lane, "evidence_source": "runtime_native"})),
        )


def test_selector_uses_canonical_health_with_legacy_fallback_and_manual_exclusion(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    for server_id in ("canonical-slow", "canonical-fast", "canonical-failed", "canonical-stale", "canonical-manual", "legacy-good", "legacy-manual"):
        _seed_server(server_id)
    _seed_ping_state("canonical-slow", last_ping_ms=10)
    _seed_ping_state("canonical-fast", last_ping_ms=900)
    _seed_ping_state("canonical-failed", last_ping_ms=1)
    _seed_ping_state("canonical-stale", last_ping_ms=1)
    _seed_ping_state("canonical-manual", last_ping_ms=1)
    _seed_ping_state("legacy-good", last_ping_ms=70)
    _seed_ping_state("legacy-manual", last_ping_ms=1, checked_by="admin_ui", source="manual")
    _seed_canonical_health("canonical-slow", "healthy", 100)
    _seed_canonical_health("canonical-fast", "healthy", 40)
    _seed_canonical_health("canonical-failed", "failed", None)
    _seed_canonical_health("canonical-stale", "healthy", 1, checked_at="stale")
    _seed_canonical_health("canonical-manual", "healthy", 1, lane="manual")

    candidates = {item["server_id"]: item for item in _load_selector_candidates()}
    assert candidates["canonical-fast"]["ping"]["last_ping_ms"] == 40
    assert candidates["canonical-failed"]["ping"]["status"] == "failed"
    assert candidates["canonical-stale"]["ping"]["status"] == "unknown"
    assert candidates["canonical-manual"]["ping"]["status"] == "unknown"
    assert candidates["legacy-good"]["ping"]["last_ping_ms"] == 70
    assert candidates["legacy-manual"]["ping"]["status"] == "unknown"
    selected, _ = _select_candidate_with_priority(list(candidates.values()))
    assert selected["server_id"] == "canonical-fast"


def test_selection_basis_reports_canonical_and_legacy_read_models(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    for server_id, priority in (("canonical-raw-fast", 0), ("canonical-weighted", 3), ("legacy-fallback", 0)):
        _seed_server(server_id, vpn_auto_priority=priority)
    _seed_ping_state("canonical-raw-fast", last_ping_ms=30)
    _seed_ping_state("canonical-weighted", last_ping_ms=900)
    _seed_ping_state("legacy-fallback", last_ping_ms=80)
    _seed_canonical_health("canonical-raw-fast", "healthy", 30)
    _seed_canonical_health("canonical-weighted", "healthy", 75)

    runtime = SimpleNamespace(
        health=lambda: SimpleNamespace(
            runtime_state="running", active_server_id=None,
            details={"selectors": {"vpn_auto_targets": ["canonical-raw-fast", "canonical-weighted", "legacy-fallback"]}},
        ),
        list_servers=lambda: [SimpleNamespace(server_id=value) for value in ("canonical-raw-fast", "canonical-weighted", "legacy-fallback")],
        apply_server=lambda server_id: None,
    )
    adapter = {
        "adapter_id": "test-runtime",
        "capabilities": ["health", "list_servers", "apply_server"],
    }
    monkeypatch.setattr("fwrouter_api.services.selector._active_selector_runtime", lambda: (adapter, runtime))

    canonical = select_vpn_auto_server(apply=False, reason="selection-basis-test")
    assert canonical["selected_server_id"] == "canonical-weighted"
    assert canonical["selected_ping"]["source"] == "canonical_health"
    assert canonical["selection_basis"] == "canonical effective-member health and latency with vpn-auto priority"

    with db_session() as connection:
        connection.execute("UPDATE server_preferences SET vpn_auto = 0 WHERE server_id IN ('canonical-raw-fast', 'canonical-weighted')")
        connection.execute("UPDATE server_preferences SET vpn_auto = 1 WHERE server_id = 'legacy-fallback'")
    legacy = select_vpn_auto_server(apply=False, reason="selection-basis-test")
    assert legacy["selected_server_id"] == "legacy-fallback"
    assert legacy["selected_ping"]["source"] == "watchdog"
    assert legacy["selection_basis"] == "stored server_ping_state, then known latency, then server name"


def _client() -> TestClient:
    return TestClient(create_app(enable_startup_tasks=False))


def _routing_rows() -> list[dict[str, object]]:
    with db_session() as connection:
        rows = connection.execute("SELECT * FROM routing_global_state ORDER BY id").fetchall()
    return [dict(row) for row in rows]


def test_select_vpn_auto_server_uses_registered_fake_runtime_adapter(
    monkeypatch,
    tmp_path: Path,
) -> None:
    from fwrouter_api.services import runtime_adapters

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_server("srv-1")
    _seed_server("srv-2")
    _seed_global_auto_state("srv-1")
    calls: list[str] = []

    fake_runtime = SimpleNamespace(
        health=lambda: SimpleNamespace(
            runtime_state="running",
            active_server_id="srv-1",
            details={"selectors": {"vpn_auto_now": "srv-1", "vpn_auto_targets": ["srv-1", "srv-2", "DIRECT"]}},
        ),
        list_servers=lambda: [
            SimpleNamespace(server_id="srv-1"),
            SimpleNamespace(server_id="srv-2"),
        ],
        apply_server=lambda server_id: (
            calls.append(server_id)
            or SimpleNamespace(
                    ok=True,
                    active_server_id=server_id,
                    details={"selector_after": server_id},
                    to_dict=lambda: {"ok": True, "active_server_id": server_id},
            )
        ),
    )
    monkeypatch.setattr(runtime_adapters, "_RUNTIME_ADAPTER_REGISTRY", [])
    register_runtime_adapter(
        RuntimeAdapterRegistration(
            role=RUNTIME_ROLE_VPN_DATAPLANE,
            adapter_id="fake-vpn-runtime",
            capabilities=frozenset(
                {
                    RUNTIME_CAPABILITY_HEALTH,
                    RUNTIME_CAPABILITY_LIST_SERVERS,
                    RUNTIME_CAPABILITY_APPLY_SERVER,
                }
            ),
            priority=100,
            replacement_targets=frozenset({"vpn-runtime"}),
            resolver=lambda: {
                "role": RUNTIME_ROLE_VPN_DATAPLANE,
                "adapter_id": "fake-vpn-runtime",
                "lifecycle_mode": "external",
                "ready": True,
                "source": {"kind": "fake"},
            },
            operations_factory=lambda adapter: fake_runtime,
        )
    )
    monkeypatch.setattr(
        "fwrouter_api.services.selector.check_server_delay",
        lambda server_id, **kwargs: {
            "ok": True,
            "server_id": server_id,
            "status": "success",
            "last_ping_ms": 10 if server_id == "srv-2" else 50,
            "latency_label": "ok",
            "checked_by": kwargs.get("checked_by"),
            "test_url": "https://example.test/generate_204",
            "timeout_ms": kwargs.get("timeout_ms"),
            "error_code": None,
            "error_message": None,
            "updated_state": kwargs.get("update_state", False),
            "probe_backend": "runtime_native",
        },
    )

    result = select_vpn_auto_server(
        apply=True,
        reason="pytest-fake-runtime",
        exclude_active=True,
        post_check=False,
    )

    assert result["ok"] is True, result
    assert result["runtime_adapter_id"] == "fake-vpn-runtime"
    assert result["selected_server_id"] == "srv-2"
    assert result["active_after"] == "srv-2"
    assert {item["probe_backend"] for item in result["on_demand"]["results"]} == {"runtime_native"}
    assert calls == ["srv-2"]


def test_select_vpn_auto_server_persists_active_auto_server_id_after_apply(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_server("srv-1")
    _seed_server("srv-2")
    _seed_global_auto_state("srv-1")

    monkeypatch.setattr(
        "fwrouter_api.services.runtime_adapters.DEFAULT_MIHOMO_ADAPTER",
        SimpleNamespace(
            health=lambda: SimpleNamespace(active_server_id="srv-1", details={"selectors": {"vpn_auto_now": "srv-1"}}),
            list_servers=lambda: [
                SimpleNamespace(server_id="srv-1"),
                SimpleNamespace(server_id="srv-2"),
            ],
            apply_server=lambda server_id: SimpleNamespace(
                ok=True,
                active_server_id=server_id,
                details={"selector_after": server_id},
                to_dict=lambda: {
                    "ok": True,
                    "active_server_id": server_id,
                },
            ),
        ),
    )
    def _fake_check_server_delay(server_id: str, **kwargs):
        return {
            "ok": True,
            "server_id": server_id,
            "status": "success",
            "last_ping_ms": 25 if server_id == "srv-2" else 50,
            "latency_label": "ok",
            "checked_by": kwargs.get("checked_by"),
            "test_url": "https://example.test/generate_204",
            "timeout_ms": kwargs.get("timeout_ms"),
            "error_code": None,
            "error_message": None,
            "updated_state": kwargs.get("update_state", False),
        }

    monkeypatch.setattr(
        "fwrouter_api.services.selector.check_server_delay",
        _fake_check_server_delay,
    )

    result = select_vpn_auto_server(
        apply=True,
        reason="pytest",
        exclude_active=True,
        post_check=True,
    )

    routing = get_routing_global_state()

    assert result["ok"] is True
    assert result["selected_server_id"] == "srv-2"
    assert result["active_after"] == "srv-2"
    assert routing is not None
    assert routing["active_auto_server_id"] == "srv-2"
    with db_session() as connection:
        event = connection.execute(
            "SELECT details_json FROM operational_logs WHERE event_type = 'vpn_auto_server_switched' ORDER BY created_at DESC LIMIT 1"
        ).fetchone()
    details = json.loads(event["details_json"])
    assert details["reason_code"] == "automatic_selection"
    assert details["result"] == "success"
    assert details["source"] == "selector"


@pytest.mark.parametrize("case", ["missing", "noncallable", "same-active"])
def test_selector_switch_requires_callable_only_for_native_apply(
    monkeypatch, tmp_path: Path, case: str,
) -> None:
    from fwrouter_api.routes.selector import SwitchVpnAutoRequest, switch_vpn_auto_selector_endpoint
    from fwrouter_api.services import runtime_adapters
    from fwrouter_api.services.vpn_auto_selection_state import commit_active_selection, read_selection_fence

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_server("srv-1")
    _seed_server("srv-2")
    _seed_global_auto_state("srv-1")
    with db_session() as connection:
        initial = read_selection_fence(connection)
        assert commit_active_selection(
            connection,
            expected_revision=initial["revision"],
            expected_active_server_id="srv-1",
            expected_provenance_decision_id=initial["decision_id"],
            server_id="srv-1",
            provenance={"decision_id": "original-decision", "selected_server_id": "srv-1"},
        ) == initial["revision"] + 1
        before = read_selection_fence(connection)

    health_guards: list[bool] = []
    inventory_guards: list[bool] = []
    probe_ids: list[list[str]] = []

    def health():
        health_guards.append(selector_service.xray_writer_guard_is_held())
        return SimpleNamespace(
            runtime_state="running",
            active_server_id="srv-1",
            details={"selectors": {"vpn_auto_now": "srv-1", "vpn_auto_targets": ["srv-1", "srv-2"]}},
        )

    def list_servers():
        inventory_guards.append(selector_service.xray_writer_guard_is_held())
        return [SimpleNamespace(server_id="srv-1"), SimpleNamespace(server_id="srv-2")]

    def preprobe(ids, **kwargs):
        assert not selector_service.xray_writer_guard_is_held()
        assert kwargs["update_state"] is False
        assert kwargs["expected_selection_revision"] == before["revision"]
        probe_ids.append(list(ids))
        return [
            {
                "status": "success",
                "last_ping_ms": 10 if server_id == "srv-1" else 30,
                "latency_label": "ok",
                "error_code": None,
                "updated_state": False,
            }
            for server_id in ids
        ]

    def forbid_postprobe(*args, **kwargs):
        pytest.fail("unexpected post-switch probe")

    runtime = SimpleNamespace(
        health=health, list_servers=list_servers, runtime_incarnation=lambda: "synthetic-incarnation",
    )
    if case == "noncallable":
        runtime.apply_server = "not-callable"
    monkeypatch.setattr(runtime_adapters, "_RUNTIME_ADAPTER_REGISTRY", [])
    register_runtime_adapter(RuntimeAdapterRegistration(
        role=RUNTIME_ROLE_VPN_DATAPLANE,
        adapter_id="synthetic-native-switch",
        capabilities=frozenset({
            RUNTIME_CAPABILITY_HEALTH, RUNTIME_CAPABILITY_LIST_SERVERS, RUNTIME_CAPABILITY_APPLY_SERVER,
        }),
        priority=100,
        replacement_targets=frozenset({"mihomo"}),
        resolver=lambda: {"lifecycle_mode": "external", "ready": True, "source": {"kind": "test"}},
        operations_factory=lambda _adapter: runtime,
    ))
    monkeypatch.setattr(selector_service, "check_server_delays", preprobe)
    monkeypatch.setattr(selector_service, "check_server_delay", forbid_postprobe)

    same_active = case == "same-active"
    response = switch_vpn_auto_selector_endpoint(SwitchVpnAutoRequest(
        confirm_switch=True,
        requested_by="external_client",
        management_context={"client_name": "pytest", "action": "switch_best_vpn_auto_server"},
        exclude_active=not same_active,
        update_ping_state=False,
    ))
    assert response.error is None
    assert response.ok is same_active
    result = response.data["selector"]
    assert result["runtime_adapter_id"] == "synthetic-native-switch"
    assert result["management_attribution"]["attribution_complete"] is True
    assert result["apply"] is True and result["applied"] is False
    assert result["apply_result"] is None
    assert result["active_before"] == result["active_after"] == "srv-1"
    assert result["selected_server_id"] == ("srv-1" if same_active else "srv-2")
    assert result["operation_id"]
    assert result["selection_revision"] == before["revision"]
    assert result["post_check"]["status"] == "not_run"
    assert result["post_switch_check"] is None
    assert health_guards == [False, True]
    assert inventory_guards == [False]
    assert len(probe_ids) == 1
    assert sorted(probe_ids[0]) == (["srv-1", "srv-2"] if same_active else ["srv-2"])

    with db_session() as connection:
        assert read_selection_fence(connection) == before
        events = connection.execute(
            "SELECT event_type, details_json FROM operational_logs"
            " WHERE event_type IN ('server_selection_noop', 'vpn_auto_server_switched')"
        ).fetchall()

    transition = result["auto_transition"]
    assert transition["active_before_id"] == transition["active_after_id"] == "srv-1"
    if same_active:
        assert result["ok"] is True and result["noop"] is True
        assert result["selection_outcome"] == transition["outcome"] == "noop"
        assert transition["selector_readback"] == "matched_before"
        assert transition["changed"] is False
        assert [row["event_type"] for row in events] == ["server_selection_noop"]
        assert json.loads(events[0]["details_json"])["result"] == "no_op"
    else:
        assert result["ok"] is False
        assert result["error_code"] == "VPN_RUNTIME_SELECTOR_UNSUPPORTED"
        assert result["selection_outcome"] == transition["outcome"] == "failed"
        assert transition["selected_server_id"] == "srv-2"
        assert transition["changed"] is None
        assert transition["selector_readback"] == "unconfirmed"
        assert transition["correlation_id"] is None
        assert result["effective_route"]["changed"] is None
        assert result["effective_route"]["traffic_impact_confirmed"] is False
        assert result["fail_open_direct_recommended"] is False
        assert "selection_provenance" not in result
        assert "active_after_identity_status" not in result
        assert "selector_readback_matches" not in result
        assert events == []


def test_selector_probe_barrier_rejects_newer_selection_revision_without_apply(monkeypatch, tmp_path: Path) -> None:
    from fwrouter_api.services import runtime_adapters
    from fwrouter_api.services import vpn_auto_exclusive

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_server("srv-1")
    _seed_server("srv-2")
    _seed_global_auto_state("srv-1")
    applied: list[str] = []
    fake_runtime = SimpleNamespace(
        health=lambda: SimpleNamespace(active_server_id="srv-1", details={
            "selectors": {"vpn_auto_now": "srv-1", "vpn_auto_targets": ["srv-1", "srv-2"]},
        }),
        list_servers=lambda: [SimpleNamespace(server_id="srv-1"), SimpleNamespace(server_id="srv-2")],
        apply_server=lambda target: applied.append(target) or SimpleNamespace(
            ok=True, details={"selector_after": target}, to_dict=lambda: {"ok": True},
        ),
    )
    monkeypatch.setattr(runtime_adapters, "_RUNTIME_ADAPTER_REGISTRY", [])
    register_runtime_adapter(RuntimeAdapterRegistration(
        role=RUNTIME_ROLE_VPN_DATAPLANE, adapter_id="barrier-runtime",
        capabilities=frozenset({RUNTIME_CAPABILITY_HEALTH, RUNTIME_CAPABILITY_LIST_SERVERS, RUNTIME_CAPABILITY_APPLY_SERVER}),
        priority=100, replacement_targets=frozenset({"vpn-runtime"}),
        resolver=lambda: {"role": RUNTIME_ROLE_VPN_DATAPLANE, "adapter_id": "barrier-runtime", "lifecycle_mode": "external", "ready": True, "source": {"kind": "test"}},
        operations_factory=lambda _adapter: fake_runtime,
    ))

    def probe(server_ids, **_kwargs):
        # Deterministic barrier: the real exclusive-intent writer commits
        # while candidate network probes run.
        monkeypatch.setattr(vpn_auto_exclusive, "validate_exclusive_source",
                            lambda source: {"ok": True, "source_ref": source})
        assert vpn_auto_exclusive.save_vpn_auto_exclusive_source_ref(
            "src:" + "a" * 64, requested_by="pytest",
        )["changed"] is True
        return [{"status": "success", "last_ping_ms": 10, "error_code": None,
                 "error_message": None, "latency_label": "ok", "updated_state": False}
                for _server_id in server_ids]

    monkeypatch.setattr("fwrouter_api.services.selector.check_server_delays", probe)
    result = select_vpn_auto_server(apply=True, exclude_active=True, post_check=False, origin="watchdog")

    assert result["error_code"] in {"VPN_AUTO_SELECTION_STALE_SNAPSHOT", "VPN_AUTO_SELECTION_STALE_STATE"}
    assert result["selection_outcome"] == "deferred"
    assert result["auto_transition"]["outcome"] == "deferred"
    assert result["retryable"] is True
    assert applied == []
    assert get_routing_global_state()["active_auto_server_id"] == "srv-1"


def test_server_preference_revalidates_exclusive_scope_inside_writer_transaction(monkeypatch, tmp_path: Path) -> None:
    from contextlib import contextmanager

    from fwrouter_api.adapters import xray_common
    from fwrouter_api.services import server_preferences
    from fwrouter_api.services.subscription import _source_id
    from fwrouter_api.services.vpn_auto_selection_state import advance_selection_revision

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    source_a = _source_id("https://one.example/sub")
    source_b = _source_id("https://two.example/sub")
    _seed_server("srv-exclusive-race", vpn_auto=False)
    with db_session() as connection:
        connection.execute(
            "INSERT INTO subscription_server_memberships (source_id, server_id, source_url, entry_identity_hash, is_active) VALUES (?, ?, ?, ?, 1)",
            (source_a, "srv-exclusive-race", "https://one.example/sub", "entry"),
        )
        connection.execute(
            """INSERT INTO provider_bindings(
                   source_ref, provider_id, resource_id, logical_server_id,
                   protocol, enabled, updated_at
               ) VALUES (?, 'pytest', 'resource', 'srv-exclusive-race', 'vless', 1, 0)""",
            (source_a,),
        )
        connection.execute(
            "INSERT INTO settings (key, value_json) VALUES ('vpn_auto_exclusive_source_ref', ?)",
            (json.dumps({"source_ref": source_a}),),
        )

    real_guard = xray_common.xray_writer_guard

    @contextmanager
    def change_scope_at_lock_entry(*, timeout_seconds=None):
        with real_guard(timeout_seconds=timeout_seconds):
            # Simulate a competing exclusive-source intent committed after the
            # optimistic precheck but before this preference write's TX.
            with db_session() as connection:
                connection.execute(
                    "UPDATE settings SET value_json=? WHERE key='vpn_auto_exclusive_source_ref'",
                    (json.dumps({"source_ref": source_b}),),
                )
                advance_selection_revision(connection)
            yield

    monkeypatch.setattr(server_preferences, "xray_writer_guard", change_scope_at_lock_entry)
    result = server_preferences.update_server_preferences(
        "srv-exclusive-race", vpn_auto=True, reconcile_mihomo=False,
    )

    assert result["ok"] is False
    assert result["error_code"] == "VPN_AUTO_EXCLUSIVE_SOURCE"
    with db_session() as connection:
        row = connection.execute(
            "SELECT vpn_auto FROM server_preferences WHERE server_id='srv-exclusive-race'"
        ).fetchone()
        assert row is None or row["vpn_auto"] == 0


def test_two_concurrent_selectors_from_same_snapshot_only_one_applies(monkeypatch, tmp_path: Path) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier, Lock
    from fwrouter_api.services import runtime_adapters

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_server("srv-1")
    _seed_server("srv-2")
    _seed_global_auto_state("srv-1")
    probe_barrier = Barrier(2)
    applied: list[str] = []
    apply_lock = Lock()
    active = {"target": "srv-1"}
    fake_runtime = SimpleNamespace(
        health=lambda: SimpleNamespace(active_server_id=active["target"], details={
            "selectors": {"vpn_auto_now": active["target"], "vpn_auto_targets": ["srv-1", "srv-2"]},
        }),
        list_servers=lambda: [SimpleNamespace(server_id="srv-1"), SimpleNamespace(server_id="srv-2")],
        apply_server=lambda target: (
            apply_lock.acquire(), applied.append(target), active.__setitem__("target", target),
            apply_lock.release(),
            SimpleNamespace(ok=True, details={"selector_after": target}, to_dict=lambda: {"ok": True}),
        )[-1],
    )
    monkeypatch.setattr(runtime_adapters, "_RUNTIME_ADAPTER_REGISTRY", [])
    register_runtime_adapter(RuntimeAdapterRegistration(
        role=RUNTIME_ROLE_VPN_DATAPLANE, adapter_id="same-snapshot-runtime",
        capabilities=frozenset({RUNTIME_CAPABILITY_HEALTH, RUNTIME_CAPABILITY_LIST_SERVERS, RUNTIME_CAPABILITY_APPLY_SERVER}),
        priority=100, replacement_targets=frozenset({"vpn-runtime"}),
        resolver=lambda: {"role": RUNTIME_ROLE_VPN_DATAPLANE, "adapter_id": "same-snapshot-runtime",
                          "lifecycle_mode": "external", "ready": True, "source": {"kind": "test"}},
        operations_factory=lambda _adapter: fake_runtime,
    ))
    def probe(server_ids, **_kwargs):
        probe_barrier.wait(timeout=2)
        return [{"status": "success", "last_ping_ms": 10, "error_code": None,
                 "error_message": None, "latency_label": "ok", "updated_state": False}
                for _server_id in server_ids]
    monkeypatch.setattr("fwrouter_api.services.selector.check_server_delays", probe)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(select_vpn_auto_server, apply=True, exclude_active=True,
                               post_check=False, origin="watchdog") for _ in range(2)]
        results = [future.result(timeout=10) for future in futures]

    assert len(applied) == 1
    assert applied == ["srv-2"]
    assert sum(result.get("selection_outcome") in {"selected", "success"} for result in results) == 1
    assert sum(result.get("selection_outcome") == "deferred" for result in results) == 1


def test_runtime_target_identity_requires_unique_mapping_and_keeps_logical_id() -> None:
    candidates = [
        {"server_id": "sub:canonical", "runtime_target": "Runtime Group", "server_name": "Human Name"},
        {"server_id": "other", "runtime_target": "duplicate", "server_name": "Other"},
        {"server_id": "other-2", "runtime_target": "duplicate", "server_name": "Other 2"},
    ]
    assert _runtime_target_identity("Runtime Group", candidates) == (
        "sub:canonical", "Human Name", "confirmed"
    )
    assert _runtime_target_identity("duplicate", candidates) == (None, None, "unconfirmed")
    assert _runtime_target_identity("missing", candidates) == (None, None, "unmapped")


def test_api_reason_text_cannot_claim_watchdog_recovery() -> None:
    assert _selector_reason_code("watchdog_failover:healthy", origin="api") == "api_controlled_switch"
    assert _selector_reason_code("watchdog_failover:healthy", origin="watchdog") == "watchdog_failover"


def test_selector_uses_runtime_identity_and_keeps_effective_fixed_route_separate(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_server("logical-old", raw_json={"name": "Runtime old"})
    _seed_server("logical-new", raw_json={"name": "Runtime new"})
    _seed_server("logical-fixed")
    _seed_ping_state("logical-old", last_ping_ms=80)
    _seed_ping_state("logical-new", last_ping_ms=20)
    _seed_global_auto_state("logical-old")
    with db_session() as connection:
        connection.execute(
            "UPDATE routing_global_state SET server_mode = 'fixed', desired_fixed_server_id = 'logical-fixed', applied_fixed_server_id = 'logical-fixed' WHERE id = 1"
        )
    current_runtime_target = {"value": "Runtime old"}
    monkeypatch.setattr(
        "fwrouter_api.services.runtime_adapters.DEFAULT_MIHOMO_ADAPTER",
        SimpleNamespace(
            health=lambda: SimpleNamespace(
                active_server_id="logical-fixed",
                details={"selectors": {"vpn_auto_now": current_runtime_target["value"]}},
            ),
            list_servers=lambda: [
                SimpleNamespace(server_id="Runtime old"),
                SimpleNamespace(server_id="Runtime new"),
                SimpleNamespace(server_id="logical-fixed"),
            ],
            apply_server=lambda target: (
                current_runtime_target.__setitem__("value", target)
                or SimpleNamespace(
                    ok=True,
                    active_server_id="logical-fixed",
                    details={"selector_after": target, "active_after": "logical-fixed"},
                    to_dict=lambda: {"ok": True},
                )
            ),
        ),
    )
    monkeypatch.setattr(
        "fwrouter_api.services.selector.check_server_delays",
        lambda server_ids, **_: [
            {"status": "success", "last_ping_ms": 20 if server_id == "logical-new" else 80, "error_code": None, "error_message": None, "latency_label": "ok", "updated_state": False}
            for server_id in server_ids
        ],
    )

    result = select_vpn_auto_server(
        apply=True,
        reason="watchdog_failover:spoofed",
        origin="api",
        exclude_active=True,
        post_check=False,
    )

    assert result["ok"] is True
    assert result["selected_server_id"] == "logical-new"
    assert result["auto_transition"]["active_before_id"] == "logical-old"
    assert result["auto_transition"]["active_before_runtime_target"] == "Runtime old"
    assert result["auto_transition"]["active_after_id"] == "logical-new"
    assert result["auto_transition"]["changed"] is True
    assert result["effective_route"]["runtime_target_before"] == "logical-fixed"
    assert result["effective_route"]["runtime_target_after"] == "logical-fixed"
    assert result["effective_route"]["changed"] is False
    assert result["auto_transition"]["reason_code"] == "api_controlled_switch"
    with db_session() as connection:
        provenance = connection.execute("SELECT value_json FROM settings WHERE key = 'routing.auto_selection_provenance'").fetchone()
    assert json.loads(provenance["value_json"])["reason_code"] == "api_controlled_switch"

    noop = select_vpn_auto_server(apply=True, reason="pytest", exclude_active=False, post_check=False)
    assert noop["auto_transition"]["outcome"] == "noop"
    assert noop["auto_transition"]["changed"] is False
    with db_session() as connection:
        prior_provenance = connection.execute(
            "SELECT value_json FROM settings WHERE key = 'routing.auto_selection_provenance'"
        ).fetchone()["value_json"]
    api_noop = select_vpn_auto_server(
        apply=True, reason="api_controlled_switch", origin="api",
        exclude_active=False, post_check=False,
    )
    assert api_noop["ok"] is True
    assert api_noop["selection_outcome"] == "noop"
    with db_session() as connection:
        noop_event = connection.execute(
            "SELECT details_json FROM operational_logs WHERE event_type = 'server_selection_noop' ORDER BY created_at DESC LIMIT 1"
        ).fetchone()
        provenance = connection.execute(
            "SELECT value_json FROM settings WHERE key = 'routing.auto_selection_provenance'"
        ).fetchone()
    assert noop_event is not None
    noop_details = json.loads(noop_event["details_json"])
    assert noop_details["result"] == "no_op"
    assert noop_details["changed"] is False
    assert noop_details["source"] == "api"
    assert provenance is not None
    assert provenance["value_json"] == prior_provenance


def test_selector_does_not_confirm_auto_transition_from_effective_readback_only(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_server("logical-old", raw_json={"name": "Runtime old"})
    _seed_server("logical-new", raw_json={"name": "Runtime new"})
    _seed_ping_state("logical-old", last_ping_ms=80)
    _seed_ping_state("logical-new", last_ping_ms=20)
    _seed_global_auto_state("logical-old")
    monkeypatch.setattr(
        "fwrouter_api.services.runtime_adapters.DEFAULT_MIHOMO_ADAPTER",
        SimpleNamespace(
            health=lambda: SimpleNamespace(active_server_id="logical-old", details={"selectors": {"vpn_auto_now": "Runtime old"}}),
            list_servers=lambda: [SimpleNamespace(server_id="Runtime old"), SimpleNamespace(server_id="Runtime new")],
            apply_server=lambda target: SimpleNamespace(
                ok=True,
                active_server_id=target,
                details={"active_after": target},
                to_dict=lambda: {"ok": True},
            ),
        ),
    )
    monkeypatch.setattr(
        "fwrouter_api.services.selector.check_server_delays",
        lambda server_ids, **_: [
            {"status": "success", "last_ping_ms": 20 if server_id == "logical-new" else 80, "error_code": None, "error_message": None, "latency_label": "ok", "updated_state": False}
            for server_id in server_ids
        ],
    )

    result = select_vpn_auto_server(apply=True, reason="pytest", exclude_active=True, post_check=False)

    assert result["selection_outcome"] == "unconfirmed"
    assert result["ok"] is False
    assert result["applied"] is True  # Runtime command succeeded, readback did not confirm selection.
    assert result["auto_transition"]["active_after_runtime_target"] is None
    assert result["auto_transition"]["changed"] is None
    with db_session() as connection:
        routing = connection.execute("SELECT active_auto_server_id FROM routing_global_state WHERE id = 1").fetchone()
        provenance = connection.execute("SELECT value_json FROM settings WHERE key = 'routing.auto_selection_provenance'").fetchone()
    assert routing["active_auto_server_id"] == "logical-old"
    assert provenance is None


def test_unconfirmed_selector_outcome_changed_is_nullable_only_for_apply(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    ensure_routing_global_state()

    class UnreachableRuntime:
        def health(self):
            raise RuntimeError("controller unavailable")

    monkeypatch.setattr(
        "fwrouter_api.services.selector._active_selector_runtime",
        lambda: ({"adapter_id": "mihomo", "capabilities": {RUNTIME_CAPABILITY_HEALTH}}, UnreachableRuntime()),
    )

    applied = select_vpn_auto_server(apply=True, reason="pytest", post_check=False)
    dry_run = select_vpn_auto_server(apply=False, reason="pytest", post_check=False)

    assert applied["error_code"] == "MIHOMO_CONTROLLER_UNREACHABLE"
    assert applied["effective_route"]["changed"] is None
    assert dry_run["effective_route"]["changed"] is False


def test_vpn_auto_failover_does_not_reset_membership_or_manual_priority(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_server("srv-dead", vpn_auto=True, vpn_auto_priority=4, vpn_auto_priority_origin="manual")
    _seed_server("srv-next", vpn_auto=True, vpn_auto_priority=1, vpn_auto_priority_origin="auto")
    _seed_global_auto_state("srv-dead")

    monkeypatch.setattr(
        "fwrouter_api.services.runtime_adapters.DEFAULT_MIHOMO_ADAPTER",
        SimpleNamespace(
            health=lambda: SimpleNamespace(active_server_id="srv-dead"),
            list_servers=lambda: [
                SimpleNamespace(server_id="srv-dead"),
                SimpleNamespace(server_id="srv-next"),
            ],
            apply_server=lambda server_id: SimpleNamespace(
                ok=True,
                active_server_id=server_id,
                details={"selector_after": server_id},
                to_dict=lambda: {
                    "ok": True,
                    "active_server_id": server_id,
                },
            ),
        ),
    )

    monkeypatch.setattr(
        "fwrouter_api.services.selector.check_server_delay",
        lambda server_id, **kwargs: {
            "ok": server_id == "srv-next",
            "server_id": server_id,
            "status": "success" if server_id == "srv-next" else "failed",
            "last_ping_ms": 25 if server_id == "srv-next" else None,
            "latency_label": "25 ms" if server_id == "srv-next" else "timeout",
            "checked_by": kwargs.get("checked_by"),
            "test_url": "https://example.test/generate_204",
            "timeout_ms": kwargs.get("timeout_ms"),
            "error_code": None if server_id == "srv-next" else "SERVER_DELAY_CHECK_FAILED",
            "error_message": None if server_id == "srv-next" else "timeout",
            "updated_state": kwargs.get("update_state", False),
        },
    )

    result = select_vpn_auto_server(
        apply=True,
        reason="watchdog_failover:pytest",
        check_on_demand=True,
        exclude_active=True,
        post_check=False,
    )

    with db_session() as connection:
        rows = connection.execute(
            """
            SELECT server_id, vpn_auto, vpn_auto_priority, vpn_auto_priority_origin
            FROM server_preferences
            WHERE server_id IN ('srv-dead', 'srv-next')
            ORDER BY server_id
            """
        ).fetchall()

    prefs = {row["server_id"]: dict(row) for row in rows}
    assert result["ok"] is True
    assert result["selected_server_id"] == "srv-next"
    assert prefs["srv-dead"]["vpn_auto"] == 1
    assert prefs["srv-dead"]["vpn_auto_priority"] == 4
    assert prefs["srv-dead"]["vpn_auto_priority_origin"] == "manual"
    assert prefs["srv-next"]["vpn_auto"] == 1
    assert prefs["srv-next"]["vpn_auto_priority"] == 1
    assert prefs["srv-next"]["vpn_auto_priority_origin"] == "auto"


def test_restore_mihomo_selector_state_restores_vpn_auto_then_vpn_global(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_server("srv-1")
    _seed_server("srv-2")
    _seed_global_auto_state("srv-2")

    calls: list[tuple[str, str]] = []

    monkeypatch.setattr(
        "fwrouter_api.services.runtime_adapters.DEFAULT_MIHOMO_ADAPTER",
        SimpleNamespace(
            health=lambda: SimpleNamespace(
                runtime_state="running",
                details={"selectors": {"vpn_auto_now": "srv-2"}},
            ),
            list_servers=lambda: [
                SimpleNamespace(server_id="srv-1"),
                SimpleNamespace(server_id="srv-2"),
            ],
            apply_server_to_selector=lambda selector_name, server_id: (
                calls.append((selector_name, server_id)) or SimpleNamespace(
                    ok=True,
                    active_server_id=server_id,
                    to_dict=lambda: {
                        "ok": True,
                        "selector_name": selector_name,
                        "active_server_id": server_id,
                    },
                )
            ),
        ),
    )

    result = restore_mihomo_selector_state(requested_by="pytest")

    assert result["ok"] is True
    # Runtime already has the exact persisted Auto target; restore verifies it
    # without issuing an unnecessary selector PUT, then restores vpn-global.
    assert calls == [("vpn-global", "vpn-auto")]


def test_core_runtime_restore_fences_and_confirms_actual_auto_target_change(monkeypatch, tmp_path: Path) -> None:
    from fwrouter_api.services import selector as selector_service
    from fwrouter_api.services.vpn_auto_selection_state import read_selection_revision

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_server("srv-1")
    _seed_server("srv-2")
    _seed_global_auto_state("srv-2")
    state = {"target": "srv-1"}
    calls: list[str] = []
    runtime = SimpleNamespace(
        health=lambda: SimpleNamespace(details={"selectors": {
            "vpn_auto_now": state["target"], "vpn_auto_targets": ["srv-1", "srv-2"],
        }}),
        runtime_incarnation=lambda: "runtime-id|started-at-1",
        apply_server_to_selector=lambda _name, target: (
            calls.append(target), state.__setitem__("target", target),
            SimpleNamespace(ok=True, to_dict=lambda: {"ok": True}),
        )[-1],
    )
    monkeypatch.setattr(selector_service, "_active_selector_runtime", lambda: (
        {"adapter_id": "mock", "capabilities": ["health", "apply_selector"]}, runtime,
    ))

    result = selector_service.restore_core_vpn_auto_runtime_target("srv-2")
    with db_session() as connection:
        revision = read_selection_revision(connection)

    assert result["ok"] is True
    assert result["changed"] is True
    assert result["selection_revision"] == 1
    assert calls == ["srv-2"]
    assert state["target"] == "srv-2"
    assert revision == 1


@pytest.mark.parametrize("case", ["missing", "noncallable", "undeclared"])
def test_selector_restore_requires_declared_callable_apply_selector(
    monkeypatch, tmp_path: Path, case: str,
) -> None:
    from fwrouter_api.services import bootstrap, runtime_adapters
    from fwrouter_api.services.vpn_auto_selection_state import read_selection_fence

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_server("srv-1")
    _seed_server("srv-2")
    _seed_global_auto_state("srv-2")
    calls: list[str] = []

    def health():
        calls.append("health")
        return SimpleNamespace(
            runtime_state="running",
            details={"selectors": {"vpn_auto_now": "srv-1", "vpn_auto_targets": ["srv-1", "srv-2"]}},
        )

    def list_servers():
        calls.append("list")
        return [SimpleNamespace(server_id="srv-1"), SimpleNamespace(server_id="srv-2")]

    def apply_selector(_name, _target):
        calls.append("apply")
        pytest.fail("undeclared selector operation was called")

    runtime = SimpleNamespace(health=health, list_servers=list_servers)
    capabilities = {RUNTIME_CAPABILITY_HEALTH, RUNTIME_CAPABILITY_LIST_SERVERS}
    if case == "undeclared":
        runtime.apply_server_to_selector = apply_selector
    else:
        capabilities.add(RUNTIME_CAPABILITY_APPLY_SELECTOR)
        if case == "noncallable":
            runtime.apply_server_to_selector = "not-callable"

    monkeypatch.setattr(bootstrap, "write_technical_log", lambda **kwargs: calls.append("log"))
    monkeypatch.setattr(runtime_adapters, "_RUNTIME_ADAPTER_REGISTRY", [])
    register_runtime_adapter(
        RuntimeAdapterRegistration(
            role=RUNTIME_ROLE_VPN_DATAPLANE,
            adapter_id="synthetic-selector",
            capabilities=frozenset(capabilities),
            priority=100,
            replacement_targets=frozenset({"mihomo"}),
            resolver=lambda: {"lifecycle_mode": "external", "ready": True, "source": {"kind": "test"}},
            operations_factory=lambda _adapter: runtime,
        )
    )
    with db_session() as connection:
        before = read_selection_fence(connection)
    assert before["active_server_id"] == "srv-2"

    startup = bootstrap.recover_startup_mihomo_selector()
    assert startup["runtime_adapter_id"] == "synthetic-selector"
    assert startup["skipped"] is True
    assert startup["restored"] is False
    assert startup["changed"] is False
    if case == "undeclared":
        assert startup["ok"] is True
        assert startup["status"] == "skipped"
        assert startup["skip_reason"] == "vpn_selector_adapter_unavailable"
        assert calls == []
    else:
        assert startup["ok"] is False
        assert startup["skip_reason"] == "vpn_runtime_selector_unsupported"
        assert startup["vpn_auto_restore"] is None
        assert startup["vpn_global_restore"] is None
        assert calls == ["health"]
    with db_session() as connection:
        assert read_selection_fence(connection) == before

    calls.clear()
    result = selector_service.restore_core_vpn_auto_runtime_target("srv-2")
    assert result == {"ok": False, "error_code": "VPN_RUNTIME_SELECTOR_UNSUPPORTED"}
    assert calls == []
    with db_session() as connection:
        assert read_selection_fence(connection) == before


@pytest.mark.parametrize("case", ["missing", "noncallable", "undeclared", "fixed-missing-context"])
def test_startup_selector_restore_requires_callable_inventory(monkeypatch, tmp_path: Path, case: str) -> None:
    from fwrouter_api.services import bootstrap, core_intent, mihomo_runtime, runtime_adapters
    from fwrouter_api.services.vpn_auto_selection_state import read_selection_fence

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_server("srv-1")
    _seed_server("srv-2")
    _seed_global_auto_state("srv-2")
    if case == "fixed-missing-context":
        with db_session() as connection:
            connection.execute("UPDATE routing_global_state SET server_mode = 'fixed' WHERE id = 1")
    monkeypatch.setattr(core_intent, "read_core_runtime_context", lambda: None)
    monkeypatch.setattr(mihomo_runtime, "get_mihomo_runtime_incarnation", lambda **_kwargs: "synthetic-incarnation")

    calls: list[str] = []

    class Runtime:
        def health(self):
            calls.append("health")
            return SimpleNamespace(
                runtime_state="running",
                details={"selectors": {"vpn_auto_now": "srv-1", "vpn_auto_targets": ["srv-1", "srv-2"]}},
            )

        def __getattr__(self, name):
            if name != "list_servers":
                raise AttributeError(name)
            calls.append("inventory-lookup")
            if case == "noncallable":
                return "not-callable"
            if case == "undeclared":
                return self.unexpected_inventory
            raise AttributeError(name)

        def unexpected_inventory(self):
            pytest.fail("startup restore called an undeclared inventory operation")

        def apply_server_to_selector(self, _selector, _target):
            pytest.fail("startup restore tried to mutate an ineligible runtime")

    capabilities = {RUNTIME_CAPABILITY_HEALTH, RUNTIME_CAPABILITY_APPLY_SELECTOR}
    if case != "undeclared":
        capabilities.add(RUNTIME_CAPABILITY_LIST_SERVERS)
    runtime = Runtime()
    monkeypatch.setattr(bootstrap, "write_technical_log", lambda **_kwargs: calls.append("log"))
    monkeypatch.setattr(runtime_adapters, "_RUNTIME_ADAPTER_REGISTRY", [])
    register_runtime_adapter(
        RuntimeAdapterRegistration(
            role=RUNTIME_ROLE_VPN_DATAPLANE,
            adapter_id="synthetic-inventory-restore",
            capabilities=frozenset(capabilities),
            priority=100,
            replacement_targets=frozenset({"mihomo"}),
            resolver=lambda: {"lifecycle_mode": "external", "ready": True, "source": {"kind": "test"}},
            operations_factory=lambda _adapter: runtime,
        )
    )
    with db_session() as connection:
        before = read_selection_fence(connection)
    assert before["active_server_id"] == "srv-2"

    result = bootstrap.recover_startup_mihomo_selector()

    assert result["runtime_adapter_id"] == "synthetic-inventory-restore"
    assert result["restored"] is False and result["changed"] is False
    if case == "undeclared":
        assert result["ok"] is True and result["status"] == "skipped" and result["skipped"] is True
        assert result["skip_reason"] == "vpn_selector_adapter_unavailable"
        assert calls == []
    elif case == "fixed-missing-context":
        assert result["ok"] is False and result["blocked"] is True
        assert result["skip_reason"] == "fixed_runtime_context_unavailable"
        assert result["vpn_global_restore"]["error_code"] == "FIXED_RUNTIME_CONTEXT_UNAVAILABLE"
        assert calls == ["health"]
    else:
        assert result["ok"] is False and result["skipped"] is True
        assert result["skip_reason"] == "vpn_runtime_selector_unsupported"
        assert result["mihomo_runtime_state"] == "running"
        assert result["vpn_auto_restore"] is None and result["vpn_global_restore"] is None
        assert calls == ["health", "inventory-lookup"]
    with db_session() as connection:
        assert read_selection_fence(connection) == before


def test_core_auto_restore_keeps_exact_runtime_alias_without_inventory(monkeypatch, tmp_path: Path) -> None:
    from fwrouter_api.services import mihomo_config_paths
    from fwrouter_api.services.vpn_auto_selection_state import read_selection_fence

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    server_id, alias = "sub:selector-fixture", "Runtime profile [synthetic]"
    _seed_server(server_id, server_name="Display name", raw_json={"_fwrouter_runtime_name": alias})
    _seed_global_auto_state(server_id)
    monkeypatch.setattr(mihomo_config_paths, "_resolved_base_config_path", lambda: str(tmp_path / "absent-mihomo.yaml"))

    calls: list[str] = []

    class Runtime:
        def health(self):
            calls.append("health")
            return SimpleNamespace(details={"selectors": {"vpn_auto_now": alias, "vpn_auto_targets": [alias, "REJECT"]}})

        def runtime_incarnation(self):
            calls.append("incarnation")
            return "synthetic-incarnation"

        @property
        def list_servers(self):
            pytest.fail("readback of the already selected alias does not require the leaf inventory")

        def apply_server_to_selector(self, _selector, _target):
            pytest.fail("readback of the already selected alias must not issue a PUT")

    runtime = Runtime()
    monkeypatch.setattr(selector_service, "_active_selector_runtime", lambda: (
        {"adapter_id": "synthetic-alias-restore", "capabilities": [RUNTIME_CAPABILITY_HEALTH, RUNTIME_CAPABILITY_APPLY_SELECTOR]},
        runtime,
    ))
    with db_session() as connection:
        before = read_selection_fence(connection)
    assert before["active_server_id"] == server_id

    result = selector_service.restore_core_vpn_auto_runtime_target(server_id)

    assert result == {"ok": True, "changed": False, "server_id": server_id, "runtime_target": alias}
    assert calls == ["health", "incarnation"]
    with db_session() as connection:
        assert read_selection_fence(connection) == before


def test_restore_mihomo_selector_state_uses_fixed_server_without_vpn_auto_restore(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_server(
        "srv-fixed",
        server_name="Fixed Runtime",
        raw_json={
            "name": "Fixed Runtime",
            "type": "socks5",
            "server": "198.18.0.10",
            "port": 12345,
            "_fwrouter_runtime_name": "Fixed Runtime",
        },
    )
    _seed_server("srv-auto")
    ensure_routing_global_state()
    with db_session() as connection:
        connection.execute(
            """
            UPDATE routing_global_state
            SET
                desired_mode = 'vpn',
                applied_mode = 'vpn',
                server_mode = 'fixed',
                desired_fixed_server_id = 'srv-fixed',
                applied_fixed_server_id = 'srv-fixed',
                active_auto_server_id = 'srv-auto',
                fixed_server_until = datetime('now', '+1 day'),
                apply_state = 'clean',
                error_code = NULL,
                error_message = NULL,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = 1
            """
        )

    _check_fixed_restart(monkeypatch, tmp_path, "Fixed Runtime")


def _check_fixed_restart(monkeypatch, tmp_path, target, *, startup=False):
    from fwrouter_api.services.bootstrap import recover_startup_mihomo_selector

    calls: list[tuple[str, str]] = []
    state = {"vpn-global": "REJECT"}
    import yaml
    from fwrouter_api.services import core_intent, mihomo_config_paths, mihomo_config_status, mihomo_runtime
    from fwrouter_api.services.server_state import get_routing_global_state

    routing = get_routing_global_state(expire_ttl=False)
    config = __import__("fwrouter_api.services.mihomo_config", fromlist=["build_mihomo_config"]).build_mihomo_config(
        routing, xray_handoff_assignments=[],
    )
    if startup:
        groups = {group["name"]: group["proxies"] for group in config["proxy-groups"]}
        assert groups["vpn-auto"] == ["REJECT"]
        assert groups["vpn-global"] == ["REJECT", target]
    config_path = tmp_path / "mihomo-fixed.yaml"
    config_path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    monkeypatch.setattr(mihomo_config_paths, "_resolved_base_config_path", lambda: str(config_path))
    monkeypatch.setattr(mihomo_config_status, "_resolved_base_config_path", lambda: str(config_path))
    monkeypatch.setattr(core_intent, "read_core_runtime_context", lambda: {
        "boot_id": "00000000-0000-0000-0000-000000000001",
        "network_namespace_inode": "1",
    })
    monkeypatch.setattr(mihomo_runtime, "get_mihomo_runtime_incarnation", lambda **_kwargs: "fixed-restore-runtime")

    def health():
        groups = {
            str(group.get("name")): list(group.get("proxies") or [])
            for group in config.get("proxy-groups", [])
            if isinstance(group, dict)
        }
        return SimpleNamespace(
            runtime_state="running",
            active_server_id=state["vpn-global"],
            details={"selectors": {
                "vpn_global_exists": True,
                "vpn_global_has_vpn_auto": "vpn-auto" in groups.get("vpn-global", []),
                "vpn_global_targets": groups.get("vpn-global", []),
                "vpn_auto_targets": groups.get("vpn-auto", []),
                "vpn_global_now": state["vpn-global"],
                "vpn_global_selected_target": state["vpn-global"],
            }},
        )

    monkeypatch.setattr(
        "fwrouter_api.services.runtime_adapters.DEFAULT_MIHOMO_ADAPTER",
        SimpleNamespace(
            health=health,
            list_servers=lambda: pytest.fail("Fixed recovery must not depend on Auto inventory"),
            apply_server_to_selector=lambda selector_name, server_id: (
                    calls.append((selector_name, server_id))
                    or state.update({selector_name: server_id})
                    or SimpleNamespace(
                    ok=True,
                    active_server_id=server_id,
                    to_dict=lambda: {
                        "ok": True,
                        "selector_name": selector_name,
                        "active_server_id": server_id,
                    },
                )
            ),
        ),
    )
    monkeypatch.setattr(mihomo_config_status.DEFAULT_MIHOMO_ADAPTER, "health", health)

    if startup:
        result = recover_startup_mihomo_selector()
        assert result["changed"] is True, result
        assert state["vpn-global"] == target
        repeated = recover_startup_mihomo_selector()
        assert repeated["restored"] is True and repeated["changed"] is False
        assert get_routing_global_state(expire_ttl=False) == routing
    else:
        result = restore_mihomo_selector_state(requested_by="pytest-fixed")

    assert result["ok"] is True
    assert calls == [("vpn-global", target)]
    assert result["vpn_auto_restore"]["skipped"] is True


@pytest.mark.parametrize("stale_mode", [None, "selective", "vpn"])
def test_restore_fixed_direct_without_target_restores_auto_selector(monkeypatch, tmp_path: Path, stale_mode) -> None:
    from fwrouter_api.services import core_intent, mihomo_runtime

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    ensure_routing_global_state()
    with db_session() as connection:
        connection.execute(
            """
            UPDATE routing_global_state
            SET desired_mode='direct', applied_mode='direct', server_mode='fixed',
                desired_fixed_server_id=NULL, applied_fixed_server_id=NULL,
                fixed_server_until=NULL, apply_state='clean',
                error_code=NULL, error_message=NULL
            WHERE id=1
            """
        )

    monkeypatch.setattr(core_intent, "read_core_runtime_context", lambda: {
        "boot_id": "00000000-0000-0000-0000-000000000001",
        "network_namespace_inode": "1",
    })
    monkeypatch.setattr(mihomo_runtime, "get_mihomo_runtime_incarnation", lambda **_kwargs: "fixed-direct-runtime")

    calls: list[tuple[str, str]] = []
    live = {"vpn-global": "REJECT"}

    class Operations:
        def health(self):
            return SimpleNamespace(
                runtime_state="running",
                details={"selectors": {
                    "vpn_global_exists": True,
                    "vpn_global_targets": ["vpn-auto", "REJECT"],
                    "vpn_global_now": live["vpn-global"],
                }},
            )

        def list_servers(self):
            return []

        def apply_server_to_selector(self, selector_name: str, server_id: str):
            calls.append((selector_name, server_id))
            live[selector_name] = server_id
            return SimpleNamespace(ok=True, to_dict=lambda: {"ok": True, "active_server_id": server_id})

    operations = Operations()
    monkeypatch.setattr(selector_service, "_active_selector_runtime", lambda: (
        {"adapter_id": "mihomo", "capabilities": ["health", "list_servers", "apply_selector"]},
        operations,
    ))

    supplied = get_routing_global_state(expire_ttl=False)
    if stale_mode:
        with db_session() as connection:
            connection.execute("UPDATE routing_global_state SET desired_mode=?, applied_mode=? WHERE id=1", (stale_mode, stale_mode))
    result = selector_service.restore_mihomo_selector_state(routing=supplied, requested_by="pytest-fixed-direct")

    if stale_mode:
        assert result["ok"] is False
        assert calls == []
        return
    assert result["ok"] is True, result
    assert result["fixed_direct_mode"] is True
    assert result["vpn_global_restore"]["compatibility_mode"] == "fixed_direct"
    assert result["vpn_global_restore"]["selected_fixed_target"] is False
    assert calls == [("vpn-global", "vpn-auto")]
    assert live["vpn-global"] == "vpn-auto"


def test_candidate_priority_defaults_clamps_and_preserves_conversion_errors() -> None:
    assert selector_service._candidate_priority({}) == 0
    for value, expected in ((None, 0), ("", 0), (-2, -1), ("6", 5), ("3", 3)):
        assert selector_service._candidate_priority({"vpn_auto_priority": value}) == expected

    with pytest.raises(ValueError):
        selector_service._candidate_priority({"vpn_auto_priority": "bad"})
    with pytest.raises(TypeError):
        selector_service._candidate_priority({"vpn_auto_priority": [1]})


def test_select_vpn_auto_server_prefers_priority_when_ping_within_ratio(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_server("srv-best", vpn_auto_priority=0)
    _seed_server("srv-priority", vpn_auto_priority=3)
    _seed_global_auto_state("srv-best")

    monkeypatch.setattr(
        "fwrouter_api.services.runtime_adapters.DEFAULT_MIHOMO_ADAPTER",
        SimpleNamespace(
            health=lambda: SimpleNamespace(active_server_id="srv-best"),
            list_servers=lambda: [
                SimpleNamespace(server_id="srv-best"),
                SimpleNamespace(server_id="srv-priority"),
            ],
            apply_server=lambda server_id: SimpleNamespace(
                ok=True,
                active_server_id=server_id,
                to_dict=lambda: {
                    "ok": True,
                    "active_server_id": server_id,
                },
            ),
        ),
    )

    def _fake_check_server_delay(server_id: str, **kwargs):
        return {
            "ok": True,
            "server_id": server_id,
            "status": "success",
            "last_ping_ms": 30 if server_id == "srv-best" else 80,
            "latency_label": "ok",
            "checked_by": kwargs.get("checked_by"),
            "test_url": "https://example.test/generate_204",
            "timeout_ms": kwargs.get("timeout_ms"),
            "error_code": None,
            "error_message": None,
            "updated_state": kwargs.get("update_state", False),
        }

    monkeypatch.setattr(
        "fwrouter_api.services.selector.check_server_delay",
        _fake_check_server_delay,
    )

    result = select_vpn_auto_server(
        apply=False,
        reason="pytest-priority",
        check_on_demand=True,
    )

    assert result["ok"] is True
    assert result["selected_server_id"] == "srv-priority"
    assert result["selected_vpn_auto_priority"] == 3
    assert result["priority_override"] is not None
    assert result["priority_override"]["best_latency_server_id"] == "srv-best"


def test_select_vpn_auto_server_priority_one_uses_one_x_weight(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_server("srv-best", vpn_auto_priority=0)
    _seed_server("srv-priority-1", vpn_auto_priority=1)
    _seed_global_auto_state("srv-best")

    monkeypatch.setattr(
        "fwrouter_api.services.runtime_adapters.DEFAULT_MIHOMO_ADAPTER",
        SimpleNamespace(
            health=lambda: SimpleNamespace(active_server_id="srv-best"),
            list_servers=lambda: [
                SimpleNamespace(server_id="srv-best"),
                SimpleNamespace(server_id="srv-priority-1"),
            ],
            apply_server=lambda server_id: SimpleNamespace(
                ok=True,
                active_server_id=server_id,
                to_dict=lambda: {
                    "ok": True,
                    "active_server_id": server_id,
                },
            ),
        ),
    )

    def _fake_check_server_delay(server_id: str, **kwargs):
        return {
            "ok": True,
            "server_id": server_id,
            "status": "success",
            "last_ping_ms": 100 if server_id == "srv-best" else 199,
            "latency_label": "ok",
            "checked_by": kwargs.get("checked_by"),
            "test_url": "https://example.test/generate_204",
            "timeout_ms": kwargs.get("timeout_ms"),
            "error_code": None,
            "error_message": None,
            "updated_state": kwargs.get("update_state", False),
        }

    monkeypatch.setattr(
        "fwrouter_api.services.selector.check_server_delay",
        _fake_check_server_delay,
    )

    result = select_vpn_auto_server(
        apply=False,
        reason="pytest-priority-one",
        check_on_demand=True,
    )

    assert result["ok"] is True
    assert result["selected_server_id"] == "srv-best"
    assert result["selected_vpn_auto_priority"] == 0
    assert result["priority_override"] is None


def test_select_vpn_auto_server_priority_one_loses_when_effective_ping_is_higher(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_server("srv-best", vpn_auto_priority=0)
    _seed_server("srv-priority-1", vpn_auto_priority=1)
    _seed_global_auto_state("srv-best")

    monkeypatch.setattr(
        "fwrouter_api.services.runtime_adapters.DEFAULT_MIHOMO_ADAPTER",
        SimpleNamespace(
            health=lambda: SimpleNamespace(active_server_id="srv-best"),
            list_servers=lambda: [
                SimpleNamespace(server_id="srv-best"),
                SimpleNamespace(server_id="srv-priority-1"),
            ],
            apply_server=lambda server_id: SimpleNamespace(
                ok=True,
                active_server_id=server_id,
                to_dict=lambda: {
                    "ok": True,
                    "active_server_id": server_id,
                },
            ),
        ),
    )

    def _fake_check_server_delay(server_id: str, **kwargs):
        return {
            "ok": True,
            "server_id": server_id,
            "status": "success",
            "last_ping_ms": 100 if server_id == "srv-best" else 210,
            "latency_label": "ok",
            "checked_by": kwargs.get("checked_by"),
            "test_url": "https://example.test/generate_204",
            "timeout_ms": kwargs.get("timeout_ms"),
            "error_code": None,
            "error_message": None,
            "updated_state": kwargs.get("update_state", False),
        }

    monkeypatch.setattr(
        "fwrouter_api.services.selector.check_server_delay",
        _fake_check_server_delay,
    )

    result = select_vpn_auto_server(
        apply=False,
        reason="pytest-priority-one-loses",
        check_on_demand=True,
    )

    assert result["ok"] is True
    assert result["selected_server_id"] == "srv-best"
    assert result["selected_vpn_auto_priority"] == 0
    assert result["priority_override"] is None


def test_select_vpn_auto_server_priority_two_to_five_use_direct_weight(
    monkeypatch,
    tmp_path: Path,
) -> None:
    for priority in range(2, 6):
        _configure_env(monkeypatch, tmp_path / f"p{priority}")
        initialize_database()
        _seed_server("srv-best", vpn_auto_priority=0)
        _seed_server("srv-priority", vpn_auto_priority=priority)
        _seed_global_auto_state("srv-best")

        monkeypatch.setattr(
            "fwrouter_api.services.runtime_adapters.DEFAULT_MIHOMO_ADAPTER",
            SimpleNamespace(
                health=lambda: SimpleNamespace(active_server_id="srv-best"),
                list_servers=lambda: [
                    SimpleNamespace(server_id="srv-best"),
                    SimpleNamespace(server_id="srv-priority"),
                ],
                apply_server=lambda server_id: SimpleNamespace(
                    ok=True,
                    active_server_id=server_id,
                    to_dict=lambda: {
                        "ok": True,
                        "active_server_id": server_id,
                    },
                ),
            ),
        )

        def _fake_check_server_delay(server_id: str, **kwargs):
            return {
                "ok": True,
                "server_id": server_id,
                "status": "success",
                "last_ping_ms": 100 if server_id == "srv-best" else (100 * priority - 1),
                "latency_label": "ok",
                "checked_by": kwargs.get("checked_by"),
                "test_url": "https://example.test/generate_204",
                "timeout_ms": kwargs.get("timeout_ms"),
                "error_code": None,
                "error_message": None,
                "updated_state": kwargs.get("update_state", False),
            }

        monkeypatch.setattr(
            "fwrouter_api.services.selector.check_server_delay",
            _fake_check_server_delay,
        )

        result = select_vpn_auto_server(
            apply=False,
            reason=f"pytest-priority-{priority}",
            check_on_demand=True,
        )

        assert result["ok"] is True
        assert result["selected_server_id"] == "srv-priority"
        assert result["selected_vpn_auto_priority"] == priority


def test_select_vpn_auto_server_skips_negative_priority_candidates(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_server("srv-manual-only", vpn_auto_priority=-1)
    _seed_server("srv-auto", vpn_auto_priority=0)
    _seed_global_auto_state("srv-auto")

    monkeypatch.setattr(
        "fwrouter_api.services.runtime_adapters.DEFAULT_MIHOMO_ADAPTER",
        SimpleNamespace(
            health=lambda: SimpleNamespace(active_server_id="srv-auto"),
            list_servers=lambda: [
                SimpleNamespace(server_id="srv-manual-only"),
                SimpleNamespace(server_id="srv-auto"),
            ],
            apply_server=lambda server_id: SimpleNamespace(
                ok=True,
                active_server_id=server_id,
                to_dict=lambda: {
                    "ok": True,
                    "active_server_id": server_id,
                },
            ),
        ),
    )

    def _fake_check_server_delay(server_id: str, **kwargs):
        return {
            "ok": True,
            "server_id": server_id,
            "status": "success",
            "last_ping_ms": 20 if server_id == "srv-manual-only" else 40,
            "latency_label": "ok",
            "checked_by": kwargs.get("checked_by"),
            "test_url": "https://example.test/generate_204",
            "timeout_ms": kwargs.get("timeout_ms"),
            "error_code": None,
            "error_message": None,
            "updated_state": kwargs.get("update_state", False),
        }

    monkeypatch.setattr(
        "fwrouter_api.services.selector.check_server_delay",
        _fake_check_server_delay,
    )

    result = select_vpn_auto_server(
        apply=False,
        reason="pytest-negative-priority",
        check_on_demand=True,
    )

    assert result["ok"] is True
    assert result["selected_server_id"] == "srv-auto"
    assert result["selected_vpn_auto_priority"] == 0
    assert result["auto_selectable_candidates_count"] == 1
    assert all(
        item["server_id"] != "srv-manual-only"
        for item in result["on_demand"]["results"]
    )


def test_negative_priority_server_remains_manually_selectable(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_server("srv-manual-only", vpn_auto_priority=-1)

    result = set_global_fixed_server("srv-manual-only", requested_by="pytest")

    assert result["ok"] is True
    assert result["routing"]["desired_fixed_server_id"] == "srv-manual-only"


def test_select_vpn_auto_server_equal_effective_score_is_deterministic(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    # The higher-priority candidate is listed first and has the earlier name.
    _seed_server("srv-a", server_name="B", vpn_auto_priority=1)
    _seed_server("srv-b", server_name="A", vpn_auto_priority=2)
    _seed_global_auto_state("srv-b")

    monkeypatch.setattr(
        "fwrouter_api.services.runtime_adapters.DEFAULT_MIHOMO_ADAPTER",
        SimpleNamespace(
            health=lambda: SimpleNamespace(active_server_id="A"),
            list_servers=lambda: [SimpleNamespace(server_id="A"), SimpleNamespace(server_id="B")],
            apply_server=lambda server_id: SimpleNamespace(ok=True, active_server_id=server_id, to_dict=lambda: {"ok": True}),
        ),
    )
    latencies = {"srv-a": 100, "srv-b": 200}
    probe_batches = []

    def probe_shortlist(server_ids, **kwargs):
        probe_batches.append(tuple(server_ids))
        return [
            {
                "ok": True,
                "server_id": server_id,
                "status": "success",
                "last_ping_ms": latencies[server_id],
                "latency_label": "ok",
                "checked_by": kwargs["checked_by"],
                "updated_state": False,
            }
            for server_id in server_ids
        ]

    on_demand_scores = []

    def capture_ranking(candidates):
        assert all(candidate["on_demand_ping"]["status"] == "success" for candidate in candidates)
        on_demand_scores.append({
            candidate["server_id"]: selector_service._candidate_effective_ping(candidate)
            for candidate in candidates
        })
        return _select_candidate_with_priority(candidates)

    monkeypatch.setattr(selector_service, "check_server_delays", probe_shortlist)
    monkeypatch.setattr(selector_service, "_select_candidate_with_priority", capture_ranking)

    first = select_vpn_auto_server(apply=False, reason="pytest-tie", check_on_demand=True)
    second = select_vpn_auto_server(apply=False, reason="pytest-tie", check_on_demand=True)

    assert probe_batches == [("srv-b", "srv-a"), ("srv-b", "srv-a")]
    for result in (first, second):
        assert result["on_demand"]["success_count"] == 2
        assert {probe["server_id"]: probe["last_ping_ms"] for probe in result["on_demand"]["results"]} == latencies
        assert result["selected_server_id"] == "srv-a"
    assert on_demand_scores == [{"srv-a": 100.0, "srv-b": 100.0}] * 2


def test_select_vpn_auto_server_missing_ping_does_not_win_by_priority(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_server("srv-success", vpn_auto_priority=0)
    _seed_server("srv-unknown", vpn_auto_priority=5)
    _seed_global_auto_state("srv-success")
    with db_session() as connection:
        connection.execute(
            """
            INSERT INTO server_ping_state (server_id, status, last_ping_ms)
            VALUES ('srv-success', 'success', 120), ('srv-unknown', 'unknown', NULL)
            """
        )

    monkeypatch.setattr(
        "fwrouter_api.services.runtime_adapters.DEFAULT_MIHOMO_ADAPTER",
        SimpleNamespace(
            health=lambda: SimpleNamespace(active_server_id="srv-success"),
            list_servers=lambda: [
                SimpleNamespace(server_id="srv-success"),
                SimpleNamespace(server_id="srv-unknown"),
            ],
            apply_server=lambda server_id: SimpleNamespace(ok=True, active_server_id=server_id, to_dict=lambda: {"ok": True}),
        ),
    )

    result = select_vpn_auto_server(apply=False, reason="pytest-missing-ping")

    assert result["ok"] is True
    assert result["selected_server_id"] == "srv-success"
    assert any(
        score["server_id"] == "srv-unknown" and score["effective_ping"] is None
        for score in result["candidate_scores"]
    )


def test_select_vpn_auto_server_on_demand_shortlist_includes_high_priority_candidate_beyond_latency_slice(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    for index in range(12):
        priority = 5 if index == 11 else 0
        _seed_server(f"srv-{index:02d}", vpn_auto_priority=priority)

    _seed_global_auto_state("srv-00")

    monkeypatch.setattr(
        "fwrouter_api.services.runtime_adapters.DEFAULT_MIHOMO_ADAPTER",
        SimpleNamespace(
            health=lambda: SimpleNamespace(active_server_id="srv-00"),
            list_servers=lambda: [
                SimpleNamespace(server_id=f"srv-{index:02d}")
                for index in range(12)
            ],
            apply_server=lambda server_id: SimpleNamespace(
                ok=True,
                active_server_id=server_id,
                to_dict=lambda: {
                    "ok": True,
                    "active_server_id": server_id,
                },
            ),
        ),
    )

    def _fake_check_server_delay(server_id: str, **kwargs):
        return {
            "ok": True,
            "server_id": server_id,
            "status": "success",
            "last_ping_ms": 35 if server_id == "srv-11" else 60,
            "latency_label": "ok",
            "checked_by": kwargs.get("checked_by"),
            "test_url": "https://example.test/generate_204",
            "timeout_ms": kwargs.get("timeout_ms"),
            "error_code": None,
            "error_message": None,
            "updated_state": kwargs.get("update_state", False),
        }

    monkeypatch.setattr(
        "fwrouter_api.services.selector.check_server_delay",
        _fake_check_server_delay,
    )

    result = select_vpn_auto_server(
        apply=False,
        reason="pytest-shortlist",
        check_on_demand=True,
        on_demand_limit=10,
    )

    assert result["ok"] is True
    assert result["selected_server_id"] == "srv-11"
    assert "srv-11" in result["on_demand"]["candidate_shortlist"]


def test_apply_global_auto_server_persists_active_auto_server_id(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _install_synthetic_generation_owner(monkeypatch, tmp_path)
    _seed_server("srv-auto")
    _seed_server("srv-fixed")
    _seed_global_auto_state("srv-auto")

    with db_session() as connection:
        connection.execute(
            """
            UPDATE routing_global_state
            SET
                server_mode = 'fixed',
                desired_fixed_server_id = 'srv-fixed',
                applied_fixed_server_id = 'srv-fixed',
                active_auto_server_id = 'srv-auto',
                updated_at = CURRENT_TIMESTAMP
            WHERE id = 1
            """
        )

    monkeypatch.setattr(
        "fwrouter_api.adapters.mihomo.DEFAULT_MIHOMO_ADAPTER",
        SimpleNamespace(
            get_active_server_id=lambda: "srv-auto",
            apply_server_to_selector=lambda selector_name, server_id: SimpleNamespace(
                ok=True,
                active_server_id="srv-auto",
                to_dict=lambda: {
                    "ok": True,
                    "selector_name": selector_name,
                    "requested_server_id": server_id,
                    "active_server_id": "srv-auto",
                },
            ),
        ),
    )

    result = apply_global_auto_server(requested_by="pytest")
    routing = get_routing_global_state()

    assert result["ok"] is True, result
    assert routing is not None
    assert routing["server_mode"] == "auto"
    assert routing["active_auto_server_id"] == "srv-auto"


def test_apply_global_auto_server_failure_keeps_new_auto_intent_unverified(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _install_synthetic_generation_owner(monkeypatch, tmp_path)
    _seed_server("srv-auto")
    _seed_server("srv-fixed")
    _seed_global_auto_state("srv-auto")
    with db_session() as connection:
        connection.execute(
            """UPDATE routing_global_state SET server_mode='fixed', desired_fixed_server_id='srv-fixed',
               applied_fixed_server_id='srv-fixed', fixed_server_until=datetime('now', '+1 day') WHERE id=1"""
        )
    attempts: list[tuple[str, str]] = []
    monkeypatch.setattr(
        "fwrouter_api.adapters.mihomo.DEFAULT_MIHOMO_ADAPTER",
        SimpleNamespace(
            get_active_server_id=lambda: "srv-fixed",
            apply_server_to_selector=lambda selector, target: (
                attempts.append((selector, target))
                or SimpleNamespace(
                    ok=False, error_code="MOCK_APPLY_FAILED", error_message="mock failure", message="failed",
                    to_dict=lambda: {"ok": False, "error_code": "MOCK_APPLY_FAILED"},
                )
            ),
        ),
    )

    result = apply_global_auto_server(requested_by="pytest")
    routing = get_routing_global_state()

    assert result["ok"] is False
    assert result["rolled_back"] is False, result
    assert attempts == [("vpn-global", "vpn-auto")]
    assert routing["server_mode"] == "auto"
    assert routing["desired_fixed_server_id"] is None
    assert routing["applied_fixed_server_id"] is None
    assert routing["apply_state"] == "failed"


def test_apply_global_auto_server_keeps_canonical_auto_server_id_when_runtime_name_differs(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _install_synthetic_generation_owner(monkeypatch, tmp_path)
    _seed_server("srv-auto")
    _seed_server("srv-fixed")
    _seed_global_auto_state("srv-auto")

    with db_session() as connection:
        connection.execute(
            """
            UPDATE routing_global_state
            SET
                server_mode = 'fixed',
                desired_fixed_server_id = 'srv-fixed',
                applied_fixed_server_id = 'srv-fixed',
                active_auto_server_id = 'srv-auto',
                updated_at = CURRENT_TIMESTAMP
            WHERE id = 1
            """
        )

    monkeypatch.setattr(
        "fwrouter_api.adapters.mihomo.DEFAULT_MIHOMO_ADAPTER",
        SimpleNamespace(
            get_active_server_id=lambda: "Runtime Auto [abcd1234]",
            apply_server_to_selector=lambda selector_name, server_id: SimpleNamespace(
                ok=True,
                active_server_id="Runtime Auto [abcd1234]",
                to_dict=lambda: {
                    "ok": True,
                    "selector_name": selector_name,
                    "requested_server_id": server_id,
                    "active_server_id": "Runtime Auto [abcd1234]",
                },
            ),
        ),
    )

    result = apply_global_auto_server(requested_by="pytest")
    routing = get_routing_global_state()

    assert result["ok"] is True, result
    assert routing is not None
    assert routing["active_auto_server_id"] == "srv-auto"


def test_global_fixed_server_expires_after_backend_ttl(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_server("srv-fixed")

    selected = set_global_fixed_server("srv-fixed", requested_by="pytest")
    assert selected["ok"] is True
    assert selected["routing"]["server_mode"] == "fixed"
    assert selected["routing"]["desired_fixed_server_id"] == "srv-fixed"
    assert selected["routing"]["fixed_server_until"] is not None

    with db_session() as connection:
        connection.execute(
            """
            UPDATE routing_global_state
            SET
                applied_fixed_server_id = desired_fixed_server_id,
                apply_state = 'clean',
                fixed_server_until = datetime('now', '-1 minute')
            WHERE id = 1
            """
        )

    expired = expire_global_fixed_server(dry_run=False)
    routing = get_routing_global_state()

    assert expired["expired_global_fixed_server_count"] == 1
    assert routing is not None
    assert routing["server_mode"] == "auto"
    assert routing["desired_fixed_server_id"] is None
    assert routing["applied_fixed_server_id"] is None
    assert routing["fixed_server_until"] is None
    assert routing["apply_state"] == "pending"


def _prepare_fixed_completion(monkeypatch, tmp_path: Path, *, after_removal=False):
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    with db_session() as connection:
        connection.execute(
            "UPDATE modules SET desired_state='disabled', lifecycle_mode='none' WHERE module_name='xray'",
        )
    monkeypatch.setattr(
        "fwrouter_api.services.server_global_selection._fixed_core_readback",
        lambda: {
            "ok": True,
            "apply_id": "synthetic-core-apply",
            "manifest_hash": "a" * 64,
            "enforcement_level": "policy_enforced",
            "live_global_mode": "vpn" if after_removal else "direct",
        },
    )
    monkeypatch.setattr(
        "fwrouter_api.services.server_global_selection._fixed_xray_readback",
        lambda: {"state": "not_applicable", "ok": True},
    )
    _install_synthetic_generation_owner(monkeypatch, tmp_path)
    _seed_server(
        "sub:fixed",
        server_name="Fixed Display",
        vpn_auto=not after_removal, global_list=not after_removal,
        raw_json={
            "name": "Fixed Display [ab12cd34]",
            "_fwrouter_runtime_name": "Fixed Display [ab12cd34]",
            "type": "socks5", "server": "192.0.2.52", "port": 12345,
        },
    )
    client = _client()
    applied_targets: list[tuple[str, str]] = []
    active_server = {"id": "srv-old"}

    def apply_selector(selector_name: str, server_id: str):
        applied_targets.append((selector_name, server_id))
        active_server["id"] = server_id
        return SimpleNamespace(
            ok=True,
            error_code=None,
            error_message=None,
            message="applied",
            active_server_id=server_id,
            to_dict=lambda: {
                "ok": True,
                "selector_name": selector_name,
                "requested_server_id": server_id,
                "active_server_id": server_id,
            },
        )

    monkeypatch.setattr(
        "fwrouter_api.adapters.mihomo.DEFAULT_MIHOMO_ADAPTER",
        SimpleNamespace(
            get_active_server_id=lambda: active_server["id"],
            apply_server_to_selector=apply_selector,
        ),
    )
    monkeypatch.setattr(
        "fwrouter_api.services.server_ping.check_server_delay",
        lambda server_id, **kwargs: {
            "ok": True,
            "server_id": server_id,
            "status": "success",
            "last_ping_ms": 15,
            "latency_label": "15 ms",
            "checked_by": kwargs.get("checked_by"),
            "error_code": None,
            "error_message": None,
            "updated_state": kwargs.get("update_state", False),
        },
    )

    return client, applied_targets


@pytest.mark.parametrize("drift", ["receipt", "operation", "core_mode", "typed_revision", "checkpoint"])
def test_fixed_completion_retains_pending_on_same_revision_drift(monkeypatch, tmp_path, drift):
    from fwrouter_api.services import mihomo_reconcile, server_global_selection as selection
    from fwrouter_api.services.xray_vpn_auto_pending import _load_row, _save

    _, applied_targets = _prepare_fixed_completion(monkeypatch, tmp_path)
    original_readback = selection._fixed_xray_readback
    snapshots = []

    def final_readback():
        proof = original_readback()
        with db_session() as connection:
            marker = _load_row(connection)
            workflow = marker["workflow"]
            if workflow["phase"] != "xray_verified":
                return proof
            if drift == "receipt":
                workflow["mihomo_generation_receipt"]["job_id"] = "other-producer"
            elif drift == "operation":
                workflow["xray_generation_operation_id"] = "foreign-operation"
            elif drift == "core_mode":
                workflow["core_live_mode"] = "vpn"
            elif drift == "typed_revision":
                workflow["selection_revision"] = float(workflow["selection_revision"])
            else:
                monkeypatch.setattr(mihomo_reconcile, "_fixed_generation_checkpoint_matches", lambda *_: False)
            if drift != "checkpoint":
                _save(connection, marker)
            snapshots.append(marker)
        return proof

    monkeypatch.setattr(selection, "_fixed_xray_readback", final_readback)
    monkeypatch.setattr(mihomo_reconcile, "_cleanup_fixed_generation_checkpoint",
                        lambda *_: pytest.fail("unsettled checkpoint must be retained"))
    result = selection.apply_global_fixed_server("sub:fixed", requested_by="pytest", job_id="fixed-test")
    assert len(snapshots) == 1, result
    assert applied_targets == [("vpn-global", "Fixed Display [ab12cd34]")]
    assert result["ok"] is False
    assert result["error_code"] == (
        "GLOBAL_FIXED_SERVER_FINAL_PROOF_FAILED" if drift == "checkpoint" else "GLOBAL_FIXED_SERVER_STALE"
    )
    with db_session() as connection:
        assert _load_row(connection) == snapshots[0]
    assert snapshots[0]["pending"] is True


def test_admin_fixed_server_apply_returns_job_and_success(monkeypatch, tmp_path: Path) -> None:
    client, applied_targets = _prepare_fixed_completion(monkeypatch, tmp_path)
    response = client.post(
        "/api/v2/routing/global/fixed-server",
        json={"server_id": "sub:fixed", "requested_by": "ui", "confirm_switch": True},
    )
    data = response.json()["data"]
    job_id = data["job"]["job_id"]
    get_default_job_manager().wait_for_idle(timeout_seconds=2.0)
    job = get_job(job_id)
    routing = get_routing_global_state()

    assert response.status_code == 200
    assert data["job"]["job_type"] == "global_fixed_server_apply"
    assert job is not None
    assert job["status"] == "success", job
    assert job["result"]["global_fixed_server"]["stage"] == "verified"
    assert routing is not None
    assert routing["server_mode"] == "fixed"
    assert routing["applied_fixed_server_id"] == "sub:fixed"
    assert applied_targets == [("vpn-global", "Fixed Display [ab12cd34]")]


def test_protected_preferences_reject_coercion_and_incomplete_groups(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_server("strict", vpn_auto=False)
    client = _client()
    auto = {"vpn_auto": False, "vpn_auto_priority": 0, "vpn_auto_priority_origin": "legacy"}
    for change, expected in [
        ({"global_list": False}, value)
        for value in (None, {}, {"global_list": 1}, {"global_list": None},
                      {"global_list": "true"}, {"global_list": True, "extra": False}, auto)
    ] + [
        ({"vpn_auto": True}, {"vpn_auto": False}),
        ({"vpn_auto": True}, {**auto, "vpn_auto_priority": False}),
        ({"vpn_auto": True}, {**auto, "vpn_auto_priority": "0"}),
        ({"vpn_auto": True}, {**auto, "vpn_auto_priority_origin": "unknown"}),
        ({"vpn_auto": True, "global_list": False}, auto),
        ({"vpn_auto": "true"}, auto),
        ({"vpn_auto": None}, auto),
        ({"global_list": 0}, {"global_list": True}),
        ({"vpn_auto_priority": True}, auto),
        ({"vpn_auto_priority": 1.0}, auto),
    ]:
        response = client.patch("/api/v2/servers/strict/preferences", json={
            **change, "expected_preferences": expected, "reconcile_mihomo": False,
        })
        assert response.status_code == 422, (change, expected, response.text)
    with db_session() as connection:
        row = connection.execute("SELECT vpn_auto, global_list FROM server_preferences WHERE server_id='strict'").fetchone()
        assert tuple(row) == (0, 1)


def test_exact_server_lookup_precedes_limit_and_preserves_override_errors(monkeypatch, tmp_path: Path) -> None:
    from fwrouter_api.services import server_inventory
    from fwrouter_api.services.server_subject_overrides import set_subject_server_override
    from fwrouter_api.services.apply_orchestrator_commits import _validate_subject_server_override_request

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_server("zzz", vpn_auto=False, global_list=True)
    subject_id = "lan:inventory"
    with db_session() as connection:
        connection.executemany(
            "INSERT INTO servers (server_id, server_name, inventory_state) VALUES (?, ?, 'active')",
            [(f"early-{n}", f"early-{n}") for n in range(1000)],
        )
        connection.execute(
            "INSERT INTO servers (server_id, server_name, inventory_state) VALUES ('inactive', 'A', 'missing')"
        )
        connection.execute(
            "INSERT INTO server_preferences (server_id, vpn_auto, global_list) VALUES ('early-0', 0, 0)"
        )
        connection.execute(
            """INSERT INTO subjects (subject_id, subject_type, subject_role, implementation_kind,
                                      stable_key, desired_mode, is_active)
               VALUES (?, 'lan', 'lan_client', 'lan', ?, 'global', 1)""",
            (subject_id, subject_id),
        )

    observed = []
    monkeypatch.setattr(server_inventory, "get_runtime_logical_topologies", lambda ids: observed.append(ids) or {})
    monkeypatch.setattr(server_inventory, "get_runtime_logical_topology", lambda _id: None)
    for invalid in ("", "   ", " zzz "):
        assert server_inventory.get_server(invalid, observe_runtime=True) is None
    assert observed == []

    server = server_inventory.get_server("zzz", observe_runtime=True)
    assert observed == [["zzz"]]
    assert server["server_id"] == "zzz" and server["selectable"] is True
    assert server["preferences"]["vpn_auto"] is False and server["preferences"]["global_list"] is True
    assert server_inventory.get_server("inactive")["selectable"] is False
    assert server_inventory.get_server("absent") is None

    subject = {"subject_type": "lan"}
    assert _validate_subject_server_override_request(subject, "zzz") is None
    assert _validate_subject_server_override_request(subject, "inactive")["code"] == "SERVER_NOT_ACTIVE"
    assert _validate_subject_server_override_request(subject, "absent")["code"] == "SERVER_NOT_FOUND"
    assert observed == [["zzz"]]

    client = _client()
    for server_id, state, selectable in (
        ("zzz", "active", True), ("inactive", "missing", False), ("early-0", "active", False),
    ):
        response = client.get(f"/api/v2/servers/{server_id}")
        assert response.status_code == 200
        payload = response.json()
        assert payload["ok"] is True
        detail = payload["data"]["server"]
        assert detail["server_id"] == server_id and detail["inventory_state"] == state
        assert detail["selectable"] is selectable
    absent = client.get("/api/v2/servers/absent").json()
    assert absent["ok"] is False and absent["error"]["code"] == "SERVER_NOT_FOUND"

    def read_override():
        response = client.get(f"/api/v2/subjects/{subject_id}/server-override")
        assert response.status_code == 200
        payload = response.json()
        assert payload["ok"] is True
        return payload["data"]["server_override"]

    # Exercise the persistence owner, not a runtime apply job.
    assert read_override() is None
    saved = set_subject_server_override(subject_id, "zzz")
    assert saved["ok"] is True
    override = saved["override"]
    assert override["subject_id"] == subject_id and override["selected_server_id"] == "zzz"
    assert override["selected_target_kind"] == "server" and override["apply_state"] == "pending"
    assert read_override() == override
    for target, code in (
        ("early-0", "SERVER_NOT_USER_SELECTABLE"),
        ("inactive", "SERVER_NOT_FOUND_OR_INACTIVE"),
        ("absent", "SERVER_NOT_FOUND_OR_INACTIVE"),
    ):
        rejected = set_subject_server_override(subject_id, target)
        assert rejected["ok"] is False and rejected["error_code"] == code
        assert read_override() == override


def test_protected_preferences_exact_target_and_independent_groups(monkeypatch, tmp_path: Path) -> None:
    from fwrouter_api.services import server_preferences
    from fwrouter_api.services.server_inventory import list_servers

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_server("zzz", vpn_auto=False, raw_json={"private": "do-not-export"})
    assert list_servers(limit=1)[0]["preferences_version_supported"] is True
    with db_session() as connection:
        connection.executemany(
            "INSERT INTO servers (server_id, server_name, inventory_state) VALUES (?, ?, 'active')",
            [(f"other-{n}", f"other-{n}") for n in range(1000)],
        )
        connection.execute(
            """INSERT INTO server_ping_state (server_id, status, last_ping_ms, manual_status, manual_ping_ms)
               VALUES ('zzz', 'failed', 88, 'success', 31)"""
        )

    monkeypatch.setattr(server_preferences, "_maybe_reselect_vpn_auto_after_membership_change", lambda **kw: {})
    client = _client()

    def patch(expected, **changes):
        response = client.patch("/api/v2/servers/zzz/preferences", json={
            **changes, "expected_preferences": expected, "reconcile_mihomo": False,
        }).json()
        assert response["ok"], response
        result = response["data"]["server_preferences"]
        assert result["server"]["server_id"] == "zzz"
        assert result["server"]["ping"]["last_ping_ms"] == 31
        assert "do-not-export" not in json.dumps(result)
        return result["server"]["preferences"]

    auto = {"vpn_auto": False, "vpn_auto_priority": 0, "vpn_auto_priority_origin": "legacy"}
    patch({"global_list": True}, global_list=False)
    enabled = patch(auto, vpn_auto=True)
    assert enabled["global_list"] is False
    assert (enabled["vpn_auto_priority"], enabled["vpn_auto_priority_origin"]) == (1, "auto")
    visible = patch({"global_list": False}, global_list=True)
    assert visible["vpn_auto"] is True and visible["vpn_auto_priority_origin"] == "auto"
    enabled_auto = {key: enabled[key] for key in auto}
    with monkeypatch.context() as blocked:
        blocked.setattr(server_preferences, "_configured_auto_intent_is_editable", lambda *_: False)
        result = client.patch("/api/v2/servers/zzz/preferences", json={
            "vpn_auto_priority": 1, "expected_preferences": enabled_auto, "reconcile_mihomo": False,
        }).json()
        assert result["ok"] is False and result["error"]["code"] == "VPN_AUTO_EXCLUSIVE_SOURCE"
    manual = patch(enabled_auto, vpn_auto_priority=1)
    assert manual["vpn_auto_priority_origin"] == "manual"
    disabled = patch({key: manual[key] for key in auto}, vpn_auto=False)
    assert (disabled["vpn_auto_priority"], disabled["vpn_auto_priority_origin"]) == (1, "manual")


def test_protected_preferences_race_is_atomic_and_repeated_goal_is_noop(monkeypatch, tmp_path: Path) -> None:
    from contextlib import contextmanager
    from fwrouter_api.services import server_preferences
    from fwrouter_api.services.vpn_auto_selection_state import read_selection_revision

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_server("race", vpn_auto=True, vpn_auto_priority=1, vpn_auto_priority_origin="auto")
    with db_session() as connection:
        revision = read_selection_revision(connection)
    real_guard = server_preferences.xray_writer_guard

    @contextmanager
    def changed_at_entry(**kwargs):
        with real_guard(**kwargs):
            with db_session() as connection:
                connection.execute(
                    "UPDATE server_preferences SET vpn_auto_priority_origin='manual' WHERE server_id='race'"
                )
            yield

    def forbidden(*args, **kwargs):
        pytest.fail("Conflict and exact retry must not audit, invalidate or reconcile.")

    monkeypatch.setattr(server_preferences, "xray_writer_guard", changed_at_entry)
    monkeypatch.setattr(server_preferences, "write_audit_event", forbidden)
    monkeypatch.setattr("fwrouter_api.services.vpn_auto_selection_state.selection_pool_signature", forbidden)
    monkeypatch.setattr("fwrouter_api.services.vpn_auto_selection_state.advance_selection_revision", forbidden)
    monkeypatch.setattr("fwrouter_api.services.xray_vpn_auto_pending.mark_xray_vpn_auto_pending", forbidden)
    monkeypatch.setattr(server_preferences, "_maybe_reselect_vpn_auto_after_membership_change", forbidden)
    monkeypatch.setattr("fwrouter_api.services.servers._reconcile_mihomo_after_server_preferences", forbidden)
    expected = {"vpn_auto": True, "vpn_auto_priority": 1, "vpn_auto_priority_origin": "auto"}
    client = _client()
    path = "/api/v2/servers/race/preferences"
    response = client.patch(path, json={
        "vpn_auto": False, "global_list": False, "expected_preferences": {**expected, "global_list": True},
    })
    assert response.status_code == 200
    payload = response.json()
    assert payload["ok"] is False and payload["error"]["code"] == "SERVER_PREFERENCES_CONFLICT"
    assert payload["data"]["server_preferences"]["conflict_group"] == "vpn_auto"
    assert payload["data"]["server_preferences"]["changed"] is False
    retry = client.patch(path, json={"vpn_auto_priority": 1, "expected_preferences": expected}).json()
    assert retry["ok"] and retry["data"]["server_preferences"]["changed"] is False
    with db_session() as connection:
        row = connection.execute(
            "SELECT vpn_auto, vpn_auto_priority, vpn_auto_priority_origin, global_list "
            "FROM server_preferences WHERE server_id='race'"
        ).fetchone()
        assert tuple(row) == (1, 1, "manual", 1)
        assert read_selection_revision(connection) == revision


def test_enabling_vpn_auto_without_explicit_priority_defaults_to_one(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_server("srv-new", vpn_auto=False, vpn_auto_priority=0)
    client = _client()

    response = client.patch(
        "/api/v2/servers/srv-new/preferences",
        json={"vpn_auto": True, "reconcile_mihomo": False},
    )

    assert response.status_code == 200
    payload = response.json()["data"]["server_preferences"]
    assert payload["ok"] is True
    assert payload["server"]["preferences"]["vpn_auto"] is True
    assert payload["server"]["preferences"]["vpn_auto_priority"] == 1
    assert payload["server"]["preferences"]["vpn_auto_priority_origin"] == "auto"

    removed = client.patch(
        "/api/v2/servers/srv-new/preferences",
        json={"vpn_auto": False, "reconcile_mihomo": False},
    )

    assert removed.status_code == 200
    removed_payload = removed.json()["data"]["server_preferences"]
    assert removed_payload["server"]["preferences"]["vpn_auto"] is False
    assert removed_payload["server"]["preferences"]["vpn_auto_priority"] == 0
    assert removed_payload["server"]["preferences"]["vpn_auto_priority_origin"] == "auto"


def test_ui_echo_priority_zero_uses_canonical_auto_priority(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_server("srv-new", vpn_auto=False, vpn_auto_priority=0)
    client = _client()

    response = client.patch(
        "/api/v2/servers/srv-new/preferences",
        json={"vpn_auto": True, "vpn_auto_priority": 0, "reconcile_mihomo": False},
    )

    assert response.status_code == 200
    payload = response.json()["data"]["server_preferences"]
    assert payload["server"]["preferences"]["vpn_auto"] is True
    assert payload["server"]["preferences"]["vpn_auto_priority"] == 1
    assert payload["server"]["preferences"]["vpn_auto_priority_origin"] == "auto"

    removed = client.patch(
        "/api/v2/servers/srv-new/preferences",
        json={"vpn_auto": False, "vpn_auto_priority": 1, "reconcile_mihomo": False},
    )

    assert removed.status_code == 200
    removed_payload = removed.json()["data"]["server_preferences"]
    assert removed_payload["server"]["preferences"]["vpn_auto"] is False
    assert removed_payload["server"]["preferences"]["vpn_auto_priority"] == 0
    assert removed_payload["server"]["preferences"]["vpn_auto_priority_origin"] == "auto"


def test_enabling_vpn_auto_preserves_explicit_priority_two_to_five(monkeypatch, tmp_path: Path) -> None:
    for priority in range(2, 6):
        _configure_env(monkeypatch, tmp_path / f"priority-{priority}")
        initialize_database()
        _seed_server("srv-new", vpn_auto=False, vpn_auto_priority=0)
        client = _client()

        response = client.patch(
            "/api/v2/servers/srv-new/preferences",
            json={"vpn_auto": True, "vpn_auto_priority": priority, "reconcile_mihomo": False},
        )

        assert response.status_code == 200
        payload = response.json()["data"]["server_preferences"]
        assert payload["server"]["preferences"]["vpn_auto_priority"] == priority


def test_standalone_priority_zero_is_manual(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_server("srv-new", vpn_auto=False, vpn_auto_priority=1, vpn_auto_priority_origin="auto")
    client = _client()

    response = client.patch(
        "/api/v2/servers/srv-new/preferences",
        json={"vpn_auto_priority": 0, "reconcile_mihomo": False},
    )

    assert response.status_code == 200
    payload = response.json()["data"]["server_preferences"]
    assert payload["server"]["preferences"]["vpn_auto_priority"] == 0
    assert payload["server"]["preferences"]["vpn_auto_priority_origin"] == "manual"


def test_manual_priority_survives_vpn_auto_remove(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_server("srv-manual", vpn_auto=False, vpn_auto_priority=0)
    client = _client()

    enabled = client.patch(
        "/api/v2/servers/srv-manual/preferences",
        json={"vpn_auto": True, "reconcile_mihomo": False},
    )
    manual = client.patch(
        "/api/v2/servers/srv-manual/preferences",
        json={"vpn_auto_priority": 3, "reconcile_mihomo": False},
    )
    removed = client.patch(
        "/api/v2/servers/srv-manual/preferences",
        json={"vpn_auto": False, "reconcile_mihomo": False},
    )

    assert enabled.status_code == 200
    assert manual.status_code == 200
    assert removed.status_code == 200
    payload = removed.json()["data"]["server_preferences"]
    assert payload["server"]["preferences"]["vpn_auto"] is False
    assert payload["server"]["preferences"]["vpn_auto_priority"] == 3
    assert payload["server"]["preferences"]["vpn_auto_priority_origin"] == "manual"


def test_update_server_preferences_rejects_invalid_priority(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_server("srv-new", vpn_auto=False, vpn_auto_priority=0)
    client = _client()

    too_low = client.patch(
        "/api/v2/servers/srv-new/preferences",
        json={"vpn_auto_priority": -2, "reconcile_mihomo": False},
    )
    too_high = client.patch(
        "/api/v2/servers/srv-new/preferences",
        json={"vpn_auto_priority": 6, "reconcile_mihomo": False},
    )
    floating = client.patch(
        "/api/v2/servers/srv-new/preferences",
        json={"vpn_auto_priority": 1.5, "reconcile_mihomo": False},
    )

    assert too_low.status_code == 422
    assert too_high.status_code == 422
    assert floating.status_code == 422


def test_priority_eligibility_boundary_reconciles_xray_but_zero_to_one_does_not(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_server("srv-eligibility", vpn_auto=True, vpn_auto_priority=-1, vpn_auto_priority_origin="manual")
    calls: list[bool] = []

    def reconcile(*, enabled: bool) -> dict[str, object]:
        calls.append(enabled)
        return {"ok": True}

    monkeypatch.setattr(
        "fwrouter_api.services.server_preferences._maybe_reselect_vpn_auto_after_membership_change",
        lambda **_: {"ok": True, "triggered": False},
    )
    from fwrouter_api.services.server_preferences import update_server_preferences as update_preferences
    from fwrouter_api.services.vpn_auto_selection_state import read_selection_revision
    from fwrouter_api.services.xray_vpn_auto_pending import get_xray_vpn_auto_pending_state

    def _fences() -> tuple[int, int]:
        with db_session() as connection:
            selection_revision = read_selection_revision(connection)
        pending_revision = int(get_xray_vpn_auto_pending_state()["revision"])
        return selection_revision, pending_revision

    selection_revision_0, pending_revision_0 = _fences()

    enters_pool = update_preferences(
        "srv-eligibility", vpn_auto_priority=0, reconcile_after_preferences=reconcile,
    )
    assert enters_pool["ok"] is True
    selection_revision_1, pending_revision_1 = _fences()
    assert selection_revision_1 == selection_revision_0 + 1
    assert pending_revision_1 == pending_revision_0 + 1
    assert enters_pool["xray_vpn_auto_reconcile"]["revision"] == pending_revision_1

    remains_in_pool = update_preferences(
        "srv-eligibility", vpn_auto_priority=1, reconcile_after_preferences=reconcile,
    )
    assert remains_in_pool["ok"] is True
    selection_revision_2, pending_revision_2 = _fences()
    assert selection_revision_2 == selection_revision_1 + 1
    assert pending_revision_2 == pending_revision_1
    assert remains_in_pool["xray_vpn_auto_reconcile"] is None

    leaves_pool = update_preferences(
        "srv-eligibility", vpn_auto_priority=-1, reconcile_after_preferences=reconcile,
    )
    assert leaves_pool["ok"] is True
    selection_revision_3, pending_revision_3 = _fences()
    assert selection_revision_3 == selection_revision_2 + 1
    assert pending_revision_3 == pending_revision_2 + 1
    assert leaves_pool["xray_vpn_auto_reconcile"]["revision"] == pending_revision_3

    _seed_server("srv-not-member", vpn_auto=False, vpn_auto_priority=-1, vpn_auto_priority_origin="manual")
    excluded = update_preferences(
        "srv-not-member", vpn_auto_priority=0, reconcile_after_preferences=reconcile,
    )
    assert excluded["ok"] is True
    selection_revision_4, pending_revision_4 = _fences()
    assert selection_revision_4 == selection_revision_3
    assert pending_revision_4 == pending_revision_3
    assert excluded["xray_vpn_auto_reconcile"] is None
    unchanged = update_preferences(
        "srv-not-member", vpn_auto_priority=0, reconcile_after_preferences=reconcile,
    )
    assert unchanged["changed"] is False
    assert calls == [True, True, True]


def test_admin_fixed_server_precheck_failure_is_structured_job_error(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _install_synthetic_generation_owner(monkeypatch, tmp_path)
    _seed_server("srv-fixed")
    client = _client()

    monkeypatch.setattr(
        "fwrouter_api.adapters.mihomo.DEFAULT_MIHOMO_ADAPTER",
        SimpleNamespace(get_active_server_id=lambda: "srv-old"),
    )
    monkeypatch.setattr(
        "fwrouter_api.services.server_ping.check_server_delay",
        lambda server_id, **kwargs: {
            "ok": False,
            "server_id": server_id,
            "status": "failed",
            "last_ping_ms": None,
            "error_code": "MIHOMO_DELAY_FAILED",
            "error_message": "Delay check failed.",
        },
    )

    response = client.post(
        "/api/v2/routing/global/fixed-server",
        json={"server_id": "srv-fixed", "requested_by": "ui", "confirm_switch": True},
    )
    job_id = response.json()["data"]["job"]["job_id"]
    get_default_job_manager().wait_for_idle(timeout_seconds=2.0)
    job_response = client.get(f"/api/v2/jobs/{job_id}")
    payload = job_response.json()["data"]

    assert job_response.status_code == 200
    assert payload["status"] == "failed"
    assert payload["error"]["code"] == "GLOBAL_FIXED_SERVER_PRE_CHECK_FAILED"
    assert payload["error"]["stage"] == "pre_check"
    assert payload["error"]["server_id"] == "srv-fixed"
    assert payload["error"]["job_id"] == job_id
    assert "Delay check failed" in payload["error"]["message"]


def test_admin_fixed_server_invalid_server_failure_has_validation_stage(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    client = _client()
    monkeypatch.setattr(
        "fwrouter_api.adapters.mihomo.DEFAULT_MIHOMO_ADAPTER",
        SimpleNamespace(get_active_server_id=lambda: "srv-old"),
    )

    response = client.post(
        "/api/v2/routing/global/fixed-server",
        json={"server_id": "missing-server", "requested_by": "ui", "confirm_switch": True},
    )
    job_id = response.json()["data"]["job"]["job_id"]
    get_default_job_manager().wait_for_idle(timeout_seconds=2.0)
    payload = client.get(f"/api/v2/jobs/{job_id}").json()["data"]

    assert payload["status"] == "failed"
    assert payload["error"]["code"] == "SERVER_NOT_FOUND_OR_INACTIVE"
    assert payload["error"]["stage"] == "validation"
    assert payload["error"]["server_id"] == "missing-server"


def test_get_vpn_auto_state_reports_no_candidates(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    ensure_routing_global_state()
    monkeypatch.setattr(
        "fwrouter_api.services.runtime_adapters.DEFAULT_MIHOMO_ADAPTER",
        SimpleNamespace(
            health=lambda: SimpleNamespace(runtime_state="running", active_server_id=None, details={"selectors": {}})
        ),
    )

    state = get_vpn_auto_state()

    assert state["enabled_candidates_count"] == 0
    assert state["problem_code"] == "vpn_auto_no_candidates"


def test_nonmutating_selector_proof_is_fresh_unless_presentation_opts_into_cache(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    ensure_routing_global_state()
    calls = []

    def observe(_adapter, _operations, *, read_only=False):
        calls.append(read_only)
        return None, {"error_code": "VPN_RUNTIME_CONTROLLER_UNREACHABLE", "error_message": "fixture"}

    monkeypatch.setattr(selector_service, "_runtime_health_or_error", observe)
    get_vpn_auto_state(read_only=True)
    get_vpn_auto_state(read_only=True, cache_runtime=True)
    get_vpn_auto_state(cache_runtime=True)
    assert calls == [False, True, False]


def test_get_vpn_auto_state_handles_missing_mihomo_health(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    ensure_routing_global_state()
    _seed_server("srv-a", vpn_auto=True)
    monkeypatch.setattr(
        "fwrouter_api.services.runtime_adapters.DEFAULT_MIHOMO_ADAPTER",
        SimpleNamespace(health=lambda: None),
    )

    state = get_vpn_auto_state()

    assert state["mihomo_runtime_state"] == "failed"
    assert state["selector_runtime"] == {}
    assert state["problem_code"] == "mihomo_controller_unreachable"
    assert state["recommended_action"] == "restore_mihomo_runtime"


def test_get_vpn_auto_state_reports_candidates_missing_from_mihomo_group(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_server("srv-hidden", vpn_auto=True, global_list=False)
    _seed_global_auto_state(None)
    monkeypatch.setattr(
        "fwrouter_api.services.runtime_adapters.DEFAULT_MIHOMO_ADAPTER",
        SimpleNamespace(
            health=lambda: SimpleNamespace(
                runtime_state="running",
                active_server_id=None,
                details={"selectors": {"vpn_auto_targets": ["DIRECT"], "vpn_global_targets": ["vpn-auto", "DIRECT"]}},
            )
        ),
    )

    state = get_vpn_auto_state()

    assert state["enabled_candidates_count"] == 1
    assert state["config_consistent"] is False
    assert state["problem_code"] == "vpn_auto_candidates_not_in_mihomo_config"


def test_get_vpn_auto_state_marks_runtime_unmapped_active_target_structurally_invalid(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_server("srv-unmapped")
    _seed_global_auto_state("srv-unmapped")
    monkeypatch.setattr(
        "fwrouter_api.services.runtime_adapters.DEFAULT_MIHOMO_ADAPTER",
        SimpleNamespace(
            health=lambda: SimpleNamespace(
                runtime_state="running",
                active_server_id="srv-unmapped",
                details={"selectors": {"vpn_auto_targets": ["DIRECT"], "vpn_global_targets": ["vpn-auto", "DIRECT"]}},
            )
        ),
    )

    state = get_vpn_auto_state()

    assert state["active_auto_target_valid"] is False
    assert state["active_auto_server_valid"] is False
    assert state["problem_code"] == "vpn_auto_candidates_not_in_mihomo_config"


def test_get_vpn_auto_state_reports_invalid_active_auto_server(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_server("srv-1")
    _seed_server("srv-missing", vpn_auto=False)
    _seed_global_auto_state("srv-missing")
    monkeypatch.setattr(
        "fwrouter_api.services.runtime_adapters.DEFAULT_MIHOMO_ADAPTER",
        SimpleNamespace(
            health=lambda: SimpleNamespace(
                runtime_state="running",
                active_server_id="srv-missing",
                details={"selectors": {"vpn_auto_targets": ["srv-1", "DIRECT"], "vpn_global_targets": ["vpn-auto", "DIRECT"]}},
            )
        ),
    )

    state = get_vpn_auto_state()

    assert state["active_auto_server_id"] == "srv-missing"
    assert state["active_auto_target_valid"] is False
    assert state["active_auto_server_valid"] is False
    assert state["problem_code"] == "active_auto_server_invalid"


def test_get_vpn_auto_state_rejects_active_server_with_failed_auto_health(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_server("srv-1")
    _seed_global_auto_state("srv-1")
    _seed_ping_state("srv-1", status="failed", last_ping_ms=None, checked_by="watchdog", source="watchdog")
    monkeypatch.setattr(
        "fwrouter_api.services.traffic.get_traffic_accounting_state",
        lambda: {
            "safe_for_watchdog_auto": True,
            "signal_authoritative": True,
            "signal_fresh": True,
        },
    )
    monkeypatch.setattr(
        "fwrouter_api.services.runtime_adapters.DEFAULT_MIHOMO_ADAPTER",
        SimpleNamespace(
            health=lambda: SimpleNamespace(
                runtime_state="running",
                active_server_id="srv-1",
                details={"selectors": {"vpn_auto_targets": ["srv-1", "DIRECT"], "vpn_global_targets": ["vpn-auto", "DIRECT"]}},
            )
        ),
    )

    state = get_vpn_auto_state()

    assert state["active_auto_target_valid"] is True
    assert state["active_auto_server_valid"] is False
    assert state["problem_code"] == "active_auto_server_invalid"


def test_get_vpn_auto_state_does_not_accept_manual_ping_as_auto_health(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_server("srv-1")
    _seed_global_auto_state("srv-1")
    _seed_ping_state("srv-1", status="success", last_ping_ms=25, checked_by="ui", source="manual")
    monkeypatch.setattr(
        "fwrouter_api.services.traffic.get_traffic_accounting_state",
        lambda: {
            "safe_for_watchdog_auto": True,
            "signal_authoritative": True,
            "signal_fresh": True,
        },
    )
    monkeypatch.setattr(
        "fwrouter_api.services.runtime_adapters.DEFAULT_MIHOMO_ADAPTER",
        SimpleNamespace(
            health=lambda: SimpleNamespace(
                runtime_state="running",
                active_server_id="srv-1",
                details={"selectors": {"vpn_auto_targets": ["srv-1", "DIRECT"], "vpn_global_targets": ["vpn-auto", "DIRECT"]}},
            )
        ),
    )

    state = get_vpn_auto_state()

    assert state["active_auto_target_valid"] is True
    assert state["active_auto_server_valid"] is False
    assert state["problem_code"] == "active_auto_server_invalid"
    assert state["active_auto_health_state"] == "unknown"


def test_get_vpn_auto_state_keeps_unknown_health_separate_from_mapped_target(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_server("srv-unknown")
    _seed_global_auto_state("srv-unknown")
    monkeypatch.setattr(
        "fwrouter_api.services.runtime_adapters.DEFAULT_MIHOMO_ADAPTER",
        SimpleNamespace(
            health=lambda: SimpleNamespace(
                runtime_state="running",
                active_server_id="srv-unknown",
                details={"selectors": {"vpn_auto_targets": ["srv-unknown", "DIRECT"], "vpn_global_targets": ["vpn-auto", "DIRECT"]}},
            )
        ),
    )

    state = get_vpn_auto_state()

    assert state["active_auto_target_valid"] is True
    assert state["active_auto_server_valid"] is False
    assert state["candidate_scores"][0]["ping_status"] == "unknown"
    assert state["active_auto_health_state"] == "unknown"
    assert state["selection_revision"] is not None


def test_selector_health_classification_requires_fresh_automatic_evidence() -> None:
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    assert selector_service._candidate_auto_health_state({"ping": {
        "status": "success", "source": "watchdog", "checked_at": now.isoformat(),
    }}) == "healthy"
    assert selector_service._candidate_auto_health_state({"ping": {
        "status": "failed", "source": "selector", "checked_at": now.isoformat(),
    }}) == "unhealthy"
    assert selector_service._candidate_auto_health_state({"ping": {
        "status": "failed", "source": "selector", "checked_at": (now - timedelta(seconds=121)).isoformat(),
    }}) == "unknown"
    assert selector_service._candidate_auto_health_state({"ping": {
        "status": "success", "source": "manual", "checked_at": now.isoformat(),
    }}) == "unknown"
    assert selector_service._candidate_auto_health_state({"ping": {
        "status": "success", "source": "watchdog", "checked_at": None,
    }}) == "unknown"


def test_subscription_selection_preserves_eligible_active_target_when_health_is_unknown(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_server("srv-unknown")
    _seed_global_auto_state("srv-unknown")
    runtime = SimpleNamespace(
        health=lambda: SimpleNamespace(
            runtime_state="running",
            active_server_id="srv-unknown",
            details={"selectors": {"vpn_auto_now": "srv-unknown", "vpn_auto_targets": ["srv-unknown"]}},
        ),
        list_servers=lambda: [SimpleNamespace(server_id="srv-unknown")],
        apply_server=lambda _target: pytest.fail("unknown health must not cause a selector write"),
    )
    monkeypatch.setattr(
        "fwrouter_api.services.runtime_adapters.DEFAULT_MIHOMO_ADAPTER",
        runtime,
    )
    monkeypatch.setattr(
        "fwrouter_api.services.selector.check_server_delays",
        lambda *_args, **_kwargs: pytest.fail("unknown health must not trigger an immediate probe"),
    )

    result = select_vpn_auto_server(
        apply=True,
        reason="subscription_refresh_auto_select",
        origin="subscription",
        check_on_demand=True,
        post_check=True,
    )

    assert result["ok"] is True
    assert result["selection_outcome"] == "noop"
    assert result["health_state"] == "unknown"
    assert result["selector_readback_matches"] is True


def test_get_vpn_auto_state_reports_stale_traffic_signal(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_server("srv-1")
    _seed_global_auto_state("srv-1")
    _seed_ping_state("srv-1", checked_by="selector:pytest", source="selector")
    monkeypatch.setattr(
        "fwrouter_api.services.runtime_adapters.DEFAULT_MIHOMO_ADAPTER",
        SimpleNamespace(
            health=lambda: SimpleNamespace(
                runtime_state="running",
                active_server_id="srv-1",
                details={"selectors": {"vpn_auto_targets": ["srv-1", "DIRECT"], "vpn_global_targets": ["vpn-auto", "DIRECT"]}},
            )
        ),
    )
    monkeypatch.setattr(
        "fwrouter_api.services.traffic.get_traffic_accounting_state",
        lambda: {
            "last_collected_at": None,
            "monthly_source": "local",
            "safe_for_watchdog_auto": False,
            "signal_authoritative": False,
            "signal_fresh": False,
        },
    )
    monkeypatch.setattr("fwrouter_api.services.selector._traffic_collector_installed", lambda: False)

    state = get_vpn_auto_state()

    assert state["traffic_signal_fresh"] is False
    assert state["problem_code"] == "metrics_source_unconfigured"


def test_get_vpn_auto_state_uses_server_name_for_mihomo_target_consistency(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    with db_session() as connection:
        connection.execute(
            """
            INSERT INTO servers (
                server_id,
                server_name,
                provider_name,
                inventory_state
            )
            VALUES ('custom-https:proxy6:aaaa1111', 'Proxy6', 'pytest', 'active')
            """
        )
        connection.execute(
            """
            INSERT INTO server_preferences (
                server_id,
                vpn_auto,
                global_list
            )
            VALUES ('custom-https:proxy6:aaaa1111', 1, 0)
            """
        )
    _seed_global_auto_state("custom-https:proxy6:aaaa1111")
    _seed_ping_state("custom-https:proxy6:aaaa1111", checked_by="selector:pytest", source="selector")
    monkeypatch.setattr(
        "fwrouter_api.services.runtime_adapters.DEFAULT_MIHOMO_ADAPTER",
        SimpleNamespace(
            health=lambda: SimpleNamespace(
                runtime_state="running",
                active_server_id="custom-https:proxy6:aaaa1111",
                details={"selectors": {"vpn_auto_targets": ["Proxy6", "DIRECT"], "vpn_global_targets": ["vpn-auto", "DIRECT"]}},
            )
        ),
    )

    state = get_vpn_auto_state()

    assert state["config_consistent"] is True
    assert state["active_auto_target_valid"] is True
    assert state["active_auto_server_valid"] is True


def test_get_vpn_auto_state_uses_runtime_name_for_subscription_target_consistency(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    server_id = "sub:abc123"
    runtime_name = "Auto Server - NEW [abc123]"
    _seed_server(
        server_id,
        server_name="Auto Server - NEW",
        raw_json={
            "name": "Auto Server - NEW",
            "_fwrouter_runtime_name": runtime_name,
        },
        vpn_auto=True,
    )
    _seed_global_auto_state(server_id)
    _seed_ping_state(server_id, checked_by="selector:pytest", source="selector")
    monkeypatch.setattr(
        "fwrouter_api.services.traffic.get_traffic_accounting_state",
        lambda: {
            "safe_for_watchdog_auto": True,
            "signal_authoritative": True,
            "signal_fresh": True,
        },
    )
    monkeypatch.setattr(
        "fwrouter_api.services.runtime_adapters.DEFAULT_MIHOMO_ADAPTER",
        SimpleNamespace(
            health=lambda: SimpleNamespace(
                runtime_state="running",
                active_server_id=server_id,
                details={
                    "selectors": {
                        "vpn_auto_targets": [runtime_name, "DIRECT"],
                        "vpn_global_targets": ["vpn-auto", runtime_name, "DIRECT"],
                    }
                },
            )
        ),
    )

    state = get_vpn_auto_state()

    assert state["auto_selectable_candidate_target_names"] == [runtime_name]
    assert state["config_consistent"] is True
    assert state["active_auto_target_valid"] is True
    assert state["active_auto_server_valid"] is True
    assert state["problem_code"] is None


def test_select_vpn_auto_server_uses_runtime_selector_targets_when_inventory_is_partial(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    runtime_a = "Auto A [aaaa1111]"
    runtime_b = "Auto B [bbbb2222]"
    _seed_server(
        "sub:aaaa1111",
        server_name="Auto A",
        raw_json={"_fwrouter_runtime_name": runtime_a},
        vpn_auto=True,
    )
    _seed_server(
        "sub:bbbb2222",
        server_name="Auto B",
        raw_json={"_fwrouter_runtime_name": runtime_b},
        vpn_auto=True,
    )
    _seed_global_auto_state("sub:aaaa1111")
    _seed_ping_state("sub:aaaa1111", last_ping_ms=200, checked_by="watchdog", source="watchdog")
    _seed_ping_state("sub:bbbb2222", last_ping_ms=50, checked_by="watchdog", source="watchdog")
    monkeypatch.setattr(
        "fwrouter_api.services.runtime_adapters.DEFAULT_MIHOMO_ADAPTER",
        SimpleNamespace(
            health=lambda: SimpleNamespace(
                runtime_state="running",
                active_server_id=runtime_a,
                details={
                    "selectors": {
                        "vpn_auto_targets": [runtime_a, runtime_b, "DIRECT"],
                        "vpn_global_targets": ["vpn-auto", runtime_a, runtime_b, "DIRECT"],
                    }
                },
            ),
            list_servers=lambda: [SimpleNamespace(server_id=runtime_a)],
            apply_server=lambda server_id: SimpleNamespace(
                ok=True,
                active_server_id=server_id,
                to_dict=lambda: {"ok": True, "active_server_id": server_id},
            ),
        ),
    )

    result = select_vpn_auto_server(apply=False, reason="pytest-runtime-selector-targets")

    assert result["candidates_count"] == 2
    assert result["selected_server_id"] == "sub:bbbb2222"


def test_restore_selector_state_tolerates_missing_active_auto_target(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_server("sub:missing")
    _seed_global_auto_state("sub:missing")
    with db_session() as connection:
        connection.execute(
            "UPDATE servers SET inventory_state = 'missing' WHERE server_id = 'sub:missing'"
        )

    class _RuntimeOps:
        def list_servers(self):
            return [SimpleNamespace(server_id="Runtime Server")]

        def apply_server_to_selector(self, selector_name, server_id):
            return SimpleNamespace(
                ok=True,
                to_dict=lambda: {
                    "ok": True,
                    "selector_name": selector_name,
                    "requested_server_id": server_id,
                },
            )

    operations = _RuntimeOps()
    monkeypatch.setattr(
        "fwrouter_api.services.selector._active_selector_runtime",
        lambda: (
            {
                "adapter_id": "mihomo",
                "capabilities": ["health", "list_servers", "apply_selector"],
            },
            operations,
        ),
    )
    monkeypatch.setattr(
        "fwrouter_api.services.selector._runtime_health_or_error",
        lambda adapter, operations: (
            SimpleNamespace(runtime_state=SimpleNamespace(value="running")),
            None,
        ),
    )

    result = restore_mihomo_selector_state(requested_by="pytest")

    assert result["ok"] is True
    assert result["vpn_auto_restore"]["skipped"] is True
    assert result["vpn_auto_restore"]["skip_reason"] == "active_auto_server_not_in_runtime_inventory"
    assert result["vpn_global_restore"]["requested_server_id"] == "vpn-auto"


def test_get_vpn_auto_state_ignores_negative_priority_candidate_for_mihomo_consistency(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    with db_session() as connection:
        connection.execute(
            """
            INSERT INTO servers (
                server_id,
                server_name,
                provider_name,
                inventory_state
            )
            VALUES ('custom-https:proxy6:aaaa1111', 'Proxy6', 'pytest', 'active')
            """
        )
        connection.execute(
            """
            INSERT INTO server_preferences (
                server_id,
                vpn_auto,
                vpn_auto_priority,
                global_list
            )
            VALUES ('custom-https:proxy6:aaaa1111', 1, -1, 1)
            """
        )
    _seed_global_auto_state(None)
    monkeypatch.setattr(
        "fwrouter_api.services.runtime_adapters.DEFAULT_MIHOMO_ADAPTER",
        SimpleNamespace(
            health=lambda: SimpleNamespace(
                runtime_state="running",
                active_server_id=None,
                details={"selectors": {"vpn_auto_targets": ["DIRECT"], "vpn_global_targets": ["vpn-auto", "DIRECT"]}},
            )
        ),
    )

    state = get_vpn_auto_state()

    assert state["enabled_candidates_count"] == 0
    assert state["auto_selectable_candidates_count"] == 0
    assert state["config_consistent"] is True
    assert state["problem_code"] == "vpn_auto_no_candidates"


def test_vpn_auto_state_endpoint_returns_diagnostics(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    monkeypatch.setattr(
        "fwrouter_api.routes.selector.get_vpn_auto_state",
        lambda **kwargs: {
            "enabled_candidates_count": 0,
            "problem_code": "vpn_auto_no_candidates",
            "read_only": kwargs.get("read_only"),
            "cache_runtime": kwargs.get("cache_runtime"),
        },
    )

    with _client() as client:
        response = client.get("/api/v2/selector/vpn-auto/state")

    assert response.status_code == 200
    assert response.json()["data"]["vpn_auto"]["problem_code"] == "vpn_auto_no_candidates"
    assert response.json()["data"]["vpn_auto"]["read_only"] is True
    assert response.json()["data"]["vpn_auto"]["cache_runtime"] is True


def test_vpn_auto_state_endpoint_does_not_create_routing_state(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    monkeypatch.setattr(
        "fwrouter_api.services.selector._active_selector_runtime",
        lambda: (
            {"adapter_id": "pytest", "capabilities": ["health"]},
            None,
        ),
    )
    monkeypatch.setattr(
        "fwrouter_api.services.selector._runtime_health_or_error",
        lambda adapter, operations, **_kwargs: (
            SimpleNamespace(
                runtime_state="running",
                details={"selectors": {"vpn_auto_targets": [], "vpn_global_targets": []}},
            ),
            None,
        ),
    )
    before = _routing_rows()

    with _client() as client:
        response = client.get("/api/v2/selector/vpn-auto/state")

    assert response.status_code == 200
    assert _routing_rows() == before


def test_vpn_auto_selector_get_never_updates_ping_state(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    captured: dict[str, object] = {}

    def _fake_select_vpn_auto_server(**kwargs):
        captured.update(kwargs)
        return {"ok": True, "selected_server_id": "srv-1"}

    monkeypatch.setattr(
        "fwrouter_api.routes.selector.select_vpn_auto_server",
        _fake_select_vpn_auto_server,
    )

    with _client() as client:
        response = client.get(
            "/api/v2/selector/vpn-auto?check_on_demand=true&update_ping_state=true"
        )

    assert response.status_code == 200
    assert captured["check_on_demand"] is True
    assert captured["update_ping_state"] is False


def test_vpn_auto_switch_endpoint_passes_requested_by(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    captured: dict[str, object] = {}

    def _fake_select_vpn_auto_server(**kwargs):
        captured.update(kwargs)
        return {
            "ok": True,
            "selected_server_id": "srv-1",
            "active_after": "srv-1",
        }

    monkeypatch.setattr(
        "fwrouter_api.routes.selector.select_vpn_auto_server",
        _fake_select_vpn_auto_server,
    )

    with _client() as client:
        response = client.post(
            "/api/v2/selector/vpn-auto/switch",
            json={
                "confirm_switch": True,
                "requested_by": "external_client",
                "management_context": {
                    "client_name": "pytest",
                    "action": "switch_best_vpn_auto_server",
                },
            },
        )

    assert response.status_code == 200
    assert captured["apply"] is True
    assert captured["requested_by"] == "external_client"
    assert captured["management_context"]["action"] == "switch_best_vpn_auto_server"


def test_vpn_auto_switch_endpoint_rejects_incomplete_external_attribution(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    called = {"value": False}

    def _fake_select_vpn_auto_server(**kwargs):
        called["value"] = True
        return {"ok": True}

    monkeypatch.setattr(
        "fwrouter_api.routes.selector.select_vpn_auto_server",
        _fake_select_vpn_auto_server,
    )

    with _client() as client:
        response = client.post(
            "/api/v2/selector/vpn-auto/switch",
            json={"confirm_switch": True, "requested_by": "external_client"},
        )

    payload = response.json()
    assert response.status_code == 200
    assert payload["ok"] is False
    assert payload["error"]["code"] == "MANAGEMENT_ATTRIBUTION_INCOMPLETE"
    assert payload["error"]["missing_fields"] == ["client_name", "action"]
    assert called["value"] is False


def test_remove_active_vpn_auto_server_triggers_reselect(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_server("srv-1")
    _seed_server("srv-2")
    _seed_global_auto_state("srv-1")
    monkeypatch.setattr(
        "fwrouter_api.services.servers._reconcile_mihomo_after_server_preferences",
        lambda **kwargs: {"ok": True},
    )

    calls = {"count": 0}

    def _fake_state():
        calls["count"] += 1
        if calls["count"] == 1:
            return {
                "server_mode": "auto",
                "enabled_candidates_count": 1,
                "auto_selectable_candidates_count": 1,
                "active_auto_server_id": "srv-1",
                "active_auto_server_valid": False,
            }
        return {
            "server_mode": "auto",
            "enabled_candidates_count": 1,
            "auto_selectable_candidates_count": 1,
            "active_auto_server_id": "srv-2",
            "active_auto_server_valid": True,
        }

    selector_calls: list[dict[str, object]] = []
    monkeypatch.setattr("fwrouter_api.services.selector.get_vpn_auto_state", _fake_state)
    monkeypatch.setattr(
        "fwrouter_api.services.selector.select_vpn_auto_server",
        lambda **kwargs: selector_calls.append(kwargs) or {"ok": True, "selected_server_id": "srv-2", "active_after": "srv-2"},
    )

    result = update_server_preferences("srv-1", vpn_auto=False, reconcile_mihomo=True)

    assert result["ok"] is True
    assert result["auto_select"]["triggered"] is True
    assert selector_calls


def test_replace_vpn_auto_servers_triggers_reselect_when_active_removed(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_server("srv-1")
    _seed_server("srv-2")
    _seed_global_auto_state("srv-1")
    monkeypatch.setattr(
        "fwrouter_api.services.servers._reconcile_mihomo_after_server_preferences",
        lambda **kwargs: {"ok": True},
    )

    calls = {"count": 0}

    def _fake_state():
        calls["count"] += 1
        if calls["count"] == 1:
            return {
                "server_mode": "auto",
                "enabled_candidates_count": 1,
                "auto_selectable_candidates_count": 1,
                "active_auto_server_id": "srv-1",
                "active_auto_server_valid": False,
            }
        return {
            "server_mode": "auto",
            "enabled_candidates_count": 1,
            "auto_selectable_candidates_count": 1,
            "active_auto_server_id": "srv-2",
            "active_auto_server_valid": True,
        }

    selector_calls: list[dict[str, object]] = []
    monkeypatch.setattr("fwrouter_api.services.selector.get_vpn_auto_state", _fake_state)
    monkeypatch.setattr(
        "fwrouter_api.services.selector.select_vpn_auto_server",
        lambda **kwargs: selector_calls.append(kwargs) or {"ok": True, "selected_server_id": "srv-2", "active_after": "srv-2"},
    )

    result = replace_vpn_auto_servers(["srv-2"], reconcile_mihomo=True)

    assert result["ok"] is True
    assert result["auto_select"]["triggered"] is True
    assert selector_calls


def test_remove_non_active_vpn_auto_server_does_not_unnecessarily_reselect(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_server("srv-1")
    _seed_server("srv-2")
    _seed_global_auto_state("srv-1")
    monkeypatch.setattr(
        "fwrouter_api.services.servers._reconcile_mihomo_after_server_preferences",
        lambda **kwargs: {"ok": True},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.selector.get_vpn_auto_state",
        lambda: {
            "server_mode": "auto",
            "enabled_candidates_count": 1,
            "active_auto_server_id": "srv-1",
            "active_auto_server_valid": True,
        },
    )

    called = {"value": False}
    monkeypatch.setattr(
        "fwrouter_api.services.selector.select_vpn_auto_server",
        lambda **kwargs: called.__setitem__("value", True) or {"ok": True},
    )

    result = update_server_preferences("srv-2", vpn_auto=False, reconcile_mihomo=True)

    assert result["ok"] is True
    assert result["auto_select"]["triggered"] is False
    assert called["value"] is False


@pytest.mark.parametrize("declared", [{"apply_selector": False}, ["apply_selector", None], "apply_selector", 1])
def test_selector_rejects_malformed_capabilities(declared) -> None:
    operations = SimpleNamespace(apply_server_to_selector=lambda: pytest.fail("unexpected selector change"))
    assert not selector_service._runtime_apply_selector_available({"capabilities": declared}, operations)
    assert selector_service._runtime_apply_selector_available({"capabilities": ["apply_selector"]}, operations)


@pytest.mark.parametrize("consumer", ["selector", "logical_topology", "provider"])
def test_runtime_consumers_do_not_bind_old_descriptor_to_replacement(monkeypatch, consumer) -> None:
    from dataclasses import replace
    from fwrouter_api.services import logical_topology, provider_managed, runtime_adapters

    monkeypatch.setattr(runtime_adapters, "_RUNTIME_ADAPTER_REGISTRY", [])
    calls = []

    def unexpected_factory(_adapter):
        pytest.fail("the old selection cannot acquire either implementation")

    def initial_resolver():
        calls.append("initial")
        register_runtime_adapter(replace(
            initial, resolver=lambda: {"ready": True, "source": {"kind": "new"}},
            operations_factory=unexpected_factory,
        ))
        return {"ready": True, "source": {"kind": "old"}}

    initial = RuntimeAdapterRegistration(
        role=RUNTIME_ROLE_VPN_DATAPLANE, adapter_id="same-id",
        capabilities=frozenset({RUNTIME_CAPABILITY_HEALTH}), priority=1,
        replacement_targets=frozenset(), resolver=initial_resolver,
        operations_factory=unexpected_factory,
    )
    register_runtime_adapter(initial)
    if consumer == "selector":
        _, operations = selector_service._active_selector_runtime()
        assert operations is None
    elif consumer == "logical_topology":
        _, operations, _ = logical_topology._runtime_context()
        assert operations is None
    else:
        assert provider_managed._active_provider_runtime_incarnation() is None
    assert calls == ["initial"]


@pytest.mark.parametrize("case", [
    "foreign_job", "missing_job", "wrong_operation", "string_flag", "missing_flag",
    "changed_hash", "changed_runtime", "invalid_hash", "wrong_revision", "missing_proof",
])
def test_auto_rejects_unbound_generation_before_selector(monkeypatch, tmp_path, case):
    from fwrouter_api.services import mihomo_reconcile

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _install_synthetic_generation_owner(monkeypatch, tmp_path)
    _seed_server("srv-auto")
    _seed_global_auto_state("srv-auto")
    reconcile = mihomo_reconcile.reconcile_mihomo_runtime

    def invalid_generation(**kwargs):
        assert kwargs["job_id"] == "auto-request"
        result = reconcile(**kwargs)
        assert result["ok"] is True
        receipt = result["reentry_generation_fence"]
        assert receipt["unchanged_config"] is True
        if case == "foreign_job":
            result["job_id"] = receipt["job_id"] = "other-request"
        elif case == "missing_job":
            del result["job_id"], receipt["job_id"]
        elif case == "wrong_operation":
            receipt["operation_id"] = "other-operation"
        elif case == "string_flag":
            receipt["unchanged_config"] = "false"
        elif case == "missing_flag":
            del receipt["unchanged_config"]
            receipt["selection_revision"] += 1
        elif case == "changed_hash":
            receipt["active_config_hash"] = "a" * 64
        elif case == "changed_runtime":
            receipt["runtime_incarnation"] = "replacement"
        elif case == "invalid_hash":
            receipt.update(unchanged_config=False, active_config_hash="z" * 64)
            receipt["selection_revision"] += 1
        elif case == "wrong_revision":
            receipt["selection_revision"] += 1
        elif case == "missing_proof":
            receipt["publication_verified"] = False
        return result

    monkeypatch.setattr(mihomo_reconcile, "reconcile_mihomo_runtime", invalid_generation)
    monkeypatch.setattr(
        "fwrouter_api.adapters.mihomo.DEFAULT_MIHOMO_ADAPTER",
        SimpleNamespace(
            get_active_server_id=lambda: "srv-auto",
            apply_server_to_selector=lambda *_: pytest.fail("invalid confirmation reached selector"),
        ),
    )
    result = apply_global_auto_server(requested_by="pytest", job_id="auto-request")
    assert result["ok"] is False and result["error_code"] == "MIHOMO_RECONCILE_FAILED"
    assert result["apply_result"] is None and result["rolled_back"] is False
    routing = get_routing_global_state()
    assert routing["server_mode"] == "auto" and routing["apply_state"] == "pending"
    assert routing["active_auto_server_id"] == "srv-auto"


def test_auto_accepts_changed_generation_for_current_job(monkeypatch, tmp_path):
    import hashlib
    from fwrouter_api.services import mihomo_reconcile
    from fwrouter_api.services.vpn_auto_selection_state import advance_selection_revision, read_selection_revision

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _install_synthetic_generation_owner(monkeypatch, tmp_path)
    _seed_server("srv-auto")
    _seed_global_auto_state("srv-auto")
    switches = []

    def changed_generation(*, routing, job_id, verification_callback):
        assert job_id == "auto-change"
        with db_session() as connection:
            before = read_selection_revision(connection)
            after = advance_selection_revision(connection, expected_revision=before)
        assert after == before + 1
        config = tmp_path / "managed-mihomo.yaml"
        config.write_bytes(config.read_bytes() + b"# changed generation\n")
        operation = "test-auto-change"
        assert verification_callback(operation_id=operation, expected_selection_revision=after)["ok"]
        return {
            "ok": True, "operation_id": operation, "job_id": job_id,
            "reentry_generation_fence": {
                "schema": "mihomo-reentry-generation-fence/v1",
                "operation_id": operation, "job_id": job_id,
                "before_revision": before, "selection_revision": after,
                "runtime_incarnation": "synthetic-test-incarnation",
                "active_config_hash": hashlib.sha256(config.read_bytes()).hexdigest(),
                "native_proof_verified": True, "publication_verified": True, "unchanged_config": False,
            },
        }

    monkeypatch.setattr(mihomo_reconcile, "reconcile_mihomo_runtime", changed_generation)
    monkeypatch.setattr(
        "fwrouter_api.adapters.mihomo.DEFAULT_MIHOMO_ADAPTER",
        SimpleNamespace(
            get_active_server_id=lambda: "srv-auto",
            apply_server_to_selector=lambda selector, target: (
                switches.append((selector, target)) or SimpleNamespace(ok=True, to_dict=lambda: {"ok": True})
            ),
        ),
    )
    result = apply_global_auto_server(requested_by="pytest", job_id="auto-change")
    assert result["ok"] is True, result
    assert switches == [("vpn-global", "vpn-auto")]
    assert result["routing_after"]["apply_state"] == "clean"


@pytest.mark.parametrize("replacement", ["higher_priority", "same_name"])
@pytest.mark.parametrize("when", ["before_apply", "during_apply"])
def test_core_restore_rejects_changed_runtime_owner(monkeypatch, tmp_path: Path, replacement, when) -> None:
    from dataclasses import replace
    from fwrouter_api.services import runtime_adapters as registry, selector as selector_service

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_server("srv-1")
    _seed_server("srv-2")
    _seed_global_auto_state("srv-2")
    monkeypatch.setattr(registry, "_RUNTIME_ADAPTER_REGISTRY", [])
    calls = []
    state = {"target": "srv-1", "replaced": False}

    def change_owner():
        if state["replaced"]:
            return
        state["replaced"] = True
        registry.register_runtime_adapter(replace(
            registration, adapter_id="new" if replacement == "higher_priority" else "primary",
            priority=2 if replacement == "higher_priority" else 1,
        ))

    def health():
        if when == "before_apply":
            change_owner()
        return SimpleNamespace(details={"selectors": {
            "vpn_auto_now": state["target"], "vpn_auto_targets": ["srv-1", "srv-2"],
        }})

    def apply(_name, target):
        calls.append(target)
        state["target"] = target
        if when == "during_apply":
            change_owner()
        return SimpleNamespace(ok=True, to_dict=lambda: {"ok": True})

    operations = SimpleNamespace(health=health, apply_server_to_selector=apply)
    registration = registry.RuntimeAdapterRegistration(
        role=registry.RUNTIME_ROLE_VPN_DATAPLANE, adapter_id="primary", priority=1,
        capabilities=frozenset({"health", "apply_selector"}), replacement_targets=frozenset(),
        resolver=lambda: {"source": {"kind": "test"}},
        operations_factory=lambda _: operations,
    )
    registry.register_runtime_adapter(registration)
    result = selector_service.restore_core_vpn_auto_runtime_target("srv-2")
    assert result["ok"] is False
    if when == "before_apply":
        assert result["error_code"] == "VPN_RUNTIME_SELECTION_CHANGED"
        assert calls == []
    else:
        assert result["error_code"] == "VPN_AUTO_SELECTION_READBACK_UNCONFIRMED"
        assert calls == ["srv-2"]


def test_remove_last_auto_member_then_apply_fixed_and_restart(monkeypatch, tmp_path):
    from fwrouter_api.services import mihomo_config_status, xray_subscription_service
    from fwrouter_api.services.vpn_auto_selection_state import read_selection_fence

    proof = mihomo_config_status.mihomo_runtime_fixed_target_materialized
    client, applied = _prepare_fixed_completion(monkeypatch, tmp_path, after_removal=True)
    _seed_server("old-auto", global_list=False)
    _seed_global_auto_state("old-auto")
    with db_session() as connection:
        connection.execute(
            "UPDATE modules SET desired_state='enabled', lifecycle_mode='managed', "
            "runtime_state='running', apply_state='clean' WHERE module_name='vpn'"
        )
    stale = get_routing_global_state()
    with monkeypatch.context() as removal:
        removal.setattr(selector_service, "_runtime_health_or_error", lambda *a, **kw: (None, {}))
        removal.setattr("fwrouter_api.services.traffic.get_traffic_accounting_state", lambda: {})
        result = update_server_preferences("old-auto", vpn_auto=False, reconcile_mihomo=False)
    assert result["ok"] and result["changed"]
    assert result["auto_select"]["error_code"] == "VPN_AUTO_NO_ELIGIBLE_ALTERNATIVE"
    assert not _load_selector_candidates()

    response = client.post("/api/v2/routing/global/fixed-server", json={
        "server_id": "sub:fixed", "requested_by": "ui", "confirm_switch": True,
    })
    job_id = response.json()["data"]["job"]["job_id"]
    get_default_job_manager().wait_for_idle(timeout_seconds=3.0)
    job = get_job(job_id)
    assert job["status"] == "success", job
    target = "Fixed Display [ab12cd34]"
    assert applied == [("vpn-global", target)]
    route = get_routing_global_state(expire_ttl=False)
    assert route["server_mode"] == "fixed" and route["apply_state"] == "clean"
    assert route["desired_fixed_server_id"] == route["applied_fixed_server_id"] == "sub:fixed"
    with db_session() as connection:
        fence = read_selection_fence(connection)
    with monkeypatch.context() as delayed:
        writes = []
        delayed.setattr("fwrouter_api.services.runtime_adapters.DEFAULT_MIHOMO_ADAPTER", SimpleNamespace(
            health=lambda: SimpleNamespace(runtime_state="running", details={}),
            list_servers=lambda: [],
            apply_server_to_selector=lambda *args: writes.append(args),
        ))
        assert restore_mihomo_selector_state(routing=stale)["ok"] is False
        assert selector_service.restore_core_vpn_auto_runtime_target("old-auto")["error_code"] == (
            "VPN_AUTO_SELECTION_STALE_RESTORE"
        )
        assert writes == []

    # Discard the synthetic generation proof. Startup now uses the generated
    # groups, the production verifier and a fresh controller starting at REJECT.
    monkeypatch.setattr(mihomo_config_status, "mihomo_runtime_fixed_target_materialized", proof)
    _check_fixed_restart(monkeypatch, tmp_path, target, startup=True)
    with db_session() as connection:
        assert read_selection_fence(connection) == fence

    node = {"client_uuid": "demo", "client_email": "demo@example.invalid", "server_id": "virtual:xray:vpn-auto"}
    snapshot = {"identities": [("demo", "demo@example.invalid")],
                "published_snapshots": [{"nodes_json": json.dumps([node])}]}
    monkeypatch.setattr(xray_subscription_service, "collect_xray_runtime_bindings", lambda: [
        {**node, "selected_server_id": "vpn-global", "selected_server_source": "vpn_auto"},
    ])
    with db_session() as connection:
        connection.execute("UPDATE routing_global_state SET active_auto_server_id=NULL WHERE id=1")
    assert xray_subscription_service._verify_current_public_projection(snapshot)
    with db_session() as connection:
        connection.execute(
            "UPDATE routing_global_state SET active_auto_server_id='old-auto', "
            "fixed_server_until=datetime('now', '-1 minute') WHERE id=1"
        )
    assert not xray_subscription_service._verify_current_public_projection(snapshot)
