from __future__ import annotations

from contextlib import contextmanager
import hashlib
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest
from _test_support import configure_test_state_dir as _configure_env

from fwrouter_api.core.config import get_settings
from fwrouter_api.db.connection import db_session, initialize_database
from fwrouter_api.db.connection import get_db_path
from fwrouter_api.services import bootstrap
from fwrouter_api.services.bootstrap import (
    _has_completed_staged_xray_publication,
    _run_startup_apply_reconcile_steps,
    _run_startup_live_recovery_steps,
    bootstrap_backend,
    recover_startup_live_routing_from_persisted_mode,
    recover_startup_mihomo_selector,
    recover_startup_routing_to_direct,
    recover_startup_scoped_subject_routing,
    recover_startup_xray_subscription_profiles,
)
from fwrouter_api.services.servers import ensure_routing_global_state
from fwrouter_api.services.subjects import get_subject, list_subjects
from fwrouter_api.services import system_subjects
from fwrouter_api.services.system_subjects import ensure_builtin_system_subjects


def _enable_isolated_intended_mode_recovery(monkeypatch) -> None:
    """Enable only the recovery under test while stubbing unrelated startup actions."""
    monkeypatch.setenv("FWROUTER_STARTUP_RECOVERY_ENABLED", "true")
    get_settings.cache_clear()
    monkeypatch.setattr(
        "fwrouter_api.services.bootstrap.recover_startup_scoped_subject_routing",
        lambda: {"reapply_required": False, "reapplied": False},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.bootstrap.recover_startup_xray_subscription_profiles",
        lambda: {"ok": True, "skipped": True},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.bootstrap._run_startup_dnsmasq_reconcile_step",
        lambda: {"ok": True, "skipped": True},
    )


def _stub_bootstrap_recovery(monkeypatch) -> None:
    monkeypatch.setattr(
        "fwrouter_api.services.bootstrap.recover_startup_live_routing_from_persisted_mode",
        lambda: {"recovery_required": False, "recovered": False},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.bootstrap.recover_startup_mihomo_selector",
        lambda: {"restored": False},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.bootstrap.recover_startup_intended_routing",
        lambda: {"reapply_required": False, "reapplied": False},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.bootstrap.recover_startup_scoped_subject_routing",
        lambda: {"reapply_required": False, "reapplied": False},
    )


def test_startup_apply_reconcile_skips_all_steps_when_disabled(monkeypatch) -> None:
    def unexpected(*_args, **_kwargs):
        pytest.fail("disabled startup recovery must not invoke apply or reconcile actions")

    monkeypatch.setattr(bootstrap, "recover_startup_intended_routing", unexpected)
    monkeypatch.setattr(bootstrap, "recover_startup_scoped_subject_routing", unexpected)
    monkeypatch.setattr(bootstrap, "recover_startup_xray_subscription_profiles", unexpected)
    monkeypatch.setattr(bootstrap, "recover_startup_live_routing_from_persisted_mode", unexpected)
    monkeypatch.setattr(bootstrap, "recover_startup_mihomo_selector", unexpected)
    monkeypatch.setattr(bootstrap, "_run_startup_dnsmasq_reconcile_step", unexpected)

    live_result = _run_startup_live_recovery_steps(enabled=False)
    result = _run_startup_apply_reconcile_steps(enabled=False)

    skipped = {"skipped": True, "reason": "startup_recovery_disabled"}
    assert live_result == {
        "scope": "bounded_startup_live_recovery",
        "live_routing": skipped,
        "selector": skipped,
    }
    assert result == {
        "scope": "startup_apply_reconcile",
        "intended_routing": skipped,
        "scoped_subject_routing": skipped,
        "xray_subscription_profiles": skipped,
        "dnsmasq_reconcile": skipped,
    }


def test_startup_apply_reconcile_preserves_enabled_step_results(monkeypatch) -> None:
    calls: list[str] = []
    expected = {
        "intended_routing": {"reapplied": True},
        "scoped_subject_routing": {"reapplied": False},
        "xray_subscription_profiles": {"ok": True, "status": "success"},
        "dnsmasq_reconcile": {"ok": False, "error_code": "DNS_TEST_FAILURE"},
    }

    def action(name: str):
        def run():
            calls.append(name)
            return expected[name]

        return run

    monkeypatch.setattr(
        bootstrap, "recover_startup_intended_routing", action("intended_routing")
    )
    monkeypatch.setattr(
        bootstrap,
        "recover_startup_scoped_subject_routing",
        action("scoped_subject_routing"),
    )
    monkeypatch.setattr(
        bootstrap,
        "recover_startup_xray_subscription_profiles",
        action("xray_subscription_profiles"),
    )
    monkeypatch.setattr(
        bootstrap, "_run_startup_dnsmasq_reconcile_step", action("dnsmasq_reconcile")
    )

    result = _run_startup_apply_reconcile_steps(enabled=True)

    assert calls == list(expected)
    assert result == {"scope": "startup_apply_reconcile", **expected}


