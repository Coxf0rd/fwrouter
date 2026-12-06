from __future__ import annotations

from fwrouter_api.db.connection import db_session
from fwrouter_api.services.reconcile import VpnReconciler


def _seed_vpn_intent() -> None:
    with db_session() as connection:
        connection.execute(
            """
            INSERT INTO servers (server_id, server_name, inventory_state)
            VALUES ('server-1', 'Server 1', 'active')
            """
        )
        connection.execute(
            """
            INSERT INTO routing_global_state (
                id, desired_mode, applied_mode, selective_default, server_mode,
                active_auto_server_id, apply_state
            )
            VALUES (1, 'vpn', 'vpn', 'direct', 'auto', 'server-1', 'clean')
            """
        )


def test_vpn_enabled_runtime_active_is_in_sync() -> None:
    _seed_vpn_intent()
    reconciler = VpnReconciler(
        health_loader=lambda: {"runtime_state": "running", "active_server_id": "server-1"},
        projection_loader=lambda: {"vpn": {}},
    )

    result = reconciler.check()

    assert result.reconcile_state == "in_sync"


def test_vpn_enabled_runtime_missing_is_drift() -> None:
    _seed_vpn_intent()
    reconciler = VpnReconciler(
        health_loader=lambda: {"runtime_state": "stopped", "active_server_id": None},
        projection_loader=lambda: {"vpn": {}},
    )

    result = reconciler.check()

    assert result.reconcile_state == "drift"
    assert result.reason == "adapter_unavailable"


def test_vpn_runtime_selector_target_is_normalized_before_comparison(monkeypatch) -> None:
    _seed_vpn_intent()
    monkeypatch.setattr(
        "fwrouter_api.services.reconcile._server_id_for_runtime_target",
        lambda target: "server-1" if target == "selector-group-member-name" else target,
    )
    reconciler = VpnReconciler(
        health_loader=lambda: {
            "runtime_state": "running",
            "active_server_id": "selector-group-member-name",
        },
        projection_loader=lambda: {"vpn": {}},
    )

    assert reconciler.check().reconcile_state == "in_sync"


def test_vpn_genuine_canonical_server_mismatch_still_drifts(monkeypatch) -> None:
    _seed_vpn_intent()
    monkeypatch.setattr(
        "fwrouter_api.services.reconcile._server_id_for_runtime_target",
        lambda target: target,
    )
    reconciler = VpnReconciler(
        health_loader=lambda: {"runtime_state": "running", "active_server_id": "server-2"},
        projection_loader=lambda: {"vpn": {}},
    )

    result = reconciler.check()

    assert result.reconcile_state == "drift"
    assert result.reason == "selected_server_mismatch"


def _register_custom_health_adapter(monkeypatch, health):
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
    operations = type("CustomHealthOperations", (), {"health": staticmethod(health)})()
    register_runtime_adapter(
        RuntimeAdapterRegistration(
            role=RUNTIME_ROLE_VPN_DATAPLANE,
            adapter_id="custom-reconcile-health",
            capabilities=frozenset({RUNTIME_CAPABILITY_HEALTH}),
            priority=200,
            replacement_targets=frozenset({"mihomo"}),
            resolver=lambda: {
                "role": RUNTIME_ROLE_VPN_DATAPLANE,
                "adapter_id": "custom-reconcile-health",
                "lifecycle_mode": "external",
                "ready": True,
                "source": {},
            },
            operations_factory=lambda _descriptor: operations,
        )
    )


def test_custom_actual_selector_target_is_compared_without_mihomo_normalization(monkeypatch) -> None:
    from types import SimpleNamespace

    from fwrouter_api.services.state_snapshot import StateSnapshot

    _seed_vpn_intent()
    _register_custom_health_adapter(
        monkeypatch,
        lambda: SimpleNamespace(runtime_state="running", active_server_id="custom-target-2"),
    )
    monkeypatch.setattr(
        "fwrouter_api.services.reconcile._server_id_for_runtime_target",
        lambda _target: (_ for _ in ()).throw(AssertionError("custom ID must not use Mihomo normalization")),
    )

    result = VpnReconciler(snapshot=StateSnapshot(), projection_loader=lambda: {"vpn": {}}).check()

    assert result.reconcile_state == "drift"
    assert result.reason == "selected_server_mismatch"
    assert result.observed_state["active_server_id"] == "custom-target-2"


def test_custom_running_health_without_selector_readback_remains_unknown(monkeypatch) -> None:
    from types import SimpleNamespace

    from fwrouter_api.services.state_snapshot import StateSnapshot

    _seed_vpn_intent()
    _register_custom_health_adapter(monkeypatch, lambda: SimpleNamespace(runtime_state="running"))

    result = VpnReconciler(snapshot=StateSnapshot(), projection_loader=lambda: {"vpn": {}}).check()

    assert result.reconcile_state == "unknown"
    assert result.reason == "runtime_selector_unverified"
    assert result.observed_state["runtime_state"] == "running"
    assert result.observed_state["active_server_id"] is None


def test_custom_health_failure_remains_failed(monkeypatch) -> None:
    from types import SimpleNamespace

    from fwrouter_api.services.state_snapshot import StateSnapshot

    _seed_vpn_intent()
    _register_custom_health_adapter(
        monkeypatch,
        lambda: SimpleNamespace(runtime_state="failed", message="private endpoint"),
    )

    result = VpnReconciler(snapshot=StateSnapshot(), projection_loader=lambda: {"vpn": {}}).check()

    assert result.reconcile_state == "failed"
    assert result.reason == "RUNTIME_HEALTH_FAILED"


