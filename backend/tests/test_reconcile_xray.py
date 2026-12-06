from __future__ import annotations

from types import SimpleNamespace

import pytest

from fwrouter_api.db.connection import db_session
from fwrouter_api.services.reconcile import XrayReconciler
from fwrouter_api.services import xray_runtime_state


def _seed_xray_subject(*, apply_state: str = "clean", runtime_state: str = "active") -> None:
    with db_session() as connection:
        connection.execute(
            """
            INSERT INTO subjects (
                subject_id, subject_type, subject_role, implementation_kind, stable_key,
                display_name, desired_mode, applied_mode, apply_state, runtime_state, is_active
            )
            VALUES ('xray:alice', 'explicit_external_client', 'vless_client', 'xray',
                    'xray:alice', 'Alice', 'vpn', 'vpn', ?, ?, 1)
            """,
            (apply_state, runtime_state),
        )
        connection.execute(
            """
            INSERT INTO subject_server_overrides (
                subject_id, selected_server_id, selected_until, apply_state
            )
            VALUES ('xray:alice', NULL, datetime('now', '+1 day'), ?)
            """,
            (apply_state,),
        )


def test_xray_pending_db_binding_applied_is_in_sync() -> None:
    _seed_xray_subject(apply_state="pending")
    reconciler = XrayReconciler(
        bindings_loader=lambda: {
            "bindings": [{"subject_id": "xray:alice", "status": "applied"}],
            "bindings_count": 1,
            "applied_count": 1,
        },
        projection_loader=lambda: {"xray": {}},
        health_loader=lambda: {"runtime_state": "running"},
    )

    result = reconciler.check()

    assert result.reconcile_state == "in_sync"
    assert result.reason == "runtime_confirmed"


def test_xray_active_client_missing_runtime_binding_is_drift() -> None:
    _seed_xray_subject()
    reconciler = XrayReconciler(
        bindings_loader=lambda: {"bindings": [], "bindings_count": 0, "applied_count": 0},
        projection_loader=lambda: {"xray": {}},
        health_loader=lambda: {"runtime_state": "running"},
    )

    result = reconciler.check()

    assert result.reconcile_state == "drift"
    assert result.reason == "binding_missing"
    assert result.details["missing_subject_ids"] == ["xray:alice"]


def test_xray_direct_mode_with_verified_mode_rule_is_not_missing_binding() -> None:
    _seed_xray_subject()
    reconciler = XrayReconciler(
        bindings_loader=lambda: {
            "bindings_version": 1,
            "bindings": [],
            "client_modes": [{"subject_id": "xray:alice", "desired_mode": "direct", "status": "applied"}],
            "bindings_count": 0,
            "applied_count": 0,
        },
        projection_loader=lambda: {"xray": {}},
        health_loader=lambda: {"runtime_state": "running"},
    )

    result = reconciler.check()

    assert result.reconcile_state == "in_sync"
    assert result.reason is None


def test_xray_runtime_unavailable_is_failed() -> None:
    _seed_xray_subject()
    reconciler = XrayReconciler(
        bindings_loader=lambda: {
            "bindings": [{"subject_id": "xray:alice", "status": "applied"}],
        },
        projection_loader=lambda: {"xray": {}},
        health_loader=lambda: {"runtime_state": "failed"},
    )

    result = reconciler.check()

    assert result.reconcile_state == "failed"
    assert result.reason == "runtime_unavailable"


def test_unconfigured_xray_does_not_probe_health_or_report_failure() -> None:
    calls = {"health": 0}

    def health():
        calls["health"] += 1
        return {"runtime_state": "failed"}

    reconciler = XrayReconciler(
        bindings_loader=lambda: {
            "bindings_version": 1,
            "bindings": [],
            "client_modes": [],
            "handoff_listeners": [],
            "bindings_count": 0,
            "applied_count": 0,
            "handoff_count": 0,
        },
        projection_loader=lambda: {"xray": {}},
        health_loader=health,
    )

    result = reconciler.check()

    assert result.reconcile_state == "unknown"
    assert result.reason == "not_configured"
    assert result.observed_state["runtime_state"] == "not_configured"
    assert result.observed_state["source"] == "configuration"
    assert calls["health"] == 0