def test_bootstrap_normalizes_legacy_tailscale_subjects(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    _stub_bootstrap_recovery(monkeypatch)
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
            VALUES ('server-1', 'server-1', 'pytest', 'active')
            """
        )
        connection.execute(
            """
            INSERT INTO subjects (
                subject_id,
                subject_type,
                stable_key,
                display_name,
                desired_mode,
                runtime_state,
                is_active
            )
            VALUES ('legacy-ts-1', 'tailscale', 'legacy-ts-1', 'legacy-ts-1', 'global', 'active', 1)
            """
        )

    result = bootstrap_backend()
    subject = get_subject("legacy-ts-1")

    assert result["subject_taxonomy"]["normalized_external_network_client_count"] == 1
    assert subject is not None
    assert subject["subject_type"] == "external_network_client"
    assert subject["stored_subject_type"] == "external_network_client"
    assert subject["implementation_kind"] == "tailscale"


def test_conflicting_tailscale_aliases_are_never_promoted_or_replayed(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    with db_session() as connection:
        connection.executemany(
            """INSERT INTO subjects (
                   subject_id, subject_type, subject_role, implementation_kind, stable_key, display_name,
                   desired_mode, applied_mode, apply_state, runtime_state, is_active
               ) VALUES (?, ?, ?, ?, ?, 'TS', 'vpn', 'direct', 'pending', 'active', 1)""",
            [
                ("ts1", "tailscale", "unknown", "unknown", "shared"),
                ("ts2", "tailscale_node", "unknown", "unknown", "shared"),
                ("ts3", "tailscale", "unknown", "other", "custom"),
                ("ts4", "tailscale_node", "lan_client", "tailscale", "role"),
                ("ts5", "tailscale", "unknown", "unknown", "reserved"),
                ("owner", "external_network_client", "external_network_source", "other", "reserved"),
            ],
        )
    for _ in range(2):
        assert bootstrap._read_persisted_scoped_routing_subjects() == []
        report = bootstrap.normalize_subject_taxonomy()
        assert report["conflicting_tailscale_subjects_count"] == 5
        assert report["normalized_external_network_client_count"] == 0


def test_legacy_xray_normalization_preserves_intent_and_rejects_conflicts(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    with db_session() as connection:
        connection.executemany(
            """INSERT INTO subjects (
                subject_id, subject_type, subject_role, implementation_kind, stable_key,
                display_name, desired_mode, applied_mode, apply_state, runtime_state,
                is_active, is_deleted, metadata_json
            ) VALUES (?, ?, ?, ?, ?, ?, 'vpn', 'disabled', 'pending', 'inactive', 0, 0, ?)""",
            [
                ("legacy", "xray", "unknown", "unknown", "legacy", "Legacy", '{"detail":{"email":"a"}}'),
                ("custom", "xray", "vless_client", "custom", "custom", "Custom", "{}"),
                ("wrong-role", "xray", "lan_client", "xray", "wrong-role", "Wrong role", "{}"),
                ("collision", "xray", "vless_client", "xray", "same", "Collision", "{}"),
                ("canonical", "explicit_external_client", "vless_client", "xray", "same", "Canonical", "{}"),
                ("other", "tailscale", "external_network_source", "tailscale", "other", "Other", "{}"),
            ],
        )
        connection.execute(
            """INSERT INTO subject_user_overrides (subject_id, override_mode, override_until, created_by)
               VALUES ('legacy', 'direct', '2999-01-01', 'test')"""
        )
    first = bootstrap.normalize_subject_taxonomy()
    assert first["normalized_explicit_external_client_count"] == 1
    assert first["conflicting_xray_subjects_count"] == 1
    with db_session() as connection:
        row = connection.execute(
            """SELECT subject_type, subject_role, implementation_kind, desired_mode, applied_mode,
                      apply_state, runtime_state, is_active, is_deleted, metadata_json
               FROM subjects WHERE subject_id = 'legacy'"""
        ).fetchone()
        assert tuple(row) == (
            "explicit_external_client", "vless_client", "xray", "vpn", "disabled",
            "pending", "inactive", 0, 0, '{"detail":{"email":"a"}}',
        )
        assert tuple(connection.execute(
            "SELECT override_mode, override_until, created_by FROM subject_user_overrides WHERE subject_id = 'legacy'"
        ).fetchone()) == ("direct", "2999-01-01", "test")
        untouched = dict(connection.execute(
            "SELECT subject_id, subject_type FROM subjects WHERE subject_id IN ('custom', 'wrong-role', 'collision')"
        ).fetchall())
        assert untouched == {"custom": "xray", "wrong-role": "xray", "collision": "xray"}
    second = bootstrap.normalize_subject_taxonomy()
    assert second["normalized_explicit_external_client_count"] == 0
    assert second["conflicting_xray_subjects_count"] == 1


def test_bootstrap_preserves_builtin_timestamps_when_rows_are_already_canonical(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    _stub_bootstrap_recovery(monkeypatch)
    initialize_database()

    first_bootstrap = bootstrap_backend()
    assert first_bootstrap["database_schema"]["ok"] is True

    sentinel = "2001-02-03 04:05:06"
    with db_session() as connection:
        connection.execute(
            """
            UPDATE subjects SET updated_at = ?
            WHERE subject_id IN ('fwrouter:global', 'host:ssh')
            """,
            (sentinel,),
        )
        connection.execute("UPDATE subject_fwrouter SET updated_at = ?", (sentinel,))
        connection.execute("UPDATE subject_host SET updated_at = ?", (sentinel,))
        connection.execute(
            "INSERT INTO subject_server_overrides (subject_id, selected_server_id) "
            "VALUES ('fwrouter:global', NULL)"
        )
        before_subjects = [
            dict(row)
            for row in connection.execute(
                """
                SELECT subject_id, subject_role, implementation_kind, desired_mode,
                       applied_mode, apply_state, updated_at
                FROM subjects
                WHERE subject_id IN ('fwrouter:global', 'host:ssh')
                ORDER BY subject_id
                """
            ).fetchall()
        ]
        before_details = {
            "subject_fwrouter": dict(
                connection.execute("SELECT * FROM subject_fwrouter").fetchone()
            ),
            "subject_host": dict(connection.execute("SELECT * FROM subject_host").fetchone()),
        }

    second_bootstrap = bootstrap_backend()
    assert second_bootstrap["database_schema"]["ok"] is True

    with db_session() as connection:
        after_subjects = [
            dict(row)
            for row in connection.execute(
                """
                SELECT subject_id, subject_role, implementation_kind, desired_mode,
                       applied_mode, apply_state, updated_at
                FROM subjects
                WHERE subject_id IN ('fwrouter:global', 'host:ssh')
                ORDER BY subject_id
                """
            ).fetchall()
        ]
        after_details = {
            "subject_fwrouter": dict(
                connection.execute("SELECT * FROM subject_fwrouter").fetchone()
            ),
            "subject_host": dict(connection.execute("SELECT * FROM subject_host").fetchone()),
        }
        remaining_overrides = connection.execute(
            "SELECT COUNT(*) FROM subject_server_overrides WHERE subject_id = 'fwrouter:global'"
        ).fetchone()[0]

    assert after_subjects == before_subjects
    assert after_details == before_details
    assert remaining_overrides == 0


    row_changes: list[int] = []
    original_db_session = system_subjects.db_session

    @contextmanager
    def tracked_db_session():
        with original_db_session() as connection:
            before_changes = connection.total_changes
            yield connection
            row_changes.append(connection.total_changes - before_changes)

    monkeypatch.setattr(system_subjects, "db_session", tracked_db_session)
    ensure_builtin_system_subjects()
    assert row_changes == [0]
    monkeypatch.setattr(system_subjects, "db_session", original_db_session)

    with db_session() as connection:
        connection.execute(
            """
            UPDATE subjects
            SET subject_role = 'unknown', implementation_kind = 'unknown',
                desired_mode = 'vpn', applied_mode = 'selective', apply_state = 'pending',
                updated_at = ?
            WHERE subject_id = 'fwrouter:global'
            """,
            (sentinel,),
        )
        connection.execute(
            """
            UPDATE subjects
            SET is_deleted = 1, is_active = 0, runtime_state = 'stopped',
                deleted_at = ?, updated_at = ?
            WHERE subject_id = 'host:ssh'
            """,
            (sentinel, sentinel),
        )
        connection.execute(
            "UPDATE subject_fwrouter SET source_json = NULL, updated_at = ?",
            (sentinel,),
        )
        connection.execute(
            "UPDATE subject_host SET systemd_unit = NULL, updated_at = ?",
            (sentinel,),
        )

    ensure_builtin_system_subjects()

    with db_session() as connection:
        global_subject = connection.execute(
            """
            SELECT subject_role, implementation_kind, desired_mode, applied_mode,
                   apply_state, updated_at
            FROM subjects WHERE subject_id = 'fwrouter:global'
            """
        ).fetchone()
        host_subject = connection.execute(
            """
            SELECT is_deleted, is_active, runtime_state, deleted_at, updated_at
            FROM subjects WHERE subject_id = 'host:ssh'
            """
        ).fetchone()
        fwrouter_detail = connection.execute(
            """
            SELECT source_json, updated_at FROM subject_fwrouter
            WHERE subject_id = 'fwrouter:global'
            """
        ).fetchone()
        host_detail = connection.execute(
            "SELECT systemd_unit, updated_at FROM subject_host WHERE subject_id = 'host:ssh'"
        ).fetchone()

    assert {
        key: global_subject[key]
        for key in (
            "subject_role", "implementation_kind", "desired_mode", "applied_mode", "apply_state",
        )
    } == {
        "subject_role": "router_core",
        "implementation_kind": "fwrouter",
        "desired_mode": "direct",
        "applied_mode": "selective",
        "apply_state": "pending",
    }
    assert global_subject["updated_at"] != sentinel
    assert {
        key: host_subject[key]
        for key in ("is_deleted", "is_active", "runtime_state", "deleted_at")
    } == {
        "is_deleted": 0,
        "is_active": 1,
        "runtime_state": "running",
        "deleted_at": None,
    }
    assert host_subject["updated_at"] != sentinel
    assert {"source_json": fwrouter_detail["source_json"]} == {
        "source_json": '{"source": "system_subjects"}',
    }
    assert fwrouter_detail["updated_at"] != sentinel
    assert {"systemd_unit": host_detail["systemd_unit"]} == {
        "systemd_unit": "ssh.service",
    }
    assert host_detail["updated_at"] != sentinel


@pytest.mark.no_database_autoinit
def test_bootstrap_does_not_mutate_or_run_recovery_for_integrity_invalid_database(
    monkeypatch, tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    path = get_db_path()
    assert initialize_database()["ok"] is True
    with sqlite3.connect(path) as connection:
        connection.execute("PRAGMA foreign_keys=OFF")
        connection.execute(
            "INSERT INTO jobs(job_id, job_type, status, input_json) "
            "VALUES ('pending-before-bootstrap', 'test', 'running', '{}')"
        )
        connection.execute(
            "INSERT INTO subscription_profile_snapshots(token, nodes_json) "
            "VALUES ('missing-client', '[]')"
        )
        connection.commit()
    before = hashlib.sha256(path.read_bytes()).hexdigest()

    def unexpected(*_args, **_kwargs):
        pytest.fail("bootstrap must stop before DB cleanup or recovery after failed admission")

    monkeypatch.setattr("fwrouter_api.services.bootstrap.cleanup_stale_running_jobs", unexpected)
    monkeypatch.setattr("fwrouter_api.services.bootstrap.normalize_subject_taxonomy", unexpected)
    monkeypatch.setattr("fwrouter_api.services.bootstrap.ensure_builtin_system_subjects", unexpected)
    monkeypatch.setattr("fwrouter_api.services.bootstrap._run_startup_live_recovery_steps", unexpected)
    monkeypatch.setattr("fwrouter_api.services.bootstrap._run_startup_apply_reconcile_steps", unexpected)
    monkeypatch.setattr("fwrouter_api.services.bootstrap._run_startup_dnsmasq_reconcile_step", unexpected)

    result = bootstrap_backend()

    assert result["database_schema"]["ok"] is False
    assert result["stale_jobs_cleaned"] == 0
    assert result["startup_live_recovery"]["live_routing"]["reason"] == "database_schema_unavailable"
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before
    with sqlite3.connect(path) as connection:
        assert connection.execute(
            "SELECT status FROM jobs WHERE job_id='pending-before-bootstrap'"
        ).fetchone() == ("running",)


@pytest.mark.no_database_autoinit
def test_api_startup_aborts_before_handlers_or_schedulers_when_database_admission_fails(
    monkeypatch, tmp_path: Path,
) -> None:
    from fastapi.testclient import TestClient
    from fwrouter_api.main import create_app

    _configure_env(monkeypatch, tmp_path)
    path = get_db_path()
    assert initialize_database()["ok"] is True
    with sqlite3.connect(path) as connection:
        connection.execute("PRAGMA foreign_keys=OFF")
        connection.execute(
            "INSERT INTO subscription_profile_snapshots(token, nodes_json) "
            "VALUES ('missing-client', '[]')"
        )
        connection.commit()
    before = hashlib.sha256(path.read_bytes()).hexdigest()

    def unexpected(*_args, **_kwargs):
        pytest.fail("API startup must abort before post-admission hooks")

    from fwrouter_api import main as main_module
    for name in (
        "scrub_jsonl_files", "register_extended_handlers", "start_maintenance_scheduler",
        "start_member_probe_scheduler", "start_active_observation_scheduler",
        "start_subject_inventory_scheduler", "start_external_collector_scheduler",
        "start_runtime_convergence_scheduler", "start_watchdog_scheduler",
    ):
        monkeypatch.setattr(main_module, name, unexpected)

    with pytest.raises(RuntimeError, match="FWROUTER_DATABASE_ADMISSION_FAILED"):
        with TestClient(create_app(enable_startup_tasks=True)):
            pytest.fail("startup must not enter application lifespan")

    assert hashlib.sha256(path.read_bytes()).hexdigest() == before


def test_list_subjects_accepts_tailscale_alias_filter(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    _stub_bootstrap_recovery(monkeypatch)
    initialize_database()

    with db_session() as connection:
        connection.execute(
            """
            INSERT INTO subjects (
                subject_id,
                subject_type,
                stable_key,
                display_name,
                desired_mode,
                runtime_state,
                is_active
            )
            VALUES ('ts-node-2', 'tailscale_node', 'ts-node-2', 'ts-node-2', 'global', 'active', 1)
            """
        )

    subjects = list_subjects(subject_type="tailscale")

    assert len(subjects) == 1
    assert subjects[0]["subject_type"] == "external_network_client"


def test_bootstrap_reapplies_intended_non_direct_mode_when_live_drifts(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    _enable_isolated_intended_mode_recovery(monkeypatch)
    monkeypatch.setattr(
        "fwrouter_api.services.bootstrap.recover_startup_live_routing_from_persisted_mode",
        lambda: {"recovery_required": False, "recovered": False},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.bootstrap.recover_startup_mihomo_selector",
        lambda: {"restored": True},
    )
    initialize_database()
    ensure_routing_global_state()

    with db_session() as connection:
        connection.execute(
            """
            UPDATE routing_global_state
            SET desired_mode = 'selective',
                applied_mode = 'selective',
                selective_default = 'direct',
                apply_state = 'failed',
                error_code = 'SELECTIVE_ENFORCEMENT_NOT_READY',
                error_message = 'not ready',
                updated_at = CURRENT_TIMESTAMP
            """
        )

    monkeypatch.setattr(
        "fwrouter_api.services.bootstrap.probe_live_global_mode",
        lambda: {"ok": True, "table_exists": True, "mode": "direct", "selective_default": "direct"},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.bootstrap._wait_for_startup_vpn_dataplane_ready",
        lambda *, mode: {"ready": True, "reason": "pytest_ready", "mode": mode},
    )
    applied: list[tuple[str, str]] = []
    monkeypatch.setattr(
        "fwrouter_api.services.apply_orchestrator.apply_global_mode_immediately",
        lambda mode, requested_by="api", *, startup_routing: applied.append((mode, requested_by)) or {"ok": True, "mode": mode},
    )
    logs: list[dict] = []
    monkeypatch.setattr(bootstrap, "write_technical_log", lambda **kwargs: logs.append(kwargs))

    result = bootstrap_backend()

    assert applied == [("selective", "startup-intended-recovery")]
    recovery = result["startup_intended_routing_recovery"]
    assert recovery["reapply_required"] is True
    assert recovery["reapplied"] is True
    assert recovery["intended_mode"] == "selective"
    assert logs[0]["event_type"] == "startup_intended_routing_reapplied"
    assert logs[0]["level"] == "info"


def test_recover_startup_intended_routing_logs_failed_apply_as_warning(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    ensure_routing_global_state()
    with db_session() as connection:
        connection.execute(
            "UPDATE routing_global_state SET desired_mode = 'selective', selective_default = 'direct' WHERE id = 1"
        )
    monkeypatch.setattr(
        bootstrap, "probe_live_global_mode",
        lambda: {"ok": True, "table_exists": True, "mode": "direct", "selective_default": "direct"},
    )
    monkeypatch.setattr(
        bootstrap, "_wait_for_startup_vpn_dataplane_ready",
        lambda *, mode: {"ready": True, "reason": "pytest_ready", "mode": mode},
    )
    recovery = {"ok": False, "error_code": "APPLY_FAILED", "diagnostics": {"stage": "apply"}}
    monkeypatch.setattr(
        "fwrouter_api.services.apply_orchestrator.apply_global_mode_immediately",
        lambda *_args, **_kwargs: recovery,
    )
    logs: list[dict] = []
    monkeypatch.setattr(bootstrap, "write_technical_log", lambda **kwargs: logs.append(kwargs))

    result = bootstrap.recover_startup_intended_routing()

    assert result["reapplied"] is False
    assert result["recovery"] is recovery
    assert logs == [{
        "component": "bootstrap",
        "event_type": "startup_intended_routing_failed",
        "level": "warning",
        "message": "Backend startup could not re-apply intended routing mode because live dataplane drifted.",
        "details": result,
    }]


def test_bootstrap_skips_intended_reapply_when_live_matches(monkeypatch, tmp_path: Path) -> None:
    _verified_repair(monkeypatch)
    _configure_env(monkeypatch, tmp_path)
    _enable_isolated_intended_mode_recovery(monkeypatch)
    monkeypatch.setattr(
        "fwrouter_api.services.bootstrap.recover_startup_live_routing_from_persisted_mode",
        lambda: {"recovery_required": False, "recovered": False},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.bootstrap.recover_startup_mihomo_selector",
        lambda: {"restored": True},
    )
    initialize_database()
    ensure_routing_global_state()

    with db_session() as connection:
        connection.execute(
            """
            UPDATE routing_global_state
            SET desired_mode = 'selective',
                applied_mode = 'selective',
                selective_default = 'direct',
                apply_state = 'failed',
                error_code = 'SELECTIVE_ENFORCEMENT_NOT_READY',
                error_message = 'not ready',
                updated_at = CURRENT_TIMESTAMP
            """
        )

    monkeypatch.setattr(
        "fwrouter_api.services.bootstrap.probe_live_global_mode",
        lambda: {"ok": True, "table_exists": True, "mode": "selective", "selective_default": "direct"},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.apply_orchestrator.apply_global_mode_immediately",
        lambda mode, requested_by="api": (_ for _ in ()).throw(AssertionError("unexpected reapply")),
    )

    result = bootstrap_backend()

    recovery = result["startup_intended_routing_recovery"]
    assert recovery["reapply_required"] is False
    assert recovery["reapplied"] is False
    assert recovery["runtime_state_repaired"] is True
    with db_session() as connection:
        routing = connection.execute(
            "SELECT apply_state, error_code, error_message FROM routing_global_state WHERE id = 1"
        ).fetchone()
    assert routing is not None
    assert routing["apply_state"] == "clean"
    assert routing["error_code"] is None
    assert routing["error_message"] is None


def test_recover_startup_scoped_subject_routing_reapplies_missing_live_rules(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _verified_repair(monkeypatch)
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    ensure_routing_global_state()

    with db_session() as connection:
        connection.execute(
            """
            UPDATE routing_global_state
            SET desired_mode = 'selective',
                applied_mode = 'selective',
                selective_default = 'direct',
                apply_state = 'failed',
                error_code = 'SELECTIVE_ENFORCEMENT_NOT_READY',
                error_message = 'not ready',
                updated_at = CURRENT_TIMESTAMP
            """
        )
        connection.execute(
            """
            INSERT INTO subjects (
                subject_id,
                subject_type,
                stable_key,
                display_name,
                desired_mode,
                applied_mode,
                apply_state,
                runtime_state,
                is_active
            )
            VALUES (
                'lan:fc-41-16-df-f3-5e',
                'lan',
                'lan:fc-41-16-df-f3-5e',
                'Pixel-9',
                'selective',
                'selective',
                'clean',
                'active',
                1
            )
            """
        )

    monkeypatch.setattr(
        "fwrouter_api.services.bootstrap._read_live_classify_chain",
        lambda: {
            "ok": True,
            "raw_chain": 'chain fwrouter_classify { goto fwrouter_direct comment "global direct v1" }',
            "error_code": None,
            "error_message": None,
        },
    )
    applied: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        "fwrouter_api.services.apply_orchestrator.run_apply_mutation",
        lambda *, intent, payload, requested_by: applied.append((payload["subject_id"], payload["mode"], requested_by))
        or {"ok": intent == "restore_scoped_rules", **payload},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.bootstrap.probe_live_global_mode",
        lambda: {"ok": True, "table_exists": True, "mode": "selective", "selective_default": "direct"},
    )
    logs: list[dict] = []
    monkeypatch.setattr(bootstrap, "write_technical_log", lambda **kwargs: logs.append(kwargs))

    result = recover_startup_scoped_subject_routing()

    assert result["reapply_required"] is True
    assert result["reapplied"] is True
    assert result["missing_subject_ids"] == ["lan:fc-41-16-df-f3-5e"]
    assert applied == [
        ("lan:fc-41-16-df-f3-5e", "selective", "startup-scoped-subject-recovery")
    ]
    assert result["global_runtime_repair"]["committed"] is True
    assert logs[0]["event_type"] == "startup_scoped_subject_routing_reapplied"
    assert logs[0]["level"] == "info"
    with db_session() as connection:
        routing = connection.execute(
            "SELECT apply_state, error_code, error_message FROM routing_global_state WHERE id = 1"
        ).fetchone()
    assert routing is not None
    assert routing["apply_state"] == "clean"
    assert routing["error_code"] is None
    assert routing["error_message"] is None


@pytest.mark.parametrize(
    "subject_role, implementation_kind, mode, expected",
    [
        ("external_network_source", "tailscale", "selective", True),
        ("external_network_source", "tailscale", "global", False),
        ("external_network_source", "tailscale", "disabled", False),
        ("external_network_source", "other", "selective", False),
        ("vless_client", "tailscale", "selective", False),
        ("unknown", "unknown", "selective", False),
    ],
)
def test_scoped_startup_recovery_selects_only_normalized_tailscale_subjects(
    monkeypatch, tmp_path: Path, subject_role, implementation_kind, mode, expected,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    subject_id = f"normalized:{implementation_kind}:{subject_role}"
    with db_session() as connection:
        connection.execute(
            """INSERT INTO subjects (
                   subject_id, subject_type, subject_role, implementation_kind, stable_key,
                   display_name, desired_mode, applied_mode, apply_state, runtime_state, is_active
               ) VALUES (?, 'external_network_client', ?, ?, ?, ?, ?, ?, 'clean', 'active', 1)""",
            (subject_id, subject_role, implementation_kind, subject_id, subject_id, mode, mode),
        )
    monkeypatch.setattr(bootstrap, "_read_live_classify_chain", lambda: {
        "ok": True, "raw_chain": "", "error_code": None, "error_message": None,
    })
    applied = []
    monkeypatch.setattr(
        "fwrouter_api.services.apply_orchestrator.run_apply_mutation",
        lambda *, intent, payload, requested_by: applied.append((payload["subject_id"], payload["mode"], requested_by))
        or {"ok": intent == "restore_scoped_rules"},
    )
    monkeypatch.setattr(bootstrap, "probe_live_global_mode", lambda: {"ok": False})
    monkeypatch.setattr(bootstrap, "write_technical_log", lambda **_kwargs: None)

    result = recover_startup_scoped_subject_routing()

    assert result["missing_subject_ids"] == ([subject_id] if expected else [])
    assert applied == ([(subject_id, mode, "startup-scoped-subject-recovery")] if expected else [])


def test_scoped_startup_recovery_finds_tailscale_after_taxonomy_normalization(
    monkeypatch, tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    with db_session() as connection:
        connection.execute(
            """INSERT INTO subjects (
                   subject_id, subject_type, stable_key, display_name, desired_mode,
                   applied_mode, apply_state, runtime_state, is_active
               ) VALUES ('legacy-ts-scoped', 'tailscale', 'legacy-ts-scoped', 'TS',
                         'selective', 'selective', 'clean', 'active', 1)"""
        )
    bootstrap.normalize_subject_taxonomy()
    with db_session() as connection:
        row = connection.execute(
            "SELECT subject_type, subject_role, implementation_kind FROM subjects WHERE subject_id=?",
            ("legacy-ts-scoped",),
        ).fetchone()
    assert tuple(row) == ("external_network_client", "external_network_source", "tailscale")
    assert bootstrap._read_persisted_scoped_routing_subjects() == [{
        "subject_id": "legacy-ts-scoped", "subject_type": "external_network_client",
        "desired_mode": "selective", "applied_mode": "selective", "apply_state": "clean",
    }]


def test_scoped_startup_preserves_tailscale_override_after_normalization(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    with db_session() as connection:
        connection.execute(
            """INSERT INTO subjects (
                   subject_id, subject_type, stable_key, display_name, desired_mode, runtime_state, is_active
               ) VALUES ('ts-override', 'tailscale_node', 'ts-override', 'TS', 'vpn', 'active', 1)"""
        )
        connection.execute(
            """INSERT INTO subject_user_overrides (subject_id, override_mode, override_until, created_by)
               VALUES ('ts-override', 'direct', datetime('now', '+1 day'), 'user')"""
        )
        before = dict(connection.execute("SELECT * FROM subject_user_overrides WHERE subject_id='ts-override'").fetchone())
    bootstrap.normalize_subject_taxonomy()
    monkeypatch.setattr(bootstrap, "_read_live_classify_chain", lambda: {"ok": True, "raw_chain": ""})
    monkeypatch.setattr(
        "fwrouter_api.services.apply_orchestrator.run_apply_mutation",
        lambda *_args, **_kwargs: pytest.fail("startup must preserve conflicting override intent"),
    )

    result = recover_startup_scoped_subject_routing()

    assert result["reapply_required"] is False
    with db_session() as connection:
        assert dict(connection.execute(
            "SELECT * FROM subject_user_overrides WHERE subject_id='ts-override'"
        ).fetchone()) == before
        assert connection.execute(
            "SELECT desired_mode FROM subjects WHERE subject_id='ts-override'"
        ).fetchone()[0] == "vpn"


def test_recover_startup_scoped_subject_routing_logs_failed_apply_as_warning(
    monkeypatch, tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    with db_session() as connection:
        connection.execute(
            """
            INSERT INTO subjects (
                subject_id, subject_type, stable_key, display_name, desired_mode,
                applied_mode, apply_state, runtime_state, is_active
            ) VALUES ('lan:test', 'lan', 'lan:test', 'test', 'selective', 'selective', 'clean', 'active', 1)
            """
        )
    monkeypatch.setattr(
        bootstrap, "_read_live_classify_chain",
        lambda: {"ok": True, "raw_chain": "", "error_code": None, "error_message": None},
    )
    recovery = {"ok": False, "error_code": "SCOPED_APPLY_FAILED", "diagnostics": {"stage": "apply"}}
    monkeypatch.setattr(
        "fwrouter_api.services.apply_orchestrator.run_apply_mutation",
        lambda *_args, **_kwargs: recovery,
    )
    logs: list[dict] = []
    monkeypatch.setattr(bootstrap, "write_technical_log", lambda **kwargs: logs.append(kwargs))

    result = recover_startup_scoped_subject_routing()

    assert result["reapplied"] is False
    assert result["recovery"] is recovery
    assert logs == [{
        "component": "bootstrap",
        "event_type": "startup_scoped_subject_routing_failed",
        "level": "warning",
        "message": "Backend startup could not re-apply scoped subject routing because live nft rules were missing.",
        "details": result,
    }]


def test_recover_startup_scoped_subject_routing_skips_when_live_rules_exist(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    with db_session() as connection:
        connection.execute(
            """
            INSERT INTO subjects (
                subject_id,
                subject_type,
                stable_key,
                display_name,
                desired_mode,
                applied_mode,
                apply_state,
                runtime_state,
                is_active
            )
            VALUES (
                'lan:fc-41-16-df-f3-5e',
                'lan',
                'lan:fc-41-16-df-f3-5e',
                'Pixel-9',
                'selective',
                'selective',
                'clean',
                'active',
                1
            )
            """
        )
        connection.execute(
            "INSERT INTO subject_lan (subject_id, ip_address) VALUES ('lan:fc-41-16-df-f3-5e', '192.168.0.71')"
        )

    monkeypatch.setattr(
        "fwrouter_api.services.bootstrap._read_live_classify_chain",
        lambda: {
            "ok": True,
            "raw_chain": "\n".join([
                'ip saddr 192.168.0.71 ip daddr @direct_ipv4 goto fwrouter_direct comment "scoped selective direct IPv4: lan:fc-41-16-df-f3-5e"',
                'ip saddr 192.168.0.71 ip daddr @dns_direct_ipv4 goto fwrouter_direct comment "scoped selective dns direct IPv4: lan:fc-41-16-df-f3-5e"',
                'ip saddr 192.168.0.71 ip daddr @vpn_ipv4 goto fwrouter_vpn comment "scoped selective vpn IPv4: lan:fc-41-16-df-f3-5e"',
                'ip saddr 192.168.0.71 ip daddr @dns_vpn_ipv4 goto fwrouter_vpn comment "scoped selective dns vpn IPv4: lan:fc-41-16-df-f3-5e"',
                'ip saddr 192.168.0.71 goto fwrouter_direct comment "scoped selective default direct: lan:fc-41-16-df-f3-5e"',
            ]),
            "error_code": None,
            "error_message": None,
        },
    )
    monkeypatch.setattr(
        "fwrouter_api.services.apply_orchestrator.run_apply_mutation",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("unexpected reapply")),
    )

    result = recover_startup_scoped_subject_routing()

    assert result["reapply_required"] is False
    assert result["reapplied"] is False
    assert result["missing_subject_ids"] == []


def test_bootstrap_skips_intended_reapply_when_vpn_dataplane_is_not_ready(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    _enable_isolated_intended_mode_recovery(monkeypatch)
    monkeypatch.setattr(
        "fwrouter_api.services.bootstrap.recover_startup_live_routing_from_persisted_mode",
        lambda: {"recovery_required": False, "recovered": False},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.bootstrap.recover_startup_mihomo_selector",
        lambda: {"restored": False},
    )
    initialize_database()
    ensure_routing_global_state()

    with db_session() as connection:
        connection.execute(
            """
            UPDATE routing_global_state
            SET desired_mode = 'selective',
                applied_mode = 'selective',
                selective_default = 'direct',
                updated_at = CURRENT_TIMESTAMP
            """
        )

    monkeypatch.setattr(
        "fwrouter_api.services.bootstrap.probe_live_global_mode",
        lambda: {"ok": True, "table_exists": True, "mode": "direct", "selective_default": "direct"},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.bootstrap._wait_for_startup_vpn_dataplane_ready",
        lambda *, mode: {"ready": False, "reason": "pytest_not_ready", "mode": mode},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.apply_orchestrator.apply_global_mode_immediately",
        lambda mode, requested_by="api": (_ for _ in ()).throw(AssertionError("unexpected reapply")),
    )

    result = bootstrap_backend()

    recovery = result["startup_intended_routing_recovery"]
    assert recovery["reapply_required"] is False
    assert recovery["reapplied"] is False
    assert recovery["reapply_skipped"] is True
    assert recovery["reapply_skip_reason"] == "startup_vpn_dataplane_not_ready"


def test_recover_startup_mihomo_selector_restores_active_auto_target(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    ensure_routing_global_state()

    with db_session() as connection:
        connection.execute(
            """
            INSERT INTO servers (
                server_id,
                server_name,
                provider_name,
                inventory_state
            )
            VALUES ('srv-norway', 'srv-norway', 'pytest', 'active')
            """
        )
        connection.execute(
            "UPDATE modules SET desired_state='enabled', lifecycle_mode='managed', "
            "runtime_state='running', apply_state='clean' WHERE module_name='vpn'"
        )
        connection.execute(
            """
            UPDATE routing_global_state
            SET
                desired_mode = 'selective',
                applied_mode = 'selective',
                server_mode = 'auto',
                active_auto_server_id = 'srv-norway',
                updated_at = CURRENT_TIMESTAMP
            WHERE id = 1
            """
        )
        connection.execute(
            """
            INSERT INTO server_preferences (
                server_id, vpn_auto, vpn_auto_priority, vpn_auto_priority_origin, global_list
            ) VALUES ('srv-norway', 1, 0, 'manual', 1)
            """
        )

    selected_targets = {"vpn-auto": "stale-target", "vpn-global": "DIRECT"}
    applied_selectors: list[tuple[str, str]] = []

    class _RuntimeOperations:
        def health(self):
            return SimpleNamespace(
                runtime_state="running",
                details={"selectors": {"vpn_auto_now": selected_targets["vpn-auto"]}},
            )

        def list_servers(self):
            return [SimpleNamespace(server_id="srv-norway")]

        def runtime_incarnation(self):
            return "pytest-mihomo-incarnation"

        def apply_server_to_selector(self, selector_name: str, server_id: str):
            applied_selectors.append((selector_name, server_id))
            selected_targets[selector_name] = server_id
            return SimpleNamespace(
                ok=True,
                active_server_id=server_id,
                to_dict=lambda: {
                    "ok": True,
                    "selector_name": selector_name,
                    "active_server_id": server_id,
                },
            )

    runtime_operations = _RuntimeOperations()
    runtime_adapter = {
        "adapter_id": "mihomo",
        "lifecycle_mode": "managed",
        "ready": True,
        "capabilities": ["health", "list_servers", "apply_selector"],
    }
    monkeypatch.setattr(
        "fwrouter_api.services.selector._active_selector_runtime",
        lambda: (runtime_adapter, runtime_operations),
    )

    result = recover_startup_mihomo_selector()

    assert result["restored"] is True
    assert result["vpn_auto_restore"]["server_id"] == "srv-norway"
    assert result["vpn_global_restore"]["active_server_id"] == "vpn-auto"
    assert applied_selectors == [
        ("vpn-auto", "srv-norway"),
        ("vpn-global", "vpn-auto"),
    ]
    from fwrouter_api.services.vpn_auto_selection_state import read_selection_fence

    with db_session() as connection:
        selection = read_selection_fence(connection)
    assert selection["active_server_id"] == "srv-norway"


@pytest.mark.parametrize(
    ("module_state", "adapter", "operations_available", "reason"),
    [
        (None, {"adapter_id": "mihomo", "lifecycle_mode": "managed", "ready": False,
                "capabilities": ["health", "list_servers", "apply_selector"]}, True, "vpn_module_not_enabled_managed"),
        ({"desired_state": "disabled", "lifecycle_mode": "managed"},
         {"adapter_id": "mihomo", "lifecycle_mode": "managed", "ready": False,
          "capabilities": ["health", "list_servers", "apply_selector"]}, True, "vpn_module_not_enabled_managed"),
        ({"desired_state": "enabled", "lifecycle_mode": "none"},
         {"adapter_id": "mihomo", "lifecycle_mode": "none", "ready": True,
          "capabilities": ["health", "list_servers", "apply_selector"]}, True, "vpn_module_not_enabled_managed"),
        ({"desired_state": "enabled", "lifecycle_mode": "external"},
         {"adapter_id": "mihomo", "lifecycle_mode": "external", "ready": True,
          "capabilities": ["health", "list_servers", "apply_selector"]}, True, "vpn_module_not_enabled_managed"),
        ({"desired_state": "enabled", "lifecycle_mode": "managed"},
         {"adapter_id": "mihomo", "lifecycle_mode": "managed", "ready": False,
          "capabilities": ["health", "list_servers", "apply_selector"]}, True, "vpn_module_not_enabled_managed"),
        ({"desired_state": "enabled", "lifecycle_mode": "managed"},
         {"adapter_id": "mihomo", "lifecycle_mode": "managed", "ready": True,
          "capabilities": ["health", "list_servers"]}, True, "vpn_module_not_enabled_managed"),
        ({"desired_state": "enabled", "lifecycle_mode": "managed"},
         {"adapter_id": "mihomo", "lifecycle_mode": "managed", "ready": True,
          "capabilities": ["health", "list_servers", "apply_selector"]}, False, "vpn_module_not_enabled_managed"),
        (None, {"adapter_id": "none", "lifecycle_mode": "none", "ready": False,
                "capabilities": []}, True, "vpn_selector_adapter_unavailable"),
    ],
    ids=["absent", "disabled", "unmanaged", "external-ownership", "not-ready",
         "missing-capability", "missing-operations", "no-adapter"],
)
def test_startup_selector_skips_unavailable_managed_module_without_runtime_calls(
    monkeypatch, tmp_path: Path, module_state, adapter, operations_available: bool, reason: str
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    if module_state is not None:
        with db_session() as connection:
            connection.execute(
                "UPDATE modules SET desired_state=?, lifecycle_mode=?, runtime_state='not_configured', "
                "apply_state='clean' WHERE module_name='vpn'",
                (module_state["desired_state"], module_state["lifecycle_mode"]),
            )
    else:
        with db_session() as connection:
            connection.execute("DELETE FROM modules WHERE module_name='vpn'")

    runtime_calls: list[str] = []

    class RuntimeOperations:
        def health(self):
            runtime_calls.append("health")
            pytest.fail("selector health must not be queried for an unavailable module")

        def list_servers(self):
            runtime_calls.append("list_servers")
            pytest.fail("server inventory must not be queried for an unavailable module")

        def apply_server_to_selector(self, *_args):
            runtime_calls.append("apply")
            pytest.fail("selector API must not be called for an unavailable module")

    monkeypatch.setattr(
        "fwrouter_api.services.selector._active_selector_runtime",
        lambda: (adapter, RuntimeOperations() if operations_available else None),
    )

    result = recover_startup_mihomo_selector()

    assert result["ok"] is True
    assert result["status"] == "skipped"
    assert result["skipped"] is True
    assert result["skip_reason"] == reason
    assert result["restored"] is False
    assert result["changed"] is False
    assert runtime_calls == []


@pytest.mark.parametrize("lifecycle_mode", ["external", "managed"])
def test_startup_selector_preserves_registered_selector_adapter(
    monkeypatch, tmp_path: Path, lifecycle_mode: str
) -> None:
    from fwrouter_api.adapters.xray_common import xray_writer_guard_is_held

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    adapter = {
        "adapter_id": "external-selector",
        "lifecycle_mode": lifecycle_mode,
        "ready": True,
        "capabilities": ["health", "list_servers", "apply_selector"],
    }
    operations = object()
    calls: list[str] = []
    monkeypatch.setattr(
        "fwrouter_api.services.selector._active_selector_runtime",
        lambda: (adapter, operations),
    )
    monkeypatch.setattr(
        "fwrouter_api.services.selector.restore_mihomo_selector_state",
        lambda *, requested_by: calls.append(requested_by)
        or {"ok": True, "changed": False, "writer_guard_held": xray_writer_guard_is_held()},
    )

    result = recover_startup_mihomo_selector()

    assert calls == ["startup_restore"]
    assert result["restored"] is True
    assert result["changed"] is False
    assert result["writer_guard_held"] is True


def test_startup_selector_rejects_mapping_even_when_all_keys_are_present(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    adapter = {
        "adapter_id": "external-selector", "lifecycle_mode": "external", "ready": True,
        "capabilities": {"health": False, "list_servers": False, "apply_selector": False},
    }
    monkeypatch.setattr("fwrouter_api.services.selector._active_selector_runtime", lambda: (adapter, object()))
    monkeypatch.setattr(
        "fwrouter_api.services.selector.restore_mihomo_selector_state",
        lambda **_kwargs: pytest.fail("malformed capabilities must not authorize selector restore"),
    )
    result = recover_startup_mihomo_selector()
    assert result["skip_reason"] == "vpn_selector_adapter_unavailable"
    assert result["restored"] is False and result["changed"] is False


def test_startup_selector_does_not_fall_back_from_external_adapter_without_operations(
    monkeypatch, tmp_path: Path
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    adapter = {
        "adapter_id": "external_vpn_module",
        "lifecycle_mode": "external",
        "ready": True,
        "capabilities": ["transparent_proxy"],
    }
    restore_calls: list[str] = []
    monkeypatch.setattr(
        "fwrouter_api.services.selector._active_selector_runtime",
        lambda: (adapter, None),
    )
    monkeypatch.setattr(
        "fwrouter_api.services.selector.restore_mihomo_selector_state",
        lambda **_kwargs: restore_calls.append("restore") or {"ok": True},
    )

    result = recover_startup_mihomo_selector()

    assert result["skipped"] is True
    assert result["skip_reason"] == "vpn_selector_adapter_unavailable"
    assert result["restored"] is False
    assert result["changed"] is False
    assert restore_calls == []


@pytest.mark.parametrize(("result", "expected"), [
    ({"ok": True, "changed": False}, False),
    ({"ok": True, "changed": True}, True),
    ({"ok": True, "changed": False, "details": {
        "selector_before": "REJECT", "selector_after": "srv-fixed",
        "requested_server_id": "srv-fixed",
    }}, True),
    ({"ok": True, "changed": True, "details": {
        "selector_before": "srv-fixed", "selector_after": "srv-fixed",
        "requested_server_id": "srv-fixed",
    }}, False),
])
def test_selector_apply_changed_prefers_state_proof_over_conflicting_flag(result, expected) -> None:
    from fwrouter_api.services.bootstrap import _selector_apply_changed

    assert _selector_apply_changed(result) is expected


@pytest.mark.parametrize(("initial_target", "expected_changed", "expected_puts"), [
    ("srv-fixed", False, []),
    ("REJECT", True, [("vpn-global", "srv-fixed")]),
])
def test_bootstrap_fixed_selector_restore_reports_actual_change(
    monkeypatch, tmp_path: Path, initial_target: str, expected_changed: bool,
    expected_puts: list[tuple[str, str]],
) -> None:
    """Bootstrap's report follows the real fixed selector owner's effect/no-op proof."""
    from fwrouter_api.services import core_intent, mihomo_config_status, mihomo_runtime

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    ensure_routing_global_state()
    with db_session() as connection:
        connection.execute(
            "INSERT INTO servers (server_id, server_name, provider_name, inventory_state) "
            "VALUES ('srv-fixed', 'srv-fixed', 'pytest', 'active')"
        )
        connection.execute(
            "UPDATE routing_global_state SET desired_mode='vpn', applied_mode='vpn', "
            "server_mode='fixed', desired_fixed_server_id='srv-fixed', "
            "applied_fixed_server_id='srv-fixed', fixed_server_until=datetime('now', '+1 day'), "
            "apply_state='clean', error_code=NULL, error_message=NULL WHERE id=1"
        )
        connection.execute(
            "UPDATE modules SET desired_state='enabled', lifecycle_mode='managed', "
            "runtime_state='running', apply_state='clean' WHERE module_name='vpn'"
        )
    monkeypatch.setattr(core_intent, "read_core_runtime_context", lambda: {
        "boot_id": "00000000-0000-0000-0000-000000000001",
        "network_namespace_inode": "1",
    })
    monkeypatch.setattr(mihomo_runtime, "get_mihomo_runtime_incarnation", lambda **_kwargs: "fixed-runtime")
    live = {"vpn-global": initial_target}
    applied: list[tuple[str, str]] = []

    def health():
        return SimpleNamespace(runtime_state="running", details={"selectors": {
            "vpn_global_now": live["vpn-global"],
            "vpn_global_targets": ["srv-fixed", "REJECT"],
        }})

    class RuntimeOperations:
        def health(self):
            return health()

        def list_servers(self):
            return [SimpleNamespace(server_id="srv-fixed")]

        def apply_server_to_selector(self, selector_name: str, server_id: str):
            applied.append((selector_name, server_id))
            live[selector_name] = server_id
            return SimpleNamespace(
                ok=True,
                active_server_id=server_id,
                to_dict=lambda: {"ok": True, "selector_name": selector_name,
                                 "active_server_id": server_id},
            )

    operations = RuntimeOperations()
    runtime_adapter = {
        "adapter_id": "mihomo",
        "lifecycle_mode": "managed",
        "ready": True,
        "capabilities": ["health", "list_servers", "apply_selector"],
    }
    monkeypatch.setattr(
        "fwrouter_api.services.selector._active_selector_runtime",
        lambda: (runtime_adapter, operations),
    )
    monkeypatch.setattr(mihomo_config_status, "mihomo_runtime_fixed_target_materialized", lambda *_args, **_kwargs: {
        "ok": True, "fixed_runtime_target": "srv-fixed", "vpn_global_now": live["vpn-global"],
        "config_membership_ok": True, "native_membership_ok": True,
        "logical_group_native_membership_ok": True,
    })

    result = recover_startup_mihomo_selector()

    assert result["restored"] is True
    assert result["vpn_global_restore"]["ok"] is True
    assert result["vpn_global_restore"].get("changed", expected_changed) is expected_changed
    assert result["changed"] is expected_changed
    assert applied == expected_puts


def test_bootstrap_immediately_cleans_stale_running_jobs(monkeypatch, tmp_path: Path) -> None:
    from fwrouter_api.services.jobs import create_job, mark_job_running

    _configure_env(monkeypatch, tmp_path)
    _stub_bootstrap_recovery(monkeypatch)
    initialize_database()

    job = create_job("apply_mutation", lock_key="apply", requested_by="pytest")
    mark_job_running(job["job_id"])
    with db_session() as connection:
        connection.execute(
            "UPDATE jobs SET updated_at = datetime('now', '-1 minute') WHERE job_id = ?",
            (job["job_id"],),
        )

    result = bootstrap_backend()

    cleaned = result["stale_jobs_cleaned"]
    assert len(cleaned) == 1
    assert cleaned[0]["job_id"] == job["job_id"]

    with db_session() as connection:
        row = connection.execute(
            "SELECT status, error_code FROM jobs WHERE job_id = ?", (job["job_id"],),
        ).fetchone()

    assert row["status"] == "failed"
    assert row["error_code"] == "JOB_STALE_TIMEOUT"


def test_bootstrap_normalizes_fwrouter_subject_to_direct(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    _stub_bootstrap_recovery(monkeypatch)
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
            VALUES ('server-1', 'server-1', 'pytest', 'active')
            """
        )
        connection.execute(
            """
            INSERT INTO subjects (
                subject_id,
                subject_type,
                stable_key,
                display_name,
                desired_mode,
                applied_mode,
                runtime_state,
                is_active
            )
            VALUES ('fwrouter:global', 'fwrouter', 'fwrouter:global', 'FWRouter global traffic', 'vpn', 'vpn', 'running', 1)
            """
        )
        connection.execute(
            """
            INSERT INTO subject_server_overrides (
                subject_id,
                selected_server_id,
                selected_until,
                apply_state
            )
            VALUES ('fwrouter:global', 'server-1', datetime('now', '+24 hours'), 'clean')
            """
        )

    result = bootstrap_backend()

    with db_session() as connection:
        row = connection.execute(
            "SELECT desired_mode, applied_mode FROM subjects WHERE subject_id = 'fwrouter:global'"
        ).fetchone()
        override = connection.execute(
            "SELECT selected_server_id FROM subject_server_overrides WHERE subject_id = 'fwrouter:global'"
        ).fetchone()

    assert result["builtin_system_subjects"]["normalized_count"] >= 0
    assert row is not None
    assert row["desired_mode"] == "direct"
    assert row["applied_mode"] == "direct"
    assert override is None


