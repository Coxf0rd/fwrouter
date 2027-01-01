from __future__ import annotations

import fcntl
import json
import os
import sqlite3
import sys
from threading import Event, Thread
from pathlib import Path
from types import SimpleNamespace

import pytest

from fwrouter_api.core.config import get_settings
from fwrouter_api.db.connection import db_session, get_db_path, initialize_database
from fwrouter_api.services import maintenance as maintenance_service
from fwrouter_api.services.jobs import create_job, mark_job_running, mark_job_success
from fwrouter_api.services.maintenance import _cleanup_expired_operational_logs, run_control_plane_maintenance
import fwrouter_api_maintenance


def _configure_env(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("FWROUTER_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("FWROUTER_JOB_RESULT_MAX_BYTES", "4096")
    get_settings.cache_clear()


def test_traffic_history_cleanup_preserves_live_baselines_and_cutoff_month(monkeypatch, tmp_path):
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    monkeypatch.setattr("fwrouter_api.services.traffic._retention_cutoff_month", lambda: "2025-01")
    with db_session() as connection:
        connection.executemany(
            "INSERT INTO subjects(subject_id, subject_type, stable_key, desired_mode, is_active, is_deleted) "
            "VALUES (?, 'lan', ?, 'global', ?, ?)",
            [("live", "live", 1, 0), ("removed", "removed", 0, 0), ("deleted", "deleted", 0, 1)],
        )
        connection.executemany(
            "INSERT INTO traffic_monthly(subject_id, period_month, direct_rx_bytes) VALUES ('live', ?, ?)",
            [("2024-12", 11), ("2025-01", 23), ("2025-12", 41)],
        )
        connection.executemany(
            "INSERT INTO traffic_counter_snapshots(counter_key, subject_id, path, rx_bytes, collected_at) "
            "VALUES (?, ?, 'direct', ?, ?)",
            [
                ("old", "live", 7, "2024-12-01 01:00:00"),
                ("fresh", "live", 13, "2025-12-01 01:00:00"),
                ("detached", "removed", 17, "2024-12-01 01:00:00"),
                ("soft-deleted", "deleted", 19, "2025-12-01 01:00:00"),
            ],
        )
        connection.execute("DELETE FROM subjects WHERE subject_id='removed'")

    def saved_rows():
        with db_session() as connection:
            monthly = connection.execute("SELECT * FROM traffic_monthly").fetchall()
            snapshots = connection.execute("SELECT * FROM traffic_counter_snapshots").fetchall()
        return (
            {row["period_month"]: dict(row) for row in monthly},
            {row["counter_key"]: dict(row) for row in snapshots},
        )

    months, counters = saved_rows()
    assert counters["detached"]["subject_id"] is None
    assert sum(row["direct_rx_bytes"] for row in months.values()) == 75
    assert sum(row["rx_bytes"] for row in counters.values()) == 56
    preview = maintenance_service.cleanup_traffic_history(dry_run=True)
    assert [row["period_month"] for row in preview["candidates"]] == ["2024-12"]
    assert {row["counter_key"] for row in preview["invalid_snapshot_candidates"]} == {"detached", "soft-deleted"}
    assert preview["deleted_count"] == preview["deleted_invalid_snapshots_count"] == 0
    assert saved_rows() == (months, counters)

    result = maintenance_service.cleanup_traffic_history(dry_run=False)
    assert result["deleted_count"] == 1
    assert result["deleted_invalid_snapshots_count"] == 2
    # Age limits monthly aggregates, not counter baselines for a surviving subject.
    retained = saved_rows()
    assert retained == (
        {key: months[key] for key in ("2025-01", "2025-12")},
        {key: counters[key] for key in ("old", "fresh")},
    )
    assert sum(row["direct_rx_bytes"] for row in retained[0].values()) == 64
    assert sum(row["rx_bytes"] for row in retained[1].values()) == 20
    repeated = maintenance_service.cleanup_traffic_history(dry_run=False)
    assert repeated["deleted_count"] == repeated["deleted_invalid_snapshots_count"] == 0
    assert saved_rows() == retained


def test_operational_log_retention_holds_audit_security_unknown_and_malformed_rows(
    monkeypatch, tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    retained = {
        "audit": '{"event_code":"client.alias_changed","event_category":"audit"}',
        "denial": '{"event_code":"client_list.mutation_denied","event_category":"operational"}',
        "conflict": '{"event_code":"client_list.mutation_conflict","event_category":"operational"}',
        "bad_category": '{"event_code":"legacy.code","event_category":"unknown"}',
        "malformed": "{truncated",
        "legacy_operation": "{}",
        "ordinary_operation": '{"event_code":"apply_failed","event_category":"operational"}',
    }
    types = {
        "audit": "user_action", "denial": "mutation_denied", "conflict": "mutation_conflict",
        "bad_category": "runtime_failed", "malformed": "runtime_failed",
        "legacy_operation": "apply_failed", "ordinary_operation": "apply_failed",
    }
    with db_session() as connection:
        for key, details in retained.items():
            connection.execute(
                "INSERT INTO operational_logs(event_id,event_type,message,details_json,created_at) VALUES(?,?,?,?,?)",
                (key, types[key], "fixture", details, "2020-01-01 00:00:00"),
            )
        dry = _cleanup_expired_operational_logs(connection, cutoff="2026-10-01 00:00:00", dry_run=True)
        assert dry["held_count"] == 5, dry
        assert dry["deleted_count"] == 0
        assert {row["event_id"] for row in dry["candidates"]} == {"legacy_operation", "ordinary_operation"}
        result = _cleanup_expired_operational_logs(connection, cutoff="2026-10-01 00:00:00", dry_run=False)
        assert result["held_count"] == 5
        assert result["deleted_count"] == 2
        remaining = {
            row["event_id"] for row in connection.execute("SELECT event_id FROM operational_logs")
        }
    assert remaining == {"audit", "denial", "conflict", "bad_category", "malformed"}


def test_operational_log_retention_holds_invalid_empty_and_offset_fresh_timestamps(
    monkeypatch, tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    rows = [
        ("invalid_time", "0000-invalid-timestamp"),
        ("empty_time", ""),
        # Lexically before the cutoff, but 13:00 UTC on the cutoff date.
        ("offset_fresh", "2026-09-30T23:00:00-14:00"),
        ("expired", "2020-01-01 00:00:00"),
    ]
    with db_session() as connection:
        for event_id, created_at in rows:
            connection.execute(
                "INSERT INTO operational_logs(event_id,event_type,message,details_json,created_at) "
                "VALUES(?, 'apply_failed', 'fixture', '{}', ?)", (event_id, created_at),
            )
        dry = _cleanup_expired_operational_logs(
            connection, cutoff="2026-10-01 00:00:00", dry_run=True,
        )
        assert {item["event_id"] for item in dry["candidates"]} == {"expired"}
        assert dry["held_count"] == 3
        result = _cleanup_expired_operational_logs(
            connection, cutoff="2026-10-01 00:00:00", dry_run=False,
        )
        assert result["deleted_count"] == 1
        remaining = {row["event_id"] for row in connection.execute(
            "SELECT event_id FROM operational_logs WHERE event_id IN (?, ?, ?, ?)",
            tuple(event_id for event_id, _created_at in rows),
        )}
    assert remaining == {"invalid_time", "empty_time", "offset_fresh"}


def test_operational_log_retention_rejects_invalid_cutoff_before_writer_transaction(
    monkeypatch, tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    connection = sqlite3.connect(get_db_path())
    try:
        connection.execute(
            "INSERT INTO operational_logs(event_id,event_type,message,details_json,created_at) "
            "VALUES('cutoff_guard','apply_failed','fixture','{}','2020-01-01 00:00:00')"
        )
        connection.commit()
        with pytest.raises(ValueError, match="OPERATIONAL_LOG_RETENTION_CUTOFF_INVALID"):
            _cleanup_expired_operational_logs(
                connection, cutoff="not-a-cutoff", dry_run=False,
            )
        assert not connection.in_transaction
        assert connection.execute(
            "SELECT count(*) FROM operational_logs WHERE event_id='cutoff_guard'"
        ).fetchone()[0] == 1
    finally:
        connection.close()


@pytest.mark.parametrize("value", ["0001-01-01T00:00:00+23:00", "9999-12-31T23:59:59-23:00"])
def test_operational_log_retention_holds_timezone_boundary_overflow(
    monkeypatch, tmp_path: Path, value: str,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    with db_session() as connection:
        connection.execute(
            "INSERT INTO operational_logs(event_id,event_type,message,details_json,created_at) "
            "VALUES('boundary-time','apply_failed','fixture','{}',?)", (value,),
        )
        result = _cleanup_expired_operational_logs(
            connection, cutoff="2026-10-01 00:00:00", dry_run=False,
        )
        assert result["deleted_count"] == 0
        if value.startswith("0001-"):
            assert result["held_count"] == 1
        assert connection.execute(
            "SELECT count(*) FROM operational_logs WHERE event_id='boundary-time'"
        ).fetchone()[0] == 1


@pytest.mark.parametrize("cutoff", ["0001-01-01T00:00:00+23:00", "9999-12-31T23:59:59-23:00"])
def test_operational_log_retention_rejects_timezone_boundary_cutoff_before_transaction(
    monkeypatch, tmp_path: Path, cutoff: str,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    connection = sqlite3.connect(get_db_path())
    try:
        with pytest.raises(ValueError, match="OPERATIONAL_LOG_RETENTION_CUTOFF_INVALID"):
            _cleanup_expired_operational_logs(connection, cutoff=cutoff, dry_run=False)
        assert not connection.in_transaction
    finally:
        connection.close()


def test_operational_log_retention_begins_writer_transaction_before_classification(
    monkeypatch, tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    with db_session() as setup:
        setup.execute(
            "INSERT INTO operational_logs(event_id,event_type,message,details_json,created_at) "
            "VALUES('op-lock','apply_failed','fixture','{}','2020-01-01 00:00:00')"
        )

    connection = sqlite3.connect(get_db_path(), timeout=0, check_same_thread=False)
    connection.row_factory = sqlite3.Row
    competitor = sqlite3.connect(get_db_path(), timeout=0)
    entered = Event()
    release = Event()
    actual_hold = maintenance_service._retention_hold

    def pause_classification(payload):
        entered.set()
        assert release.wait(timeout=2)
        return actual_hold(payload)

    monkeypatch.setattr(maintenance_service, "_retention_hold", pause_classification)
    result_holder: list[dict] = []
    worker = Thread(target=lambda: result_holder.append(_cleanup_expired_operational_logs(
        connection, cutoff="2026-10-01 00:00:00", dry_run=False,
    )))
    worker.start()
    assert entered.wait(timeout=2)
    assert connection.in_transaction
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        competitor.execute(
            "INSERT INTO operational_logs(event_id,event_type,message,details_json,created_at) "
            "VALUES('concurrent','apply_failed','fixture','{}','2020-01-01 00:00:00')"
        )
    release.set()
    worker.join(timeout=2)
    assert not worker.is_alive()
    assert result_holder[0]["deleted_count"] == 1
    assert connection.in_transaction  # helper preserves caller transaction ownership
    connection.commit()
    assert connection.execute(
        "SELECT count(*) FROM operational_logs WHERE event_id='op-lock'"
    ).fetchone()[0] == 0

    connection.execute(
        "INSERT INTO operational_logs(event_id,event_type,message,details_json,created_at) "
        "VALUES('op-rollback','apply_failed','fixture','{}','2020-01-01 00:00:00')"
    )
    connection.commit()

    def failed_classification(_payload):
        raise RuntimeError("synthetic classification failure")

    monkeypatch.setattr(maintenance_service, "_retention_hold", failed_classification)
    with pytest.raises(RuntimeError, match="synthetic classification failure"):
        _cleanup_expired_operational_logs(connection, cutoff="2026-10-01 00:00:00", dry_run=False)
    assert connection.in_transaction
    connection.rollback()
    assert connection.execute(
        "SELECT count(*) FROM operational_logs WHERE event_id='op-rollback'"
    ).fetchone()[0] == 1
    competitor.close()
    connection.close()


def test_control_plane_maintenance_compacts_jobs_and_cleans_apply_versions(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    job = create_job("noop", requested_by="pytest")
    mark_job_running(job["job_id"])
    mark_job_success(job["job_id"], result={"job_status": "success", "blob": "x" * 1000})

    settings = get_settings()
    dataplane_dir = settings.paths.generated_dir / "dataplane"
    dataplane_dir.mkdir(parents=True, exist_ok=True)
    old_manifest_path = dataplane_dir / "11111111-1111-1111-1111-111111111111.json"
    recent_manifest_path = dataplane_dir / "22222222-2222-2222-2222-222222222222.json"
    orphan_manifest_path = dataplane_dir / "33333333-3333-3333-3333-333333333333.json"
    current_manifest_path = dataplane_dir / "current-manifest.json"
    generated_mihomo_dir = settings.paths.generated_dir / "mihomo"
    generated_mihomo_dir.mkdir(parents=True, exist_ok=True)
    legacy_tmp_path = generated_mihomo_dir / "tmporphan"
    atomic_tmp_path = generated_mihomo_dir / ".config.next.yaml.orphan.tmp"
    recent_tmp_path = generated_mihomo_dir / "tmprecent"
    config_path = generated_mihomo_dir / "config.yaml"
    debug_dir = settings.paths.state_dir / "debug" / "core-check-old"
    debug_dir.mkdir(parents=True, exist_ok=True)

    manifest_payload = {"plan_id": "fixture", "summary": {"global_mode": "direct"}}
    old_manifest_path.write_text(json.dumps(manifest_payload), encoding="utf-8")
    recent_manifest_path.write_text(json.dumps(manifest_payload), encoding="utf-8")
    orphan_manifest_path.write_text(json.dumps(manifest_payload), encoding="utf-8")
    current_manifest_path.write_text(json.dumps(manifest_payload), encoding="utf-8")
    legacy_tmp_path.write_text("old temp", encoding="utf-8")
    atomic_tmp_path.write_text("old atomic temp", encoding="utf-8")
    recent_tmp_path.write_text("recent temp", encoding="utf-8")
    config_path.write_text("real config", encoding="utf-8")
    (debug_dir / "note.txt").write_text("debug", encoding="utf-8")

    with db_session() as connection:
        connection.execute(
            "UPDATE jobs SET result_json = ? WHERE job_id = ?",
            (json.dumps({"job_status": "success", "stage": "legacy", "blob": "y" * 20000}), job["job_id"]),
        )
        connection.execute(
            """
            INSERT INTO apply_versions (
                apply_id, job_id, manifest_path, created_at, promoted_at, status, summary_json
            ) VALUES (?, ?, ?, datetime('now', '-10 days'), NULL, ?, ?)
            """,
            (
                "11111111-1111-1111-1111-111111111111",
                job["job_id"],
                str(old_manifest_path),
                "generated",
                json.dumps({"state": "old"}),
            ),
        )
        connection.execute(
            """
            INSERT INTO apply_versions (
                apply_id, job_id, manifest_path, created_at, promoted_at, status, summary_json
            ) VALUES (?, ?, ?, datetime('now'), NULL, ?, ?)
            """,
            (
                "22222222-2222-2222-2222-222222222222",
                job["job_id"],
                str(recent_manifest_path),
                "generated",
                json.dumps({"state": "recent"}),
            ),
        )
        for index in range(19):
            apply_id = f"99999999-9999-9999-9999-{index:012d}"
            connection.execute(
                """
                INSERT INTO apply_versions (
                    apply_id, job_id, manifest_path, created_at, promoted_at, status, summary_json
                ) VALUES (?, ?, ?, datetime('now', '-1 minutes'), NULL, ?, ?)
                """,
                (
                    apply_id,
                    job["job_id"],
                    str(dataplane_dir / f"{apply_id}.json"),
                    "generated",
                    json.dumps({"state": "recent-extra"}),
                ),
            )

    old_timestamp = (settings.paths.state_dir / "fwrouter.db").stat().st_mtime
    old_manifest_mtime = old_timestamp - 20 * 86400
    for path in (old_manifest_path, orphan_manifest_path, debug_dir):
        path.touch()
    for path in (old_manifest_path, orphan_manifest_path, debug_dir, debug_dir / "note.txt"):
        if path.exists():
            path.chmod(0o644) if path.is_file() else None
    for path in (old_manifest_path, orphan_manifest_path, legacy_tmp_path, atomic_tmp_path):
        os.utime(path, (old_manifest_mtime, old_manifest_mtime))
    os.utime(debug_dir, (old_manifest_mtime, old_manifest_mtime))
    os.utime(debug_dir / "note.txt", (old_manifest_mtime, old_manifest_mtime))

    result = run_control_plane_maintenance(dry_run=False)

    assert result["job_results_compaction"]["updated_jobs_count"] == 1
    assert result["apply_versions_retention"]["deleted_apply_versions_count"] == 1
    assert result["apply_versions_retention"]["orphan_manifest_deleted_count"] == 1
    assert result["state_retention"]["debug_artifacts"]["deleted_count"] == 1
    assert result["state_retention"]["generated_tmp_files"]["deleted_count"] == 2
    assert result["database_storage"]["vacuumed"] is True

    assert not old_manifest_path.exists()
    assert recent_manifest_path.exists()
    assert not orphan_manifest_path.exists()
    assert current_manifest_path.exists()
    assert not legacy_tmp_path.exists()
    assert not atomic_tmp_path.exists()
    assert recent_tmp_path.exists()
    assert config_path.exists()
    assert not debug_dir.exists()

    with db_session() as connection:
        rows = connection.execute(
            "SELECT apply_id FROM apply_versions ORDER BY apply_id"
        ).fetchall()
        compacted_job = connection.execute(
            "SELECT result_json FROM jobs WHERE job_id = ?",
            (job["job_id"],),
        ).fetchone()

    retained_apply_ids = {row["apply_id"] for row in rows}
    assert "11111111-1111-1111-1111-111111111111" not in retained_apply_ids
    assert "22222222-2222-2222-2222-222222222222" in retained_apply_ids
    assert len(retained_apply_ids) == 20
    compacted_payload = json.loads(compacted_job["result_json"])
    assert compacted_payload["__truncated__"] is True
    assert compacted_payload["summary"]["stage"] == "legacy"


def test_control_plane_maintenance_soft_deletes_xray_subscription_shadows(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    with db_session() as connection:
        connection.execute(
            """
            INSERT INTO subscription_accounts (account_id, slug, display_name, enabled)
            VALUES (1, 'stepan', 'Stepan', 1)
            """
        )
        connection.execute(
            """
            INSERT INTO subscription_clients (
                client_id, account_id, token, app_type, enabled, display_name, last_seen_at, last_user_agent
            )
            VALUES (1, 1, 'stepan', 'auto', 1, 'Stepan', CURRENT_TIMESTAMP, 'TestAgent')
            """
        )
        connection.execute(
            """
            INSERT INTO subjects (
                subject_id, subject_type, subject_role, implementation_kind, stable_key, display_name, desired_mode,
                runtime_state, is_active, last_seen_at, last_traffic_at
            ) VALUES
                ('xray:legacy-stepan', 'explicit_external_client', 'vless_client', 'xray', 'xray:legacy-stepan', 'stepan', 'enabled', 'running', 0, CURRENT_TIMESTAMP, NULL),
                ('xray:active-stepan', 'explicit_external_client', 'vless_client', 'xray', 'xray:active-stepan', 'stepan active', 'enabled', 'running', 1, CURRENT_TIMESTAMP, NULL),
                ('xray:traffic-stepan', 'explicit_external_client', 'vless_client', 'xray', 'xray:traffic-stepan', 'stepan traffic', 'enabled', 'running', 0, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP),
                ('xray:portal', 'explicit_external_client', 'vless_client', 'xray', 'xray:portal', 'portal', 'enabled', 'running', 0, CURRENT_TIMESTAMP, NULL)
            """
        )
        connection.executemany(
            "UPDATE subjects SET metadata_json = json(?) WHERE subject_id = ?",
            [
                (json.dumps({"provider": "xray", "detail": {"client_id": "legacy-stepan", "client_uuid": "legacy-stepan", "email": "stepan@fwrouter.local", "enabled": True}}, ensure_ascii=False, sort_keys=True), "xray:legacy-stepan"),
                (json.dumps({"provider": "xray", "detail": {"client_id": "active-stepan", "client_uuid": "active-stepan", "email": "stepan@fwrouter.local", "enabled": True}}, ensure_ascii=False, sort_keys=True), "xray:active-stepan"),
                (json.dumps({"provider": "xray", "detail": {"client_id": "traffic-stepan", "client_uuid": "traffic-stepan", "email": "stepan@fwrouter.local", "enabled": True}}, ensure_ascii=False, sort_keys=True), "xray:traffic-stepan"),
                (json.dumps({"provider": "xray", "detail": {"client_id": "portal", "client_uuid": "portal", "email": "portal@fwrouter.local", "enabled": True}}, ensure_ascii=False, sort_keys=True), "xray:portal"),
            ],
        )

        connection.executemany(
            """INSERT INTO subjects (
                   subject_id, subject_type, subject_role, implementation_kind, stable_key,
                   display_name, desired_mode, runtime_state, is_active, metadata_json
               ) VALUES (?, 'explicit_external_client', ?, 'xray', ?, 'fixture', 'enabled', 'inactive', 0, ?)""",
            [
                ("broken", "vless_client", "broken", "{truncated"),
                ("unrelated", "unknown", "unrelated", '{"detail":{"email":"stepan@fwrouter.local"}}'),
            ],
        )

    dry_run = run_control_plane_maintenance(dry_run=True)
    assert dry_run["xray_subscription_shadows"]["candidates_count"] == 1
    assert dry_run["xray_subscription_shadows"]["soft_deleted_count"] == 0
    assert [row["subject_id"] for row in dry_run["xray_subscription_shadows"]["candidates"]] == ["xray:legacy-stepan"]

    result = run_control_plane_maintenance(dry_run=False)
    assert result["xray_subscription_shadows"]["candidates_count"] == 1
    assert result["xray_subscription_shadows"]["soft_deleted_count"] == 1

    with db_session() as connection:
        rows = connection.execute(
            """
            SELECT subject_id, is_deleted, metadata_json
            FROM subjects
            WHERE subject_id IN (
                'xray:legacy-stepan',
                'xray:active-stepan',
                'xray:traffic-stepan',
                'xray:portal'
            )
            ORDER BY subject_id
            """
        ).fetchall()

    by_subject = {row["subject_id"]: dict(row) for row in rows}
    assert by_subject["xray:legacy-stepan"]["is_deleted"] == 1
    assert by_subject["xray:active-stepan"]["is_deleted"] == 0
    assert by_subject["xray:traffic-stepan"]["is_deleted"] == 0
    assert by_subject["xray:portal"]["is_deleted"] == 0

    metadata = json.loads(by_subject["xray:legacy-stepan"]["metadata_json"])
    assert metadata["cleanup"]["reason"] == "xray_subscription_shadow"


def test_maintenance_cleanup_cli_emits_compact_one_line_summary(monkeypatch, capsys) -> None:
    calls = []
    monkeypatch.setattr(
        fwrouter_api_maintenance,
        "inspect_existing_database_schema",
        lambda: calls.append("schema") or {"ok": True, "status": "ok"},
    )
    monkeypatch.setattr(
        fwrouter_api_maintenance,
        "summarize_schema_state",
        lambda state: {"ok": True, "status": "ok"},
    )
    monkeypatch.setattr(
        fwrouter_api_maintenance,
        "run_control_plane_maintenance",
        lambda *, dry_run: calls.append("cleanup") or {
            "operational_logs": {"deleted_count": 2},
            "jobs_retention": {"deleted_jobs_count": 3},
            "verbose_details": {"bulky": ["x" * 1000]},
        },
    )
    monkeypatch.setattr(sys, "argv", ["fwrouter_api_maintenance", "cleanup"])

    fwrouter_api_maintenance.main()

    output = capsys.readouterr().out
    assert output.count("\n") == 1
    summary = json.loads(output)
    assert summary["event"] == "control_plane_maintenance_completed"
    assert summary["operational_logs_deleted"] == 2
    assert summary["jobs_deleted"] == 3
    assert "verbose_details" not in output
    assert calls == ["schema", "cleanup"]


def test_maintenance_cleanup_rejects_schema_drift_before_handler(monkeypatch, capsys) -> None:
    monkeypatch.setattr(
        fwrouter_api_maintenance,
        "inspect_existing_database_schema",
        lambda: {"ok": False, "status": "drift"},
    )
    monkeypatch.setattr(
        fwrouter_api_maintenance,
        "summarize_schema_state",
        lambda state: {"ok": False, "status": "drift"},
    )
    monkeypatch.setattr(
        fwrouter_api_maintenance,
        "run_control_plane_maintenance",
        lambda **kwargs: pytest.fail("cleanup must not run before schema admission"),
    )
    monkeypatch.setattr(sys, "argv", ["fwrouter_api_maintenance", "cleanup", "--dry-run"])

    with pytest.raises(SystemExit) as exc_info:
        fwrouter_api_maintenance.main()

    assert exc_info.value.code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["event"] == "control_plane_maintenance_rejected"
    assert payload["error"]["code"] == "DATABASE_SCHEMA_MISMATCH"


def test_schema_check_is_readonly_and_does_not_bootstrap(monkeypatch, capsys) -> None:
    calls = []
    monkeypatch.setattr(
        fwrouter_api_maintenance,
        "inspect_existing_database_schema",
        lambda: calls.append("inspect") or {"ok": True, "status": "ok"},
    )
    monkeypatch.setattr(
        fwrouter_api_maintenance,
        "summarize_schema_state",
        lambda state: {"ok": True, "status": "ok"},
    )
    monkeypatch.setattr(fwrouter_api_maintenance, "get_db_path", lambda: Path("/state/fwrouter.db"))
    monkeypatch.setattr(sys, "argv", ["fwrouter_api_maintenance", "schema-check"])

    fwrouter_api_maintenance.main()

    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["db_path"] == "/state/fwrouter.db"
    assert calls == ["inspect"]


def test_schema_check_with_missing_database_fails_closed_without_creating_it(monkeypatch, tmp_path: Path, capsys) -> None:
    _configure_env(monkeypatch, tmp_path / "missing-db-state")
    db_path = get_settings().paths.db_path
    assert not db_path.exists()
    monkeypatch.setattr(sys, "argv", ["fwrouter_api_maintenance", "schema-check"])

    with pytest.raises(SystemExit) as exc_info:
        fwrouter_api_maintenance.main()

    assert exc_info.value.code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "unavailable"
    assert payload["error"]["code"] == "DATABASE_UNAVAILABLE"
    assert not db_path.exists()


def test_cleanup_missing_database_fails_admission_without_cleanup(monkeypatch, tmp_path: Path, capsys) -> None:
    _configure_env(monkeypatch, tmp_path / "missing-db-state")
    db_path = get_settings().paths.db_path
    monkeypatch.setattr(sys, "argv", ["fwrouter_api_maintenance", "cleanup", "--dry-run"])
    monkeypatch.setattr(
        fwrouter_api_maintenance,
        "run_control_plane_maintenance",
        lambda **kwargs: pytest.fail("cleanup must not run without an existing compatible DB"),
    )

    with pytest.raises(SystemExit) as exc_info:
        fwrouter_api_maintenance.main()

    assert exc_info.value.code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["event"] == "control_plane_maintenance_rejected"
    assert payload["error"]["code"] == "DATABASE_UNAVAILABLE"
    assert not db_path.exists()


def test_rebuild_cli_requires_held_lifecycle_before_calling_rebuild_owner(monkeypatch, capsys) -> None:
    calls = []
    monkeypatch.setattr(
        fwrouter_api_maintenance,
        "rebuild_control_plane_database",
        lambda **kwargs: calls.append(kwargs) or {"ok": False, "stage": "resolve_snapshot"},
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["fwrouter_api_maintenance", "rebuild-db", "--file-path", "/snapshot.json"],
    )

    with pytest.raises(SystemExit) as exc_info:
        fwrouter_api_maintenance.main()

    assert exc_info.value.code == 1
    assert calls == []
    denied = json.loads(capsys.readouterr().out)
    assert denied["stage"] == "maintenance_admission"
    assert denied["error"]["code"] == "DATABASE_REBUILD_MAINTENANCE_CONTEXT_UNQUALIFIED"


def test_rebuild_cli_reports_unqualified_offline_context_as_failure(monkeypatch, tmp_path: Path, capsys) -> None:
    _configure_env(monkeypatch, tmp_path)
    monkeypatch.setattr(sys, "argv", [
        "fwrouter_api_maintenance", "rebuild-db", "--file-path", "missing.json",
    ])

    with pytest.raises(SystemExit) as exc_info:
        fwrouter_api_maintenance.main()

    assert exc_info.value.code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["stage"] == "maintenance_admission"
    assert payload["error"]["code"] == "DATABASE_REBUILD_MAINTENANCE_CONTEXT_UNQUALIFIED"


def test_run_api_preflight_receives_held_shared_lease_fd(monkeypatch) -> None:
    observed: dict[str, object] = {}

    def preflight(command, *, check, pass_fds):
        assert command == ["/usr/local/libexec/fwrouter/fwrouter-boot-preflight.sh"]
        assert check is False
        assert len(pass_fds) == 1
        fd = pass_fds[0]
        assert os.get_inheritable(fd)
        lock_path = (
            fwrouter_api_maintenance.DEFAULT_STATE_ROOT
            / "state" / "controlled-rollout" / ".maintenance.lock"
        )
        probe = os.open(lock_path, os.O_RDWR)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(probe)
        observed["fd"] = fd
        return SimpleNamespace(returncode=0)

    class ExecReached(Exception):
        pass

    def stop_at_exec(path, argv):
        observed["exec_path"] = path
        observed["exec_argv"] = argv
        raise ExecReached

    monkeypatch.setattr(fwrouter_api_maintenance.subprocess, "run", preflight)
    monkeypatch.setattr(fwrouter_api_maintenance.os, "execv", stop_at_exec)
    monkeypatch.setattr(sys, "argv", ["fwrouter_api_maintenance", "run-api"])

    with pytest.raises(ExecReached):
        fwrouter_api_maintenance.main()

    assert observed["exec_path"] == sys.executable
    assert observed["exec_argv"][:4] == [
        sys.executable, "-m", "uvicorn", "fwrouter_api.main:app",
    ]
    with pytest.raises(OSError):
        os.fstat(observed["fd"])


def test_run_api_preflight_rejection_closes_lease_without_exec(monkeypatch) -> None:
    observed: dict[str, object] = {}

    def reject_preflight(command, *, check, pass_fds):
        assert command == ["/usr/local/libexec/fwrouter/fwrouter-boot-preflight.sh"]
        assert check is False
        assert len(pass_fds) == 1
        observed["fd"] = pass_fds[0]
        return SimpleNamespace(returncode=23)

    def unexpected_exec(path, argv):
        pytest.fail("run-api must not exec uvicorn after host preflight rejection")

    monkeypatch.setattr(fwrouter_api_maintenance.subprocess, "run", reject_preflight)
    monkeypatch.setattr(fwrouter_api_maintenance.os, "execv", unexpected_exec)
    monkeypatch.setattr(sys, "argv", ["fwrouter_api_maintenance", "run-api"])

    assert fwrouter_api_maintenance.main() == 23
    with pytest.raises(OSError):
        os.fstat(observed["fd"])