@pytest.mark.parametrize(
    ("module", "subjects", "bindings"),
    [
        ({"desired_state": "disabled", "lifecycle_mode": "external"}, [], {"bindings_version": 1, "bindings": [], "handoff_listeners": [], "bindings_count": 0, "applied_count": 0, "handoff_count": 0}),
        (None, [{"implementation_kind": "xray", "is_active": False, "is_deleted": False}], {"bindings_version": 1, "bindings": [], "handoff_listeners": [], "bindings_count": 0, "applied_count": 0, "handoff_count": 0}),
        (None, [], {"bindings_version": 1, "bindings": [{"subject_id": "old", "status": "applied"}], "handoff_listeners": [], "bindings_count": 1, "applied_count": 1, "handoff_count": 0}),
        (None, [], {"bindings_version": 1, "bindings": [], "client_modes": [{"subject_id": "old", "status": "applied"}], "handoff_listeners": [], "bindings_count": 0, "applied_count": 0, "handoff_count": 0}),
        (None, [], {"bindings_version": 1, "bindings": [], "handoff_listeners": [{"port": 10001}], "bindings_count": 0, "applied_count": 0, "handoff_count": 1}),
        (None, [], {"bindings_version": 1, "error_code": "XRAY_BINDINGS_INVALID_JSON", "bindings": [], "handoff_listeners": [], "bindings_count": 0, "applied_count": 0, "handoff_count": 0}),
    ],
)
def test_residual_xray_intent_or_runtime_state_keeps_health_applicable(
    tmp_path, module, subjects, bindings,
) -> None:
    adapter = SimpleNamespace(config_path=tmp_path / "absent" / "config.json")

    assert not xray_runtime_state.xray_runtime_not_configured(
        module=module,
        subjects=subjects,
        bindings=bindings,
        adapter=adapter,
    )


def test_unconfigured_predicate_rejects_artifacts_and_unknown_binding_shape(tmp_path) -> None:
    adapter = SimpleNamespace(config_path=tmp_path / "xray" / "config.json")
    empty_bindings = {
        "bindings_version": 1,
        "bindings": [],
        "handoff_listeners": [],
        "bindings_count": 0,
        "applied_count": 0,
        "handoff_count": 0,
    }

    assert xray_runtime_state.xray_runtime_not_configured(
        module=None, subjects=[], bindings=empty_bindings, adapter=adapter,
    )
    adapter.config_path.parent.mkdir(parents=True)
    adapter.config_path.write_text("{}", encoding="utf-8")
    assert not xray_runtime_state.xray_runtime_not_configured(
        module=None, subjects=[], bindings=empty_bindings, adapter=adapter,
    )
    adapter.config_path.unlink()
    checkpoint = adapter.config_path.parent / ".generation" / "generation-checkpoint.json"
    checkpoint.parent.mkdir()
    checkpoint.write_text("{}", encoding="utf-8")
    assert not xray_runtime_state.xray_runtime_not_configured(
        module=None, subjects=[], bindings=empty_bindings, adapter=adapter,
    )
    checkpoint.unlink()
    assert not xray_runtime_state.xray_runtime_not_configured(
        module=None,
        subjects=[],
        bindings={"bindings_version": 1, "bindings": [], "handoff_listeners": [], "bindings_count": 0},
        adapter=adapter,
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"bindings_version": None},
        {"bindings_version": 2},
        {"bindings_version": True},
        {"unknown_resource": []},
        {"client_modes_count": 1},
        {"client_modes_count": False},
    ],
)
def test_unknown_or_nonempty_binding_contract_is_not_skipped(tmp_path, changes) -> None:
    adapter = SimpleNamespace(config_path=tmp_path / "absent" / "config.json")
    bindings = {
        "bindings_version": 1,
        "bindings": [],
        "handoff_listeners": [],
        "bindings_count": 0,
        "applied_count": 0,
        "handoff_count": 0,
    }
    bindings.update(changes)

    assert not xray_runtime_state.xray_runtime_not_configured(
        module=None, subjects=[], bindings=bindings, adapter=adapter,
    )


