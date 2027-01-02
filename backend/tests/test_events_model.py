from __future__ import annotations

import json
import sqlite3

import pytest
from pydantic import ValidationError

from fwrouter_api.db.connection import db_session
from fwrouter_api.services.event_contract import EVENT_SCHEMA_VERSION, isolated_event_context
from fwrouter_api.services.event_history import upgrade_event_history
from fwrouter_api.services.events import (
    AuditEvent,
    DiagnosticEvent,
    OperationalEvent,
    _diagnostic_from_technical,
    get_event_by_id,
    list_recent_events,
    log_event,
    summarize_events,
)


def test_event_models_expose_expected_first_class_fields() -> None:
    audit = AuditEvent(
        event_id="audit-1",
        timestamp="2026-09-04T00:00:00+00:00",
        actor="user:admin",
        source="api",
        request_id="req-1",
        action="config_change",
        entity_type="module",
        entity_id="vpn",
        result="success",
        event_code="config_change",
    )
    operational = OperationalEvent(
        event_id="op-1",
        timestamp="2026-09-04T00:00:01+00:00",
        severity="warning",
        event_type="reconcile_drift",
        event_code="reconcile_drift",
        entity_type="routing",
        entity_id="global",
        job_id="job-1",
        apply_id="apply-1",
        reconcile_state="drift",
        message="Routing drift detected.",
    )
    diagnostic = DiagnosticEvent(
        event_id="diag-1",
        timestamp="2026-09-04T00:00:02+00:00",
        severity="debug",
        event_type="probe_result",
        event_code="probe_result",
        component="dataplane",
        message="Raw probe payload.",
    )

    assert audit.request_id == "req-1"
    assert operational.job_id == "job-1"
    assert operational.apply_id == "apply-1"
    assert diagnostic.component == "dataplane"
    assert operational.event_code == "reconcile_drift"


def test_typed_event_contract_requires_stable_event_code() -> None:
    with pytest.raises(ValidationError):
        OperationalEvent(
            event_id="missing-code", timestamp="2026-09-04T00:00:00Z",
            severity="warning", event_type="reconcile_drift", message="drift",
        )


def test_legacy_log_event_adapter_keeps_old_call_shape() -> None:
    event = log_event(
        event_type="apply_finished",
        message="Apply completed.",
        level="info",
        subject_id="lan:laptop",
        details={"job_id": "job-1", "apply_id": "apply-1", "result": "success"},
    )

    assert isinstance(event, OperationalEvent)
    assert event.entity_id == "lan:laptop"
    assert event.job_id == "job-1"
    assert event.apply_id == "apply-1"
    assert event.details["event_code_compatibility"] == "legacy_event_type"


@pytest.mark.parametrize("schema_version, expected_compat", [(1, True), (2, False)])
def test_technical_equal_code_compatibility_is_schema_gated(
    schema_version: int, expected_compat: bool
) -> None:
    event = _diagnostic_from_technical({
        "event_id": f"technical-v{schema_version}", "event_type": "probe_result",
        "event_code": "probe_result", "schema_version": schema_version,
        "severity": "info", "component": "probe", "message": "Probe",
    })
    assert isinstance(event, DiagnosticEvent)
    assert (event.details.get("event_code_compatibility") == "legacy_event_type") is expected_compat