def test_stale_managed_module_error_does_not_fail_selected_custom_runtime(monkeypatch) -> None:
    from types import SimpleNamespace

    from fwrouter_api.db.connection import db_session
    from fwrouter_api.services.state_snapshot import StateSnapshot

    _seed_vpn_intent()
    with db_session() as connection:
        connection.execute(
            """INSERT INTO modules (module_name, desired_state, lifecycle_mode, runtime_state, apply_state, error_code)
               VALUES ('vpn', 'enabled', 'managed', 'failed', 'failed', 'MIHOMO_OLD_FAILURE')
               ON CONFLICT(module_name) DO UPDATE SET runtime_state='failed', apply_state='failed', error_code='MIHOMO_OLD_FAILURE'"""
        )
    _register_custom_health_adapter(
        monkeypatch,
        lambda: SimpleNamespace(runtime_state="running", active_server_id="server-1"),
    )

    result = VpnReconciler(snapshot=StateSnapshot(), projection_loader=lambda: {"vpn": {}}).check()

    assert result.reconcile_state == "in_sync"
    assert result.reason is None


def test_unconfigured_vpn_without_routing_row_is_unknown_not_in_sync(monkeypatch) -> None:
    from fwrouter_api.db.connection import db_session

    with db_session() as connection:
        connection.execute("DELETE FROM modules WHERE module_name IN ('vpn', 'xray')")
    calls = {"health": 0}

    def forbidden_health():
        calls["health"] += 1
        raise AssertionError("unconfigured VPN must not be probed")

    reconciler = VpnReconciler(health_loader=forbidden_health, projection_loader=lambda: {"vpn": {}})

    result = reconciler.check()

    assert calls["health"] == 0
    assert result.reconcile_state == "unknown"
    assert result.reason == "not_configured"
    assert result.observed_state["runtime_state"] == "not_configured"
    assert result.intent_state["desired_mode"] is None
    assert result.intent_state["source"] == "configuration"
    assert result.intent_state["desired_mode"] is None
    assert result.intent_state["source"] == "configuration"


def test_scoped_vpn_under_direct_requires_live_adapter_and_unknown_is_not_healthy(monkeypatch) -> None:
    from fwrouter_api.db.connection import db_session

    with db_session() as connection:
        connection.execute(
            """INSERT INTO routing_global_state (
                id, desired_mode, applied_mode, selective_default, server_mode, apply_state
            ) VALUES (1, 'direct', 'direct', 'direct', 'auto', 'clean')
            ON CONFLICT(id) DO UPDATE SET desired_mode='direct', applied_mode='direct',
                selective_default='direct', apply_state='clean'"""
        )
        connection.execute(
            """INSERT INTO subjects (
                subject_id, subject_type, subject_role, implementation_kind, stable_key, display_name, desired_mode,
                applied_mode, apply_state, is_active, is_deleted
            ) VALUES ('vpn-subject', 'lan', 'lan_client', 'lan', 'vpn-subject', 'VPN subject', 'vpn', 'vpn', 'clean', 1, 0)"""
        )

    for runtime_state, expected in (
        ("stopped", "drift"),
        ("unknown", "unknown"),
        ("not_configured", "unknown"),
    ):
        reconciler = VpnReconciler(
            health_loader=lambda state=runtime_state: {"runtime_state": state},
            projection_loader=lambda: {"vpn": {}},
        )
        result = reconciler.check()
        assert result.reconcile_state == expected
        assert result.reason == ("adapter_unavailable" if expected == "drift" else "runtime_unverified")


def test_scoped_vpn_under_direct_running_adapter_is_checked(monkeypatch) -> None:
    from fwrouter_api.db.connection import db_session

    with db_session() as connection:
        connection.execute(
            """INSERT INTO routing_global_state (
                id, desired_mode, applied_mode, selective_default, server_mode, apply_state
            ) VALUES (1, 'direct', 'direct', 'direct', 'auto', 'clean')
            ON CONFLICT(id) DO UPDATE SET desired_mode='direct', applied_mode='direct',
                selective_default='direct', apply_state='clean'"""
        )
        connection.execute(
            """INSERT INTO subjects (
                subject_id, subject_type, subject_role, implementation_kind, stable_key, display_name, desired_mode,
                applied_mode, apply_state, is_active, is_deleted
            ) VALUES ('vpn-subject', 'lan', 'lan_client', 'lan', 'vpn-subject', 'VPN subject', 'vpn', 'vpn', 'clean', 1, 0)"""
        )

    result = VpnReconciler(
        health_loader=lambda: {"runtime_state": "running", "active_server_id": "server-1"},
        projection_loader=lambda: {"vpn": {}},
    ).check()

    assert result.reconcile_state == "in_sync"


def test_configured_vpn_unknown_readback_is_not_reported_in_sync() -> None:
    from fwrouter_api.db.connection import db_session

    with db_session() as connection:
        connection.execute(
            """INSERT INTO modules (module_name, desired_state, lifecycle_mode, runtime_state, apply_state)
               VALUES ('vpn', 'disabled', 'managed', 'stopped', 'clean')
               ON CONFLICT(module_name) DO UPDATE SET desired_state='disabled',
                   lifecycle_mode='managed', runtime_state='stopped', apply_state='clean'"""
        )

    result = VpnReconciler(
        health_loader=lambda: {"runtime_state": "unknown", "active_server_id": None},
        projection_loader=lambda: {"vpn": {}},
    ).check()

    assert result.reconcile_state == "unknown"
    assert result.reason == "runtime_unverified"
    from fwrouter_api.services.reconcile import _summarize

    assert _summarize([result])["healthy"] == 0