def test_missing_bindings_file_uses_supported_empty_state(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(
        xray_runtime_state,
        "_xray_bindings_path",
        lambda: tmp_path / "missing" / "fwrouter-bindings.json",
    )
    adapter = SimpleNamespace(config_path=tmp_path / "xray" / "config.json")
    bindings = xray_runtime_state._load_xray_bindings_state()

    assert xray_runtime_state.xray_runtime_not_configured(
        module=None,
        subjects=[],
        bindings=bindings,
        adapter=adapter,
    )


def test_unconfigured_predicate_checks_xray_subjects_beyond_snapshot_page(tmp_path) -> None:
    _seed_xray_subject()
    adapter = SimpleNamespace(config_path=tmp_path / "absent" / "config.json")
    bindings = {
        "bindings_version": 1,
        "bindings": [],
        "handoff_listeners": [],
        "bindings_count": 0,
        "applied_count": 0,
        "handoff_count": 0,
    }

    assert not xray_runtime_state.xray_runtime_not_configured(
        module=None,
        subjects=[],
        bindings=bindings,
        adapter=adapter,
    )


def test_unconfigured_predicate_keeps_persisted_pending_workflow_without_files(tmp_path) -> None:
    from fwrouter_api.services.xray_vpn_auto_pending import mark_xray_vpn_auto_pending

    adapter = SimpleNamespace(config_path=tmp_path / "absent" / "config.json")
    bindings = {
        "bindings_version": 1,
        "bindings": [],
        "handoff_listeners": [],
        "bindings_count": 0,
        "applied_count": 0,
        "handoff_count": 0,
    }
    with db_session() as connection:
        mark_xray_vpn_auto_pending(
            connection,
            trigger="pytest",
            workflow={"kind": "global_fixed_server", "phase": "reserved"},
        )

    assert not xray_runtime_state.xray_runtime_not_configured(
        module=None,
        subjects=[],
        bindings=bindings,
        adapter=adapter,
    )


def test_unconfigured_predicate_ignores_completed_pending_owner_record(tmp_path) -> None:
    from fwrouter_api.services.xray_vpn_auto_pending import (
        _complete_revision_in_connection,
        mark_xray_vpn_auto_pending,
    )

    adapter = SimpleNamespace(config_path=tmp_path / "absent" / "config.json")
    bindings = {
        "bindings_version": 1,
        "bindings": [],
        "handoff_listeners": [],
        "bindings_count": 0,
        "applied_count": 0,
        "handoff_count": 0,
    }
    with db_session() as connection:
        state = mark_xray_vpn_auto_pending(connection, trigger="pytest")
        assert _complete_revision_in_connection(connection, state["revision"])

    assert xray_runtime_state.xray_runtime_not_configured(
        module=None,
        subjects=[],
        bindings=bindings,
        adapter=adapter,
    )


@pytest.mark.parametrize(
    "value_json",
    [
        "not-json",
        "[]",
        '{"pending": true, "status": "applied", "revision": 1, "applied_revision": 1}',
        '{"pending": false, "status": "applied", "revision": 1}',
        '{"pending": false, "status": "applied", "revision": 1, "applied_revision": 0}',
        '{"pending": false, "status": "applied", "revision": true, "applied_revision": 1}',
        '{"pending": false, "status": "applied", "revision": 1, "applied_revision": 1, "workflow": {}}',
    ],
)
def test_unconfigured_predicate_fails_closed_for_ambiguous_pending_record(tmp_path, value_json) -> None:
    adapter = SimpleNamespace(config_path=tmp_path / "absent" / "config.json")
    bindings = {
        "bindings_version": 1,
        "bindings": [],
        "handoff_listeners": [],
        "bindings_count": 0,
        "applied_count": 0,
        "handoff_count": 0,
    }
    with db_session() as connection:
        connection.execute(
            "INSERT INTO settings (key, value_json, updated_at) VALUES (?, ?, CURRENT_TIMESTAMP)",
            ("xray.vpn_auto_pending", value_json),
        )

    assert not xray_runtime_state.xray_runtime_not_configured(
        module=None,
        subjects=[],
        bindings=bindings,
        adapter=adapter,
    )