def test_sqlite_history_upgrades_once_and_reads_by_stored_identity() -> None:
    from fwrouter_api.services.maintenance import _cleanup_expired_operational_logs

    with db_session() as connection:
        connection.executemany(
            """INSERT INTO operational_logs(event_id, event_type, message, details_json, created_at)
               VALUES (?, ?, 'fixture', ?, '2020-01-01 00:00:00')""",
            [
                ("audit-1", "mutation_set_global_mode_success",
                 json.dumps({"requested_by": "user:admin", "request_id": "req-1", "previous_value": False})),
                (None, "runtime_failed", "{}"), (None, "runtime_failed", "{}"),
                ("probe-1", "probe_result", None),
                ("unknown-1", "historical_notice", "{}"),
                ("bad", "mutation_failed", "{broken"),
                ("duplicate", "runtime_failed", '{"x":1,"x":2}'),
                ("invalid-code", "runtime_failed", '{"event_code":42}'),
                ("future", "runtime_failed", '{"schema_version":99}'),
            ],
        )
    assert upgrade_event_history() == {"updated": 5, "unconverted": 4}
    with isolated_event_context(request_id="reader-only"):
        recent = list_recent_events()
    audit, = recent["audit"]
    assert audit["actor"] == "user:admin" and audit["request_id"] == "req-1"
    assert audit["previous_value"] is False
    assert audit["event_id"] == "audit-1" and audit["schema_version"] == EVENT_SCHEMA_VERSION
    assert recent["diagnostic"][0]["event_id"] == "probe-1"
    ids = {e["event_id"] for e in recent["operational"] if e["event_code"] == "runtime_failed"}
    assert len(ids) == 2 and all(ids)
    assert all(e["request_id"] is None for e in recent["operational"])
    assert upgrade_event_history() == {"updated": 0, "unconverted": 0}
    assert {get_event_by_id(key)["details"]["event_id"] for key in ids} == ids
    with db_session() as connection:
        assert connection.execute("SELECT details_json FROM operational_logs WHERE event_id='bad'").fetchone()[0] == "{broken"
        report = _cleanup_expired_operational_logs(connection, cutoff="2025-01-01 00:00:00", dry_run=True)
        assert {r["event_id"] for r in report["candidates"]} == ids | {"probe-1"}


def test_event_history_rolls_back_rows_and_marker_on_failure(monkeypatch) -> None:
    with db_session() as connection:
        connection.executemany(
            "INSERT INTO operational_logs(event_id,event_type,message) VALUES (?, 'apply_failed','error')",
            [(None,), (None,)],
        )
    with monkeypatch.context() as patch:
        patch.setattr("fwrouter_api.services.event_history.uuid4", lambda: "collision")
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
            upgrade_event_history()
    with db_session() as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM operational_logs WHERE event_id IS NULL AND details_json IS NULL"
        ).fetchone()[0] == 2
    assert upgrade_event_history()["updated"] == 2


def test_summarize_events_returns_latest_operational_markers() -> None:
    summary = summarize_events(
        {
            "audit": [
                {
                    "event_id": "audit-1",
                    "timestamp": "2026-09-04T00:00:04+00:00",
                    "actor": "user",
                    "source": "api",
                    "request_id": None,
                    "action": "config_change",
                    "event_code": "config_change",
                    "entity_type": "module",
                    "entity_id": "vpn",
                    "result": "success",
                    "details": {},
                }
            ],
            "operational": [
                {
                    "event_id": "op-1",
                    "timestamp": "2026-09-04T00:00:03+00:00",
                    "severity": "error",
                    "event_type": "runtime_failed",
                    "event_code": "runtime_failed",
                    "entity_type": "vpn",
                    "entity_id": "vpn",
                    "reconcile_state": None,
                    "message": "Runtime failed.",
                    "details": {},
                },
                {
                    "event_id": "op-2",
                    "timestamp": "2026-09-04T00:00:02+00:00",
                    "severity": "warning",
                    "event_type": "reconcile_drift",
                    "event_code": "reconcile_drift",
                    "entity_type": "routing",
                    "entity_id": "global",
                    "reconcile_state": "drift",
                    "message": "Drift.",
                    "details": {},
                },
                {
                    "event_id": "op-3",
                    "timestamp": "2026-09-04T00:00:01+00:00",
                    "severity": "info",
                    "event_type": "apply_job_completed",
                    "event_code": "apply_completed",
                    "entity_type": "routing",
                    "entity_id": "global",
                    "reconcile_state": None,
                    "message": "Apply done.",
                    "details": {},
                },
            ],
            "diagnostic": [],
        }
    )

    assert summary.last_error and summary.last_error.event_type == "runtime_failed"
    assert summary.last_drift and summary.last_drift.event_type == "reconcile_drift"
    assert summary.last_apply and summary.last_apply.event_code == "apply_completed"
    assert summary.last_change and summary.last_change.event_id == "audit-1"