def test_startup_live_recovery_preserves_intended_selective_mode(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    ensure_routing_global_state()

    with db_session() as connection:
        connection.execute(
            """
            UPDATE routing_global_state
            SET desired_mode = 'selective',
                applied_mode = 'selective',
                selective_default = 'direct',
                updated_at = CURRENT_TIMESTAMP
            """
        )

    monkeypatch.setattr(
        "fwrouter_api.services.bootstrap._read_startup_dataplane_payload",
        lambda: {"ok": False, "table_exists": False, "required_chains": {}},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.bootstrap._wait_for_startup_vpn_dataplane_ready",
        lambda *, mode: {"ready": True, "reason": "pytest_ready", "mode": mode},
    )

    applied: list[tuple[str, str]] = []
    monkeypatch.setattr(
        "fwrouter_api.services.apply_orchestrator.apply_global_mode_immediately",
        lambda mode, requested_by="api", *, startup_routing: applied.append((mode, requested_by)) or {"ok": True, "mode": mode},
    )

    recovery = recover_startup_live_routing_from_persisted_mode()

    assert applied == [("selective", "startup-intended-recovery")]
    assert recovery["recovery_required"] is True
    assert recovery["intended_mode"] == "selective"
    assert recovery["recovery_mode"] == "selective"
    assert recovery["recovered"] is True


def test_startup_live_recovery_defers_non_direct_mode_until_vpn_dataplane_ready(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    ensure_routing_global_state()

    with db_session() as connection:
        connection.execute(
            """
            UPDATE routing_global_state
            SET desired_mode = 'selective',
                applied_mode = 'selective',
                selective_default = 'direct',
                updated_at = CURRENT_TIMESTAMP
            """
        )

    monkeypatch.setattr(
        "fwrouter_api.services.bootstrap._read_startup_dataplane_payload",
        lambda: {"ok": False, "table_exists": False, "required_chains": {}},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.bootstrap._wait_for_startup_vpn_dataplane_ready",
        lambda *, mode: {"ready": False, "reason": "pytest_not_ready", "mode": mode},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.apply_orchestrator.apply_global_mode_immediately",
        lambda mode, requested_by="api": (_ for _ in ()).throw(AssertionError("unexpected recovery apply")),
    )

    recovery = recover_startup_live_routing_from_persisted_mode()

    assert recovery["recovery_required"] is True
    assert recovery["recovery_mode"] == "selective"
    assert recovery["recovered"] is False
    assert recovery["recovery_skipped"] is True
    assert recovery["recovery_skip_reason"] == "startup_vpn_dataplane_not_ready"


@pytest.mark.parametrize(
    ("entry", "case", "reason", "steps"),
    [
        ("live", "direct", None, ()),
        ("intended", "direct", None, ()),
        ("live", "absent", "adapter_not_ready", ("select",)),
        ("intended", "disabled", "adapter_not_ready", ("select",)),
        ("intended", "lookup-error", "adapter_lookup_failed", ("select",)),
        ("live", "factory-error", "adapter_operations_lookup_failed", ("select", "factory")),
        ("live", "declared-no-ops", "adapter_health_probe_unavailable", ("select", "factory")),
        ("intended", "noncallable", "adapter_health_probe_unavailable", ("select", "factory", "health-get")),
        ("live", "getter-error", "adapter_health_probe_failed", ("select", "factory", "health-get")),
        ("intended", "call-error", "adapter_health_probe_failed", ("select", "factory", "health-get", "health")),
        ("live", "readback-error", "adapter_health_probe_failed", ("select", "factory", "health-get", "health")),
        ("intended", "stopped", "adapter_runtime_not_running", ("select", "factory", "health-get", "health")),
        ("live", "running", "adapter_runtime_running", ("select", "factory", "health-get", "health")),
        ("intended", "external", "adapter_ready_without_health_probe", ("select", "factory")),
        ("intended", "undeclared-with-ops", "adapter_health_probe_unavailable", ("select", "factory")),
    ],
    ids=[
        "live-direct", "intended-direct", "live-absent", "intended-disabled", "intended-lookup-error",
        "live-factory-error", "live-declared-no-ops", "intended-noncallable", "live-getter-error",
        "intended-call-error", "live-readback-error", "intended-stopped", "live-running", "intended-external",
        "intended-undeclared-with-ops",
    ],
)
def test_startup_recovery_requires_adapter_health_authority(monkeypatch, tmp_path: Path, entry, case, reason, steps) -> None:
    from fwrouter_api.adapters.mihomo import MihomoHealth, MihomoRuntimeState
    from fwrouter_api.services import external_vpn, modules, runtime_adapters
    from fwrouter_api.services.external_connections_registry import upsert_external_connection_record

    _configure_env(monkeypatch, tmp_path)
    monkeypatch.setattr(modules, "MANAGED_INSTALL_MARKERS", {})
    initialize_database()
    ensure_routing_global_state()
    mode = "direct" if case == "direct" else "selective"
    with db_session() as connection:
        connection.execute(
            "UPDATE routing_global_state SET desired_mode=?, applied_mode=?, apply_state='clean' WHERE id=1",
            (mode, mode),
        )
        connection.execute("DELETE FROM modules WHERE module_name='vpn'")
        if case != "absent":
            connection.execute(
                "INSERT INTO modules (module_name, lifecycle_mode, desired_state, runtime_state) "
                "VALUES ('vpn', 'managed', ?, 'stopped')",
                ("disabled" if case == "disabled" else "enabled",),
            )
        before = dict(connection.execute("SELECT * FROM routing_global_state WHERE id=1").fetchone())

    tcp_ports = []

    def tcp_ready(port):
        tcp_ports.append(port)
        return port == 16080

    monkeypatch.setattr(external_vpn, "_tcp_port_ready", tcp_ready)
    external = case in {"external", "undeclared-with-ops"}
    if external:
        upsert_external_connection_record({
            "connection_id": "startup-edge", "system_id": "startup-edge", "label": "Startup Edge",
            "connection_type": "external_vpn_module", "replacement_target": "mihomo", "location": "host",
            "endpoints": {"tcp_redir_port": "16080", "udp_tproxy_port": "16081"},
        })

    journal, roles, selected, handed_off = [], [], [], []
    real_selection = runtime_adapters.active_runtime_adapter_selection
    real_operations = runtime_adapters.runtime_adapter_operations
    fault = "synthetic internal diagnostic"

    class BrokenHealth:
        @property
        def runtime_state(self):
            raise RuntimeError(fault)

    def read_health():
        journal.append("health")
        if case == "call-error":
            raise RuntimeError(fault)
        if case == "readback-error":
            return BrokenHealth()
        return MihomoHealth(runtime_state=MihomoRuntimeState.STOPPED if case == "stopped" else MihomoRuntimeState.RUNNING)

    class Operations:
        @property
        def health(self):
            journal.append("health-get")
            if case == "getter-error":
                raise RuntimeError(fault)
            return "not-callable" if case == "noncallable" else read_health

    def choose(role):
        journal.append("select")
        roles.append(role)
        if case == "lookup-error":
            raise RuntimeError(fault)
        choice = real_selection(role)
        selected.append(choice)
        return choice

    def operations_for(adapter, *, registration=None):
        journal.append("factory")
        handed_off.append((adapter, registration))
        if case == "factory-error":
            raise RuntimeError(fault)
        if case == "external":
            return real_operations(adapter, registration=registration)
        return None if case == "declared-no-ops" else Operations()

    monkeypatch.setattr(runtime_adapters, "active_runtime_adapter_selection", choose)
    monkeypatch.setattr(runtime_adapters, "runtime_adapter_operations", operations_for)
    monkeypatch.setattr(
        bootstrap, "_read_startup_dataplane_payload", lambda: {"ok": False, "table_exists": False, "required_chains": {}},
    )
    monkeypatch.setattr(bootstrap, "probe_live_global_mode", lambda: {
        "ok": True, "table_exists": True, "mode": "vpn" if mode == "direct" else "direct", "selective_default": "direct",
    })
    ticks = iter((0.0, 0.5, 30.0))
    sleeps, applied, logs = [], [], []
    monkeypatch.setattr(bootstrap, "time", SimpleNamespace(monotonic=lambda: next(ticks), sleep=sleeps.append))
    monkeypatch.setattr(bootstrap, "write_technical_log", lambda **log: logs.append(log["event_type"]))
    monkeypatch.setattr(
        "fwrouter_api.services.apply_orchestrator.apply_global_mode_immediately",
        lambda mode, *, requested_by, startup_routing: applied.append((mode, requested_by)) or {"ok": True},
    )

    if entry == "live":
        recovery = recover_startup_live_routing_from_persisted_mode()
        action, prefix = "recovered", "recovery"
    else:
        recovery = bootstrap.recover_startup_intended_routing()
        action, prefix = "reapplied", "reapply"
    readiness = recovery.get("vpn_dataplane_readiness")
    admitted = case in {"running", "external"}
    deferred = mode != "direct" and not admitted
    expected_apply = []
    if admitted:
        expected_apply = [(mode, "startup-intended-recovery")]
    elif mode == "direct" and entry == "live":
        expected_apply = [("direct", "startup-direct-recovery")]

    assert recovery[action] is bool(expected_apply)
    assert applied == expected_apply
    assert journal == list(steps) * (2 if deferred else 1)
    assert roles == [runtime_adapters.RUNTIME_ROLE_VPN_DATAPLANE] * journal.count("select")
    assert sleeps == ([0.5] if deferred else [])
    assert logs == (
        ["startup_live_routing_recovery_deferred" if deferred else "startup_live_routing_recovered"] if entry == "live"
        else ["startup_intended_routing_reapplied"] if admitted else []
    )
    assert set(tcp_ports) == ({16080} if external else set())
    if "factory" in steps:
        assert len(handed_off) == len(selected)
        for (adapter, registration), (selected_adapter, selected_registration) in zip(handed_off, selected):
            assert adapter is selected_adapter and registration is selected_registration and registration is not None
    if mode == "direct":
        if entry == "live":
            assert readiness == {"ready": True, "skipped": True, "reason": "mode_does_not_require_vpn_dataplane"}
        else:
            assert readiness is None
        assert recovery[f"{prefix}_required"] is (entry == "live")
    else:
        assert readiness["ready"] is admitted and readiness["attempts"] == (2 if deferred else 1)
        probe = readiness["probe"]
        assert probe["reason"] == reason
        if external:
            assert probe["adapter"]["adapter_id"] == "external_vpn_module"
            assert probe["runtime_state"] is None
        if deferred:
            assert readiness["reason"] == "vpn_dataplane_not_ready_before_timeout"
            if case == "stopped":
                assert probe["runtime_state"] == "stopped"
                assert probe["message"] == ""
            else:
                assert probe["message"] is None
            assert recovery[f"{prefix}_skipped"] is True and "recovery" not in recovery
            assert recovery[f"{prefix}_skip_reason"] == "startup_vpn_dataplane_not_ready"
            assert recovery[f"{prefix}_required"] is (entry == "live")

    with db_session() as connection:
        assert dict(connection.execute("SELECT * FROM routing_global_state WHERE id=1").fetchone()) == before


def test_startup_live_recovery_legacy_alias_keeps_behavior(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    monkeypatch.setattr(
        "fwrouter_api.services.bootstrap.recover_startup_live_routing_from_persisted_mode",
        lambda: {"recovery_required": True, "recovered": True, "intended_mode": "direct"},
    )

    recovery = recover_startup_routing_to_direct()

    assert recovery["recovery_required"] is True
    assert recovery["recovered"] is True


def test_startup_skips_vpn_auto_pruning_when_latest_inventory_failed(monkeypatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(
        "fwrouter_api.services.subscription.get_subscription_state",
        lambda: {"status": "failed", "last_success_at": "2026-09-26 12:00:00"},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.xray_runtime_state._module_state",
        lambda _name: {"desired_state": "enabled", "lifecycle_mode": "managed"},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.xray_subscription_service.reconcile_xray_vpn_auto_subscription",
        lambda **_kwargs: calls.append("vpn-auto") or {"ok": True, "status": "success"},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.xray_subscription_service.reconcile_xray_subscription_profile_nodes",
        lambda **_kwargs: calls.append("profiles") or {"ok": True, "status": "success"},
    )
    monkeypatch.setattr("fwrouter_api.services.bootstrap.write_technical_log", lambda **_kwargs: None)

    result = recover_startup_xray_subscription_profiles()

    assert calls == ["profiles"]
    assert result["vpn_auto_reconcile"]["status"] == "skipped"
    assert result["vpn_auto_reconcile"]["reason"] == "inventory_not_authoritative"


def test_startup_skips_missing_xray_module_without_registering_or_reconciling(
    monkeypatch, tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    checkpoint = tmp_path / "xray" / ".generation" / "generation-checkpoint.json"
    checkpoint.parent.mkdir(parents=True)
    monkeypatch.setattr(
        "fwrouter_api.services.xray_subscription_service._xray_adapter",
        lambda: object(),
    )
    monkeypatch.setattr(
        "fwrouter_api.services.xray_subscription_service._xray_generation_checkpoint_path",
        lambda _adapter: checkpoint,
    )
    with db_session() as connection:
        connection.execute("DELETE FROM modules WHERE module_name = 'xray'")

    def unexpected(*_args, **_kwargs):
        pytest.fail("missing optional Xray module must not query or reconcile runtime state")

    clears: list[int] = []
    monkeypatch.setattr("fwrouter_api.services.subscription.get_subscription_state", unexpected)
    monkeypatch.setattr(
        "fwrouter_api.services.xray_subscription_service.reconcile_xray_vpn_auto_subscription",
        unexpected,
    )
    monkeypatch.setattr(
        "fwrouter_api.services.xray_subscription_service.reconcile_xray_subscription_profile_nodes",
        unexpected,
    )
    monkeypatch.setattr(
        "fwrouter_api.services.xray_vpn_auto_pending.get_xray_vpn_auto_pending_state",
        lambda: {"pending": True, "revision": 23},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.xray_vpn_auto_pending.clear_pending_revision_after_success",
        lambda revision: clears.append(revision) or True,
    )
    monkeypatch.setattr("fwrouter_api.services.bootstrap.write_technical_log", lambda **_kwargs: None)

    result = recover_startup_xray_subscription_profiles()

    assert result == {"ok": True, "status": "skipped", "reason": "xray_module_unregistered"}
    assert checkpoint.exists() is False
    assert clears == []
    with db_session() as connection:
        assert connection.execute(
            "SELECT 1 FROM modules WHERE module_name = 'xray'"
        ).fetchone() is None


@pytest.mark.parametrize(
    ("checkpoint_state", "expected_error"),
    [
        ("ordinary", "XRAY_GENERATION_CHECKPOINT_RECOVERY_REQUIRED"),
        ("proof_only", "XRAY_GENERATION_CHECKPOINT_RECOVERY_REQUIRED"),
        ("dangling_symlink", "XRAY_GENERATION_CHECKPOINT_RECOVERY_REQUIRED"),
        ("unavailable", "XRAY_GENERATION_CHECKPOINT_UNAVAILABLE"),
    ],
)
def test_startup_missing_xray_module_preserves_and_blocks_generation_checkpoint(
    monkeypatch, tmp_path: Path, checkpoint_state: str, expected_error: str,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    checkpoint = tmp_path / "xray" / ".generation" / "generation-checkpoint.json"
    checkpoint.parent.mkdir(parents=True)
    if checkpoint_state == "ordinary":
        checkpoint.write_text('{"operation_mode":"inventory_generation"}', encoding="utf-8")
    elif checkpoint_state == "proof_only":
        checkpoint.write_text('{"operation_mode":"proof_only_legacy_admission"}', encoding="utf-8")
    elif checkpoint_state == "dangling_symlink":
        checkpoint.symlink_to(checkpoint.parent / "missing-checkpoint-target")
    if checkpoint_state == "unavailable":
        monkeypatch.setattr(
            "fwrouter_api.services.xray_subscription_service._xray_adapter",
            lambda: (_ for _ in ()).throw(RuntimeError("adapter unavailable")),
        )
    else:
        monkeypatch.setattr(
            "fwrouter_api.services.xray_subscription_service._xray_adapter",
            lambda: object(),
        )
        monkeypatch.setattr(
            "fwrouter_api.services.xray_subscription_service._xray_generation_checkpoint_path",
            lambda _adapter: checkpoint,
        )
    with db_session() as connection:
        connection.execute("DELETE FROM modules WHERE module_name = 'xray'")

    def unexpected(*_args, **_kwargs):
        pytest.fail("checkpoint recovery must block before subscription or runtime reconciliation")

    clears: list[int] = []
    monkeypatch.setattr("fwrouter_api.services.subscription.get_subscription_state", unexpected)
    monkeypatch.setattr(
        "fwrouter_api.services.xray_subscription_service.reconcile_xray_vpn_auto_subscription",
        unexpected,
    )
    monkeypatch.setattr(
        "fwrouter_api.services.xray_subscription_service.reconcile_xray_subscription_profile_nodes",
        unexpected,
    )
    monkeypatch.setattr(
        "fwrouter_api.services.xray_vpn_auto_pending.get_xray_vpn_auto_pending_state",
        lambda: {"pending": True, "revision": 29},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.xray_vpn_auto_pending.clear_pending_revision_after_success",
        lambda revision: clears.append(revision) or True,
    )
    monkeypatch.setattr("fwrouter_api.services.bootstrap.write_technical_log", lambda **_kwargs: None)

    result = recover_startup_xray_subscription_profiles()

    assert result["ok"] is False
    assert result["status"] == "pending"
    assert result["stage"] == "generation_recovery"
    assert result["error_code"] == expected_error
    assert result["last_good_retained"] is True
    assert clears == []
    with db_session() as connection:
        assert connection.execute(
            "SELECT 1 FROM modules WHERE module_name = 'xray'"
        ).fetchone() is None
    if checkpoint_state == "ordinary":
        assert checkpoint.read_text(encoding="utf-8") == '{"operation_mode":"inventory_generation"}'
    elif checkpoint_state == "proof_only":
        assert checkpoint.read_text(encoding="utf-8") == '{"operation_mode":"proof_only_legacy_admission"}'
    elif checkpoint_state == "dangling_symlink":
        assert checkpoint.is_symlink()


def test_startup_vpn_auto_reconcile_promotes_profiles_after_final_mihomo(monkeypatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(
        "fwrouter_api.services.subscription.get_subscription_state",
        lambda: {"status": "success", "last_success_at": "2026-09-27 12:00:00"},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.xray_runtime_state._module_state",
        lambda _name: {"desired_state": "enabled", "lifecycle_mode": "managed"},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.xray_subscription_service.reconcile_xray_vpn_auto_subscription",
        lambda **_kwargs: calls.append("vpn-auto")
        or {"ok": True, "status": "success", "deleted_count": 1},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.mihomo_config.reconcile_mihomo_runtime",
        lambda **_kwargs: calls.append("final-mihomo")
        or {"ok": True, "reconcile_action": "none", "reconcile_reason": "unchanged"},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.subscription_profiles.list_desired_subscription_xray_clients",
        lambda: calls.append("desired-profiles") or [{"client_uuid": "profile-uuid"}],
    )
    monkeypatch.setattr(
        "fwrouter_api.services.subscription_profiles.promote_runtime_verified_subscription_nodes",
        lambda nodes: calls.append("promote") or {"profiles_count": 1, "nodes_count": len(nodes)},
    )
    monkeypatch.setattr("fwrouter_api.services.bootstrap.write_technical_log", lambda **_kwargs: None)

    result = recover_startup_xray_subscription_profiles()

    assert result["ok"] is True
    assert result["deleted_count"] == 1
    assert result["public_profile_promote"] == {"profiles_count": 1, "nodes_count": 1}
    assert calls == ["vpn-auto", "final-mihomo", "desired-profiles", "promote"]


@pytest.mark.parametrize("clear_result", [True, False], ids=["pending-cas-cleared", "pending-cas-refused"])
def test_startup_consumes_completed_staged_publication_without_duplicate_mihomo_or_promotion(
    monkeypatch, clear_result: bool,
) -> None:
    calls: list[str] = []
    clears: list[int] = []
    monkeypatch.setattr(
        "fwrouter_api.services.subscription.get_subscription_state",
        lambda: {"status": "success", "last_success_at": "2026-09-27 12:00:00"},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.xray_runtime_state._module_state",
        lambda _name: {"desired_state": "enabled", "lifecycle_mode": "managed"},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.xray_subscription_service.reconcile_xray_vpn_auto_subscription",
        lambda **_kwargs: calls.append("vpn-auto") or {
            "ok": True,
            "status": "success",
            "deleted_count": 1,
            "generation_apply": {"final_mihomo": {"ok": True}, "public_snapshots_changed": True},
            "public_profile_promote": {"profiles_count": 1, "nodes_count": 2},
            "staged_publication_receipt": {
                "schema": 1,
                "staged_native_publication_complete": True,
            },
        },
    )
    monkeypatch.setattr(
        "fwrouter_api.services.mihomo_config.reconcile_mihomo_runtime",
        lambda **_kwargs: calls.append("duplicate-final-mihomo") or {"ok": True},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.subscription_profiles.list_desired_subscription_xray_clients",
        lambda: calls.append("duplicate-list") or [{"client_uuid": "profile-uuid"}],
    )
    monkeypatch.setattr(
        "fwrouter_api.services.subscription_profiles.promote_runtime_verified_subscription_nodes",
        lambda _nodes: calls.append("duplicate-promote") or {"profiles_count": 1, "nodes_count": 1},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.xray_vpn_auto_pending.get_xray_vpn_auto_pending_state",
        lambda: {"pending": True, "revision": 19},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.xray_vpn_auto_pending.clear_pending_revision_after_success",
        lambda revision: clears.append(revision) or clear_result,
    )
    monkeypatch.setattr("fwrouter_api.services.bootstrap.write_technical_log", lambda **_kwargs: None)

    result = recover_startup_xray_subscription_profiles()

    assert result["ok"] is True
    assert result["deleted_count"] == 1
    assert result["final_mihomo_reconcile"] == {
        "ok": True,
        "skipped": True,
        "reason": "staged_publication_native_proof_complete",
    }
    assert result["public_profile_promote"] == {"profiles_count": 1, "nodes_count": 2}
    assert result["pending_revision_cleared"] is clear_result
    assert calls == ["vpn-auto"]
    assert clears == [19]


@pytest.mark.parametrize(
    "patch",
    [
        {"ok": False},
        {"status": "pending"},
        {"staged_publication_receipt": {"schema": True, "staged_native_publication_complete": True}},
        {"public_profile_promote": {"profiles_count": True, "nodes_count": 0}},
    ],
    ids=["not-ok", "not-success", "bool-schema", "bool-count"],
)
def test_startup_staged_completion_predicate_rejects_unproven_or_malformed_receipt(patch) -> None:
    result = {
        "ok": True,
        "status": "success",
        "generation_apply": {"final_mihomo": {"ok": True}, "public_snapshots_changed": False},
        "public_profile_promote": {"profiles_count": 0, "nodes_count": 0},
        "staged_publication_receipt": {
            "schema": 1,
            "staged_native_publication_complete": True,
        },
    }
    result.update(patch)

    assert _has_completed_staged_xray_publication(result) is False


@pytest.mark.parametrize(
    "receipt, generation_apply, promotion",
    [
        (None, {"final_mihomo": {"ok": True}, "public_snapshots_changed": True}, {"profiles_count": 1, "nodes_count": 1}),
        ({"schema": 2, "staged_native_publication_complete": True}, {"final_mihomo": {"ok": True}, "public_snapshots_changed": True}, {"profiles_count": 1, "nodes_count": 1}),
        ({"schema": 1, "staged_native_publication_complete": 1}, {"final_mihomo": {"ok": True}, "public_snapshots_changed": True}, {"profiles_count": 1, "nodes_count": 1}),
        ({"schema": 1, "staged_native_publication_complete": True}, {}, {"profiles_count": 1, "nodes_count": 1}),
        ({"schema": 1, "staged_native_publication_complete": True}, {"final_mihomo": {"ok": False}, "public_snapshots_changed": True}, {"profiles_count": 1, "nodes_count": 1}),
        ({"schema": 1, "staged_native_publication_complete": True}, {"final_mihomo": {"ok": True}}, {"profiles_count": -1, "nodes_count": 1}),
        ({"schema": 1, "staged_native_publication_complete": True}, {"final_mihomo": {"ok": True}}, {"profiles_count": 1, "nodes_count": 1}),
    ],
    ids=["legacy-no-receipt", "unsupported-schema", "nonliteral-complete", "missing-final-proof", "failed-final-proof", "invalid-promotion-count", "missing-snapshot-result"],
)
def test_startup_legacy_or_malformed_staged_receipt_uses_full_native_fallback(
    monkeypatch, receipt, generation_apply, promotion,
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(
        "fwrouter_api.services.subscription.get_subscription_state",
        lambda: {"status": "success", "last_success_at": "2026-09-27 12:00:00"},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.xray_runtime_state._module_state",
        lambda _name: {"desired_state": "enabled", "lifecycle_mode": "managed"},
    )
    reconciled = {
        "ok": True,
        "status": "success",
        "generation_apply": generation_apply,
        "public_profile_promote": promotion,
    }
    if receipt is not None:
        reconciled["staged_publication_receipt"] = receipt
    monkeypatch.setattr(
        "fwrouter_api.services.xray_subscription_service.reconcile_xray_vpn_auto_subscription",
        lambda **_kwargs: calls.append("vpn-auto") or reconciled,
    )
    monkeypatch.setattr(
        "fwrouter_api.services.mihomo_config.reconcile_mihomo_runtime",
        lambda **_kwargs: calls.append("final-mihomo") or {"ok": True, "reconcile_action": "none"},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.subscription_profiles.list_desired_subscription_xray_clients",
        lambda: calls.append("desired-profiles") or [{"client_uuid": "profile-uuid"}],
    )
    monkeypatch.setattr(
        "fwrouter_api.services.subscription_profiles.promote_runtime_verified_subscription_nodes",
        lambda nodes: calls.append("promote") or {"profiles_count": 1, "nodes_count": len(nodes)},
    )
    monkeypatch.setattr("fwrouter_api.services.bootstrap.write_technical_log", lambda **_kwargs: None)

    result = recover_startup_xray_subscription_profiles()

    assert result["ok"] is True
    assert result["public_profile_promote"] == {"profiles_count": 1, "nodes_count": 1}
    assert calls == ["vpn-auto", "final-mihomo", "desired-profiles", "promote"]


def test_startup_native_staged_failure_does_not_skip_or_repeat_publication(monkeypatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(
        "fwrouter_api.services.subscription.get_subscription_state",
        lambda: {"status": "success", "last_success_at": "2026-09-27 12:00:00"},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.xray_runtime_state._module_state",
        lambda _name: {"desired_state": "enabled", "lifecycle_mode": "managed"},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.xray_subscription_service.reconcile_xray_vpn_auto_subscription",
        lambda **_kwargs: calls.append("vpn-auto") or {
            "ok": False,
            "status": "pending",
            "stage": "native_proof",
            "error_code": "MIHOMO_UDP_POLICY_RECEIPT_UNCONFIRMED",
            "generation_apply": {"final_mihomo": {"ok": True}, "public_snapshots_changed": True},
            "public_profile_promote": {"profiles_count": 1, "nodes_count": 2},
            "staged_publication_receipt": {
                "schema": 1,
                "staged_native_publication_complete": True,
            },
        },
    )
    monkeypatch.setattr(
        "fwrouter_api.services.mihomo_config.reconcile_mihomo_runtime",
        lambda **_kwargs: calls.append("incorrect-fallback-after-failed-stage") or {"ok": True},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.subscription_profiles.promote_runtime_verified_subscription_nodes",
        lambda *_args, **_kwargs: calls.append("incorrect-promote-after-failed-stage") or {},
    )
    monkeypatch.setattr("fwrouter_api.services.bootstrap.write_technical_log", lambda **_kwargs: None)

    result = recover_startup_xray_subscription_profiles()

    assert result["ok"] is False
    assert result["status"] == "pending"
    assert result["error_code"] == "MIHOMO_UDP_POLICY_RECEIPT_UNCONFIRMED"
    assert calls == ["vpn-auto"]


@pytest.mark.parametrize("checkpoint_clear", [False, True])
def test_startup_preserves_pending_fixed_owner_and_checkpoint_gate(monkeypatch, tmp_path, checkpoint_clear):
    from fwrouter_api.services import bootstrap, xray_subscription_service, xray_vpn_auto_pending as pending
    from fwrouter_api.adapters.xray_common import xray_writer_guard_is_held

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    with db_session() as connection:
        marker = pending.mark_xray_vpn_auto_pending(
            connection, trigger="global_fixed_server", immediate=True,
            workflow={"kind": "global_fixed_server", "phase": "intent"},
        )
    checks = []

    def checkpoint_gate():
        assert xray_writer_guard_is_held()
        checks.append(True)
        if checkpoint_clear:
            return {"ok": True}
        return {"ok": False, "error_code": "XRAY_GENERATION_CHECKPOINT_RECOVERY_REQUIRED"}

    monkeypatch.setattr(xray_subscription_service, "subscription_inventory_checkpoint_write_gate", checkpoint_gate)
    monkeypatch.setattr(
        bootstrap, "_recover_startup_xray_subscription_profiles_under_guard",
        lambda: pytest.fail("startup must leave the fixed workflow to its owner"),
    )
    result = recover_startup_xray_subscription_profiles()
    assert checks == [True]
    assert result["ok"] is False
    if checkpoint_clear:
        assert result["status"] == "pending" and result["reason"] == "fixed_owner_pending"
    else:
        assert result["error_code"] == "XRAY_GENERATION_CHECKPOINT_RECOVERY_REQUIRED"
    with db_session() as connection:
        assert pending._load_row(connection) == marker


@pytest.mark.parametrize("case", ["busy", "bad-revision", "unreadable"])
def test_split_startup_preserves_pending_xray_and_continues_dns(monkeypatch, case):
    from contextlib import contextmanager
    from fwrouter_api.adapters import xray_common
    from fwrouter_api.services import bootstrap, xray_vpn_auto_pending as pending

    @contextmanager
    def guard(*, timeout_seconds):
        assert 0 < timeout_seconds <= 5
        if case == "busy":
            raise TimeoutError("private diagnostic")
        yield

    def load():
        if case == "unreadable":
            raise ValueError("private diagnostic")
        return {"pending": True, "revision": True}

    def forbidden(*args, **kwargs):
        pytest.fail("unavailable recovery touched managed state")

    monkeypatch.setattr(xray_common, "xray_writer_guard", guard)
    monkeypatch.setattr(pending, "get_xray_vpn_auto_pending_state", load)
    monkeypatch.setattr(pending, "clear_pending_revision_after_success", forbidden)
    monkeypatch.setattr(bootstrap, "_recover_startup_xray_subscription_profiles_under_guard", forbidden)
    monkeypatch.setattr(bootstrap, "recover_startup_intended_routing", lambda: {"ok": True})
    monkeypatch.setattr(bootstrap, "recover_startup_scoped_subject_routing", lambda: {"ok": True})
    monkeypatch.setattr(bootstrap, "_run_startup_dnsmasq_reconcile_step", lambda: {"ok": True})
    result = bootstrap._run_startup_apply_reconcile_steps(enabled=True)
    profile = result["xray_subscription_profiles"]
    assert profile["ok"] is False and profile["pending"] is True
    assert "private diagnostic" not in repr(result)
    assert result["dnsmasq_reconcile"]["ok"] is True


def _verified_repair(monkeypatch):
    def readback(snapshot, *, _verify_failed_routing):
        assert _verify_failed_routing and snapshot["routing"]["apply_state"] == "failed"
        return {"applied_manifest_mode_status": "MATCH", "native_rule_semantics_match_owner_receipt": True,
                "live_mode": snapshot["routing"]["desired_mode"]}

    monkeypatch.setattr("fwrouter_api.services.native_proof._core_readback", readback)


@pytest.mark.parametrize("case", ["missing", "stale", "selection", "changed", "pending", "applying", "deleted"])
def test_split_startup_does_not_clear_unproven_or_superseded_failure(monkeypatch, tmp_path, case):
    from fwrouter_api.services.vpn_auto_selection_state import SELECTION_REVISION_KEY

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    ensure_routing_global_state()
    state = case if case in {"pending", "applying"} else "failed"
    with db_session() as connection:
        connection.execute("UPDATE routing_global_state SET applied_mode='direct', apply_state=?, error_code='OLD'",
                           (state,))

    def readback(snapshot, *, _verify_failed_routing):
        assert _verify_failed_routing and snapshot["routing"]["error_code"] == "OLD"
        assert state == "failed"
        if case == "missing":
            raise ValueError("CORE_NATIVE_OWNER_RECEIPT_UNAVAILABLE")
        with db_session() as connection:
            if case == "changed":
                connection.execute("UPDATE routing_global_state SET error_code='NEW'")
            if case == "deleted":
                connection.execute("DELETE FROM routing_global_state")
            if case == "selection":
                connection.execute("INSERT OR REPLACE INTO settings (key, value_json) VALUES (?, '99')",
                                   (SELECTION_REVISION_KEY,))
        return {"applied_manifest_mode_status": "STALE_MANIFEST" if case == "stale" else "MATCH",
                "native_rule_semantics_match_owner_receipt": True, "live_mode": "direct"}

    monkeypatch.setattr("fwrouter_api.services.native_proof._core_readback", readback)
    monkeypatch.setattr(bootstrap, "probe_live_global_mode", lambda: {"ok": True, "mode": "direct"})
    result = bootstrap.recover_startup_intended_routing()
    assert result["runtime_state_repaired"] is False
    with db_session() as connection:
        row = connection.execute("SELECT apply_state, error_code FROM routing_global_state").fetchone()
    if case == "deleted":
        assert row is None
    else:
        assert row["error_code"] == ("NEW" if case == "changed" else "OLD")
        assert row["apply_state"] == state


@pytest.mark.parametrize("case", ["override", "pending", "unreadable", "prefix", "wrong-mode", "wrong-action", "stale-ip", "invalid-ip", "matching"])
def test_split_scoped_recovery_only_uses_exact_persisted_policy(monkeypatch, tmp_path, case):
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    ensure_routing_global_state()
    with db_session() as connection:
        connection.execute("UPDATE routing_global_state SET applied_mode='direct'")
        connection.execute(
            "INSERT INTO subjects (subject_id, subject_type, stable_key, desired_mode, applied_mode, "
            "apply_state, is_active) VALUES ('lan:x', 'lan', 'lan:x', 'direct', 'direct', ?, 1)",
            ("pending" if case == "pending" else "clean",),
        )
        connection.execute("INSERT INTO subject_lan (subject_id, ip_address) VALUES ('lan:x', ?)",
                           ("invalid" if case == "invalid-ip" else "192.0.2.14",))
        if case == "override":
            connection.execute(
                "INSERT INTO subject_user_overrides (subject_id, override_mode, override_until, created_by) "
                "VALUES ('lan:x', 'vpn', datetime('now', '+1 day'), 'user')"
            )
    chain = {
        "prefix": 'goto fwrouter_direct comment "scoped direct override: lan:xx"',
        "wrong-mode": 'goto fwrouter_vpn_full comment "scoped vpn override: lan:x"',
        "wrong-action": 'goto fwrouter_vpn_full comment "scoped direct override: lan:x"',
        "stale-ip": 'goto fwrouter_direct comment "scoped direct override: lan:x"',
        "invalid-ip": 'goto fwrouter_direct comment "scoped direct override: lan:x"',
        "matching": 'goto fwrouter_direct comment "scoped direct override: lan:x"',
    }.get(case, "")
    if chain:
        chain = ("ip saddr 192.0.2.15 " if case == "stale-ip" else "ip saddr 192.0.2.14 ") + chain
    monkeypatch.setattr(bootstrap, "_read_live_classify_chain", lambda: {"ok": case != "unreadable", "raw_chain": chain})
    calls = []
    monkeypatch.setattr("fwrouter_api.services.apply_orchestrator.run_apply_mutation",
                        lambda payload, **kw: calls.append((payload["subject_id"], payload["mode"])) or {"ok": False})
    monkeypatch.setattr(bootstrap, "write_technical_log", lambda **kwargs: None)
    result = recover_startup_scoped_subject_routing()
    recover = case in {"prefix", "wrong-mode", "wrong-action", "stale-ip", "invalid-ip"}
    assert calls == ([("lan:x", "direct")] if recover else [])
    if case == "unreadable":
        assert result["reapply_skipped"] is True
    if case == "override":
        with db_session() as connection:
            assert connection.execute("SELECT override_mode FROM subject_user_overrides").fetchone()[0] == "vpn"


@pytest.mark.parametrize("returncode", [0, 1, 124])
def test_split_startup_check_requires_process_success_and_second_manifest_argument(monkeypatch, tmp_path, returncode):
    from fwrouter_api.adapters.scripts import ScriptResult
    from fwrouter_api.services import dataplane_status

    _configure_env(monkeypatch, tmp_path)
    path = get_settings().paths.generated_dir / "dataplane" / "applied-manifest.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}")

    def run(script_id, extra_args):
        assert script_id == "dataplane_check" and extra_args == ["", str(path)]
        return ScriptResult(script_id, (), returncode, '{"ok":true,"table_exists":true}', "")

    for module in (bootstrap, dataplane_status):
        monkeypatch.setattr(module, "DEFAULT_SCRIPT_RUNNER", SimpleNamespace(run=run))
        monkeypatch.setattr(module, "applied_nft_markers_match_live", lambda _: {"ok": True})
    monkeypatch.setattr(dataplane_status, "inspect_transparent_path_counters", lambda: {})
    for check in (bootstrap._read_startup_dataplane_payload, dataplane_status._read_live_dataplane_payload):
        assert (check() is not None) is (returncode == 0)


@pytest.mark.parametrize("case", ["missing", "blocked", "flag", "xray", "mihomo", "promotion", "exception"])
def test_split_xray_recovery_requires_exact_success_from_each_owner(monkeypatch, case):
    from fwrouter_api.adapters import managed_components
    from fwrouter_api.services import xray_vpn_auto_pending as pending, xray_subscription_service as service

    def unexpected(*args, **kwargs):
        pytest.fail("unavailable adapter or unverified receipt authorized a mutation")

    monkeypatch.setattr(bootstrap, "write_technical_log", lambda **kw: None)
    monkeypatch.setattr(managed_components, "XRAY_AVAILABLE", case not in {"missing", "blocked"})
    monkeypatch.setattr(pending, "get_xray_vpn_auto_pending_state",
                        lambda: {"pending": "false" if case == "flag" else True, "revision": 7})
    monkeypatch.setattr(pending, "clear_pending_revision_after_success", unexpected)
    monkeypatch.setattr("fwrouter_api.services.xray_runtime_state._module_state",
                        lambda _: {"desired_state": "enabled", "lifecycle_mode": "managed"})
    monkeypatch.setattr(service, "subscription_inventory_checkpoint_write_gate",
                        lambda: {"ok": case != "blocked", "error_code": "CHECKPOINT"})
    monkeypatch.setattr("fwrouter_api.services.subscription.get_subscription_state",
                        lambda: {"status": "success", "last_success_at": "2026-09-27 12:00:00"})
    monkeypatch.setattr(service, "reconcile_xray_subscription_profile_nodes", unexpected)

    def converge(**kwargs):
        if case in {"missing", "blocked", "flag"}:
            unexpected()
        if case == "exception":
            raise RuntimeError("private diagnostic")
        return {"ok": "false" if case == "xray" else True, "status": "success"}

    monkeypatch.setattr(service, "reconcile_xray_vpn_auto_subscription", converge)
    monkeypatch.setattr("fwrouter_api.services.mihomo_config.reconcile_mihomo_runtime",
                        lambda: {"ok": 1 if case == "mihomo" else True})
    monkeypatch.setattr("fwrouter_api.services.subscription_profiles.list_desired_subscription_xray_clients", lambda: [])
    monkeypatch.setattr("fwrouter_api.services.subscription_profiles.promote_runtime_verified_subscription_nodes",
                        (lambda _: {"nodes_count": 0, "profiles_count": True}) if case == "promotion" else unexpected)
    result = recover_startup_xray_subscription_profiles()
    if case == "missing":
        assert result["status"] == "skipped" and result["last_good_retained"]
    else:
        assert result["ok"] is False
    if case == "blocked":
        assert result["error_code"] == "CHECKPOINT"
    assert "private diagnostic" not in repr(result)


@pytest.mark.parametrize("case", ["ready", "ok", "missing", "raised", "skipped"])
def test_split_unverified_selector_response_cannot_confirm_restore(monkeypatch, tmp_path, case):
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    adapter = {"adapter_id": "external-selector", "lifecycle_mode": "external",
               "ready": "false" if case == "ready" else True,
               "capabilities": ["health", "list_servers", "apply_selector"]}

    def restore(**kwargs):
        if case == "ready":
            pytest.fail("unverified readiness reached the selector")
        if case == "raised":
            raise RuntimeError("private diagnostic")
        if case == "missing":
            return None
        return {"ok": "false" if case == "ok" else True, "skipped": case == "skipped",
                "vpn_global_restore": {"ok": True, "changed": True}}

    logs = []
    monkeypatch.setattr("fwrouter_api.services.selector._active_selector_runtime", lambda: (adapter, object()))
    monkeypatch.setattr("fwrouter_api.services.selector.restore_mihomo_selector_state", restore)
    monkeypatch.setattr(bootstrap, "write_technical_log", lambda **kw: logs.append(kw))
    result = recover_startup_mihomo_selector()
    assert result["restored"] is False and result["changed"] is False
    assert "private diagnostic" not in repr((logs, result))


@pytest.mark.parametrize("live_ip", ["100.64.0.8", "100.64.0.9"])
def test_split_scoped_tailscale_recovery_binds_normalized_address(monkeypatch, tmp_path, live_ip):
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    with db_session() as connection:
        connection.execute(
            """INSERT INTO subjects (
                   subject_id, subject_type, subject_role, implementation_kind, stable_key, desired_mode,
                   applied_mode, apply_state, runtime_state, is_active, metadata_json
               ) VALUES ('ts:7', 'external_network_client', 'external_network_source', 'tailscale',
                         'ts:7', 'direct', 'direct', 'clean', 'active', 1, ?)""",
            ('{"detail":{"tailscale_ip":"100.64.0.8"}}',),
        )
    monkeypatch.setattr(bootstrap, "_read_live_classify_chain", lambda: {
        "ok": True, "raw_chain": f'ip saddr {live_ip} goto fwrouter_direct comment "scoped direct override: ts:7"',
    })
    calls = []
    monkeypatch.setattr("fwrouter_api.services.apply_orchestrator.run_apply_mutation",
                        lambda payload, **kw: calls.append(payload["subject_id"]) or {"ok": False})
    monkeypatch.setattr(bootstrap, "write_technical_log", lambda **kwargs: None)
    result = recover_startup_scoped_subject_routing()
    assert result["missing_subject_ids"] == calls == ([] if live_ip == "100.64.0.8" else ["ts:7"])
