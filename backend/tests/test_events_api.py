from __future__ import annotations

from fastapi.testclient import TestClient
import json
from pathlib import Path

from fwrouter_api.core.config import get_settings
from fwrouter_api.db import connection as db_connection
from fwrouter_api.main import create_app
from fwrouter_api.services.events import list_recent_events, write_audit_event, write_diagnostic_event
from fwrouter_api.services.events import safe_human_label, write_operational_event
from fwrouter_api.routes import events as events_route
from fwrouter_api.services import logs as logs_service
from fwrouter_api.services.logs import list_operational_logs, write_operational_log
from fwrouter_api.services.ordinary_event_read_model import project_recent_event_summary


def test_events_recent_endpoint_returns_audit_operational_and_diagnostic() -> None:
    write_audit_event(
        actor="user:admin",
        source="api",
        action="config_change",
        event_code="config_change",
        entity_type="module",
        entity_id="vpn",
        result="success",
    )
    write_operational_event(
        severity="warning",
        event_type="reconcile_drift",
        event_code="reconcile_drift",
        message="Routing drift.",
        entity_type="routing",
        entity_id="global",
        reconcile_state="drift",
    )
    write_diagnostic_event(
        component="dataplane",
        severity="debug",
        event_type="probe_result",
        event_code="probe_result",
        message="Probe payload.",
    )
    client = TestClient(create_app(enable_startup_tasks=False))

    response = client.get("/api/v2/events/recent")

    assert response.status_code == 200
    payload = response.json()
    assert payload["audit"][0]["action"] == "config_change"
    assert payload["audit"][0]["event_code"] == "config_change"
    assert payload["audit"][0]["schema_version"] == 2
    assert payload["operational"][0]["event_type"] == "reconcile_drift"
    assert payload["operational"][0]["event_code"] == "reconcile_drift"
    assert payload["operational"][0]["schema_version"] == 2
    assert payload["diagnostic"][0]["event_type"] == "probe_result"
    assert payload["summary"]["last_drift"]["event_type"] == "reconcile_drift"


def test_safe_human_label_rejects_url_token_and_opaque_identity() -> None:
    assert safe_human_label("MacBook Air — Afonin") == "MacBook Air — Afonin"
    assert safe_human_label("https://example.test/client/token") is None
    assert safe_human_label("private-token-alias") is None
    assert safe_human_label("123e4567-e89b-12d3-a456-426614174000") is None


def test_events_recent_endpoint_filters_type_and_entity_id() -> None:
    write_operational_event(
        severity="error",
        event_type="runtime_failed",
        event_code="runtime_failed",
        message="VPN failed.",
        entity_type="vpn",
        entity_id="vpn",
    )
    write_operational_event(
        severity="warning",
        event_type="reconcile_drift",
        event_code="reconcile_drift",
        message="Routing drift.",
        entity_type="routing",
        entity_id="global",
    )
    client = TestClient(create_app(enable_startup_tasks=False))

    response = client.get("/api/v2/events/recent?type=operational&entity_id=vpn")

    assert response.status_code == 200
    payload = response.json()
    assert payload["audit"] == []
    assert payload["diagnostic"] == []
    assert len(payload["operational"]) == 1
    assert payload["operational"][0]["entity_id"] == "vpn"


def test_event_category_filter_is_applied_before_limit() -> None:
    audit = write_audit_event(
        actor="admin", source="api", action="preferences_changed",
        event_code="server.preferences_changed", entity_type="server", entity_id="srv-category",
        previous_value={"vpn_auto": False}, new_value={"vpn_auto": True},
        details={"changed_fields": ["vpn_auto"]},
    )
    write_operational_event(
        severity="info", event_type="routine_status", event_code="routine_status",
        message="newer diagnostic", details={"event_category": "diagnostic"},
    )
    with db_connection.db_session() as connection:
        connection.execute("UPDATE operational_logs SET created_at = '2026-09-29 00:00:00' WHERE event_id = ?", (audit.event_id,))
        connection.execute("UPDATE operational_logs SET created_at = '2026-09-29 00:01:00' WHERE event_type = 'routine_status'")

    client = TestClient(create_app(enable_startup_tasks=False))
    payload = client.get("/api/v2/events/recent?type=audit&limit=1").json()

    assert len(payload["audit"]) == 1
    assert payload["audit"][0]["event_code"] == "server.preferences_changed"
    assert payload["operational"] == []
    assert payload["diagnostic"] == []


def test_events_summary_view_preserves_individual_ids_without_bulky_details() -> None:
    for index in (1, 2):
        write_operational_event(
            severity="warning", event_type="runtime_failed", event_code="runtime_failed",
            message="Runtime failed", entity_type="vpn", entity_id="vpn",
            details={"error_code": "RUNTIME_TIMEOUT", "provider_payload": "x" * 10000, "workflow_id": "flow-1"},
        )
    client = TestClient(create_app(enable_startup_tasks=False))

    payload = client.get("/api/v2/events/recent?view=summary").json()

    rows = [item for item in payload["operational"] if item.get("event_type") == "runtime_failed"]
    assert len(rows) == 2
    assert len({item["event_id"] for item in rows}) == 2
    assert all(item["details"]["error_code"] == "RUNTIME_TIMEOUT" for item in rows)
    assert all("provider_payload" not in item["details"] for item in rows)
    assert "summary" not in payload


def test_events_summary_only_exposes_safe_entity_aliases(monkeypatch) -> None:
    monkeypatch.setattr(events_route, "list_recent_events", lambda **_: {
        "audit": [],
        "operational": [
            {"event_id": "safe", "entity_id": "subject:uuid-1", "details": {"display_name": "NikitaPlus"}},
            {"event_id": "secret", "entity_id": "subject:uuid-2", "details": {"alias": "https://example.test/s/private-token"}},
            {"event_id": "opaque", "entity_id": "subject:uuid-3", "display_name": "a" * 40},
            {"event_id": "generated", "entity_id": "subject:uuid-4", "alias": "fwrouter-e2e-1789020266"},
            {"event_id": "credential", "entity_id": "subject:uuid-5", "display_name": "subscription token secret"},
        ],
        "diagnostic": [],
    })

    payload = events_route.list_recent_events_endpoint(view="summary")
    rows = payload["operational"]
    assert rows[0]["entity_label"] == "NikitaPlus"
    assert "entity_label" not in rows[1]
    assert "entity_label" not in rows[2]
    assert "entity_label" not in rows[3]
    assert "entity_label" not in rows[4]
    assert all(row["entity_id"].startswith("subject:") for row in rows)


def test_summary_projection_exact_shape_keeps_missing_label_and_redacts_attribution(monkeypatch) -> None:
    monkeypatch.setattr(events_route, "list_recent_events", lambda **kwargs: {
        "audit": [{
            "event_id": "summary-shape-1",
            "timestamp": "2026-10-01T00:00:00Z",
            "severity": "info",
            "event_type": "client.mode_changed",
            "event_code": "client.mode_changed",
            "component": "api",
            "actor": "user:operator",
            "source": "api",
            "action": "client.mode_changed",
            "entity_id": "subject:missing",
            "details": {
                "entity_label": "https://example.test/private-token",
                "changed_fields": ["mode"],
                "private_payload": "must-not-survive",
                "actor_attribution": {
                    "api_identity": {"token": "must-not-survive"},
                    "source": "fixture",
                },
            },
        }],
        "operational": [],
        "diagnostic": [],
    })

    payload = events_route.list_recent_events_endpoint(view="summary")

    assert payload == {
        "audit": [{
            "event_id": "summary-shape-1",
            "timestamp": "2026-10-01T00:00:00Z",
            "severity": "info",
            "event_type": "client.mode_changed",
            "event_code": "client.mode_changed",
            "component": "api",
            "actor": "user:operator",
            "source": "api",
            "action": "client.mode_changed",
            "entity_type": "subject",
            "entity_id": "subject:missing",
            "entity_label_source": "missing",
            "details": {"changed_fields": ["mode"]},
        }],
        "operational": [],
        "diagnostic": [],
    }


def test_recent_events_query_defaults_and_validation_are_transport_owned() -> None:
    client = TestClient(create_app(enable_startup_tasks=False))

    default_response = client.get("/api/v2/events/recent")
    invalid_response = client.get("/api/v2/events/recent?type=unknown")
    invalid_view_response = client.get("/api/v2/events/recent?view=unknown")
    invalid_limit_response = client.get("/api/v2/events/recent?limit=0")
    oversized_limit_response = client.get("/api/v2/events/recent?limit=501")

    assert default_response.status_code == 200
    assert set(default_response.json()) == {"audit", "operational", "diagnostic", "summary"}
    assert invalid_response.status_code == 422
    assert invalid_view_response.status_code == 422
    assert invalid_limit_response.status_code == 422
    assert oversized_limit_response.status_code == 422


def test_summary_label_lookups_keep_their_existing_id_and_pair_bounds(monkeypatch) -> None:
    connects: list[None] = []
    selects: list[str] = []
    original_connect = db_connection.connect

    def traced_connect():
        connection = original_connect()
        connects.append(None)
        connection.set_trace_callback(
            lambda statement: selects.append(statement)
            if statement.lstrip().upper().startswith("SELECT ") else None
        )
        return connection

    monkeypatch.setattr(db_connection, "connect", traced_connect)
    server_ids = [f"server-{index:04d}" for index in range(1005)]
    events = {
        "audit": [{
            "event_code": "server.preferences_changed",
            "entity_type": "server",
            "entity_id": server_id,
        } for server_id in server_ids] + [{
            "event_code": "client.mode_changed",
            "entity_type": "subject",
            "entity_id": f"subject-{index:04d}",
        } for index in range(1005)],
        "operational": [{
            "event_type": "logical_member_health_transition",
            "details": {"logical_server_id": "logical", "member_id": f"member-{index:04d}"},
        } for index in range(405)],
        "diagnostic": [],
    }
    monkeypatch.setattr(events_route, "list_recent_events", lambda **_: events)

    events_route.list_recent_events_endpoint(view="summary")

    assert len(connects) == 2
    assert len(selects) == 3
    assert "FROM servers" in selects[0]
    assert selects[0].count("'") == 2000
    assert "server-0000" in selects[0] and "server-0999" in selects[0]
    assert "server-1000" not in selects[0]
    assert "FROM subjects" in selects[1]
    assert selects[1].count("'") == 2002
    assert "subject-0000" in selects[1] and "subject-0999" in selects[1]
    assert "subject-1000" not in selects[1]
    assert "FROM logical_server_members" in selects[2]
    assert selects[2].count("'") == 1600
    assert "member-0000" in selects[2] and "member-0399" in selects[2]
    assert "member-0400" not in selects[2]


def test_summary_label_query_failure_propagates_without_fabricated_response(monkeypatch) -> None:
    import pytest

    monkeypatch.setattr(
        db_connection, "connect",
        lambda: (_ for _ in ()).throw(RuntimeError("isolated lookup failure")),
    )
    monkeypatch.setattr(events_route, "list_recent_events", lambda **_: {
        "audit": [{"entity_type": "server", "entity_id": "server-1"}],
        "operational": [],
        "diagnostic": [],
    })

    with pytest.raises(RuntimeError, match="isolated lookup failure"):
        events_route.list_recent_events_endpoint(view="summary")


def test_events_summary_exposes_only_safe_member_status_enums(monkeypatch) -> None:
    monkeypatch.setattr(events_route, "list_recent_events", lambda **_: {
        "audit": [],
        "operational": [
            {"event_id": "safe-transition", "event_code": "HEALTH_MEMBER_STATE_CHANGED", "details": {"old_status": "failed", "new_status": "healthy"}},
            {"event_id": "unsafe-transition", "event_code": "HEALTH_MEMBER_STATE_CHANGED", "details": {"old_status": "secret-token-value", "new_status": "healthy"}},
            {"event_id": "unrelated-transition", "event_code": "unrelated.changed", "details": {"old_status": "failed", "new_status": "healthy"}},
            {"event_id": "malformed-details", "event_code": "HEALTH_MEMBER_STATE_CHANGED", "details": ["not", "an", "object"]},
        ],
        "diagnostic": [],
    })

    rows = events_route.list_recent_events_endpoint(view="summary")["operational"]

    assert rows[0]["details"] == {"old_status": "failed", "new_status": "healthy"}
    assert rows[1]["details"] == {"new_status": "healthy"}
    assert rows[2]["details"] == {}
    assert rows[3]["details"] == {}


def test_summary_infers_stable_audit_entity_and_sanitizes_alias_snapshots(monkeypatch) -> None:
    with db_connection.db_session() as connection:
        connection.execute(
            "INSERT INTO servers (server_id, server_name, inventory_state) VALUES ('legacy-server-id', 'Edge Europe', 'active')"
        )
    monkeypatch.setattr(events_route, "list_recent_events", lambda **_: {
        "audit": [
            {
                "event_id": "legacy-server-preferences",
                "event_code": "server.preferences_changed",
                "entity_id": "legacy-server-id",
                "details": {"previous_value": {"vpn_auto": False}, "new_value": {"vpn_auto": True}},
            },
            {
                "event_id": "unsafe-alias-history",
                "event_code": "client.alias_changed",
                "entity_type": "subject",
                "entity_id": "subject:opaque-id",
                "details": {
                    "previous_value": {"alias_present": True, "alias_label": "Safe old name"},
                    "new_value": {"alias_present": True, "alias_label": "https://example.test/token"},
                },
            },
        ],
        "operational": [],
        "diagnostic": [],
    })

    rows = events_route.list_recent_events_endpoint(view="summary")["audit"]

    assert rows[0]["entity_type"] == "server"
    assert rows[0]["entity_label"] == "Edge Europe"
    assert rows[0]["entity_label_source"] == "current"
    assert rows[1]["details"]["previous_value"]["alias_label"] == "Safe old name"
    assert "alias_label" not in rows[1]["details"]["new_value"]


def test_event_label_snapshot_precedes_current_server_name(monkeypatch) -> None:
    with db_connection.db_session() as connection:
        connection.execute(
            "INSERT INTO servers (server_id, server_name, inventory_state) VALUES ('snapshot-source-server', 'Current Name', 'active')"
        )
    monkeypatch.setattr(events_route, "list_recent_events", lambda **_: {
        "audit": [{
            "event_id": "server-snapshot", "event_code": "server.preferences_changed",
            "entity_type": "server", "entity_id": "snapshot-source-server",
            "details": {"entity_label": "Event Time Name"},
        }],
        "operational": [], "diagnostic": [],
    })

    event = events_route.list_recent_events_endpoint(view="summary")["audit"][0]

    assert event["entity_label"] == "Event Time Name"
    assert event["entity_label_source"] == "event_snapshot"


def test_summary_exposes_changed_fields_and_safe_membership_objects(monkeypatch) -> None:
    with db_connection.db_session() as connection:
        connection.executemany(
            "INSERT INTO servers (server_id, server_name, inventory_state) VALUES (?, ?, 'active')",
            [("journal-added-id", "Edge Europe"), ("journal-removed-id", "Edge West")],
        )
    monkeypatch.setattr(events_route, "list_recent_events", lambda **_: {
        "audit": [{
            "event_id": "membership-audit",
            "event_code": "server.vpn_auto_membership_changed",
            "event_class": "audit",
            "entity_type": "server_assignment",
            "entity_id": "vpn-auto",
            "previous_value": {"server_ids": ["journal-removed-id"]},
            "new_value": {"server_ids": ["journal-added-id"]},
            "details": {"changed_fields": ["vpn_auto"], "changed_count": 2},
        }],
        "operational": [],
        "diagnostic": [],
    })

    event = events_route.list_recent_events_endpoint(view="summary")["audit"][0]

    assert event["details"]["changed_fields"] == ["vpn_auto"]
    assert event["details"]["objects_added"] == ["Edge Europe"]
    assert event["details"]["objects_removed"] == ["Edge West"]
    assert "journal-added-id" not in str(event["details"])
    assert "journal-removed-id" not in str(event["details"])


def test_membership_event_snapshot_survives_server_rename_and_delete() -> None:
    with db_connection.db_session() as connection:
        connection.executemany(
            "INSERT INTO servers (server_id, server_name, inventory_state) VALUES (?, ?, 'active')",
            [("snapshot-added-id", "Snapshot Added"), ("snapshot-removed-id", "Snapshot Removed")],
        )
        event = write_audit_event(
            actor="admin", source="api", action="vpn_auto_membership_changed",
            event_code="server.vpn_auto_membership_changed", entity_type="server_assignment",
            entity_id="vpn-auto", previous_value={"server_ids": ["snapshot-removed-id"]},
            new_value={"server_ids": ["snapshot-added-id"]}, connection=connection,
        )
    with db_connection.db_session() as connection:
        connection.execute("UPDATE servers SET server_name = 'Renamed' WHERE server_id = 'snapshot-added-id'")
        connection.execute("DELETE FROM servers WHERE server_id = 'snapshot-removed-id'")
    client = TestClient(create_app(enable_startup_tasks=False))

    summary = client.get("/api/v2/events/recent?type=audit&view=summary").json()
    projected = next(item for item in summary["audit"] if item["event_id"] == event.event_id)

    assert projected["details"]["objects_added"] == ["Snapshot Added"]
    assert projected["details"]["objects_removed"] == ["Snapshot Removed"]
    assert projected["details"]["objects_label_source"] == "event_snapshot"
    assert "snapshot-added-id" not in json.dumps(projected["details"])


def test_summary_only_exposes_allowlisted_job_type(monkeypatch) -> None:
    monkeypatch.setattr(events_route, "list_recent_events", lambda **_: {
        "audit": [],
        "operational": [{
            "event_id": "known-job", "event_type": "job_handler_exception",
            "details": {"job_type": "subscription_refresh", "error": "traceback / secret text"},
        }, {
            "event_id": "unknown-job", "event_type": "job_handler_exception",
            "details": {"job_type": "arbitrary_custom_job", "error": "traceback / secret text"},
        }],
        "diagnostic": [],
    })

    rows = events_route.list_recent_events_endpoint(view="summary")["operational"]

    assert rows[0]["details"]["job_type"] == "subscription_refresh"
    assert "error" not in rows[0]["details"]
    assert "job_type" not in rows[1]["details"]


def test_auto_switch_summary_exposes_safe_event_time_transition(monkeypatch) -> None:
    monkeypatch.setattr(events_route, "list_recent_events", lambda **_: {
        "audit": [], "diagnostic": [],
        "operational": [{
            "event_id": "auto-switch", "event_type": "vpn_auto_server_switched",
            "event_code": "vpn_auto_server_switched",
            "details": {
                "active_before": "internal-id-a", "active_after": "internal-id-b",
                "previous_value": {"server_id": "internal-id-a", "server_label": "Old Server"},
                "new_value": {"server_id": "internal-id-b", "server_label": "New Server"},
                "reason_code": "watchdog_failover", "result": "success", "source": "selector",
                "requested_by": "admin:operator",
            },
        }],
    })

    event = events_route.list_recent_events_endpoint(view="summary")["operational"][0]

    assert event["details"]["previous_value"] == {"server_label": "Old Server"}
    assert event["details"]["new_value"] == {"server_label": "New Server"}
    assert event["details"]["reason_code"] == "watchdog_failover"
    assert event["details"]["result"] == "success"
    assert event["details"]["source"] == "selector"
    assert event["actor"] == "admin:operator"
    assert event["actor_attribution"] == "caller_supplied_unverified"
    assert "requested_by" not in event["details"]
    assert "internal-id" not in json.dumps(event)


def test_exact_event_lookup_reads_sqlite_event_outside_recent_window() -> None:
    old = write_audit_event(
        actor="admin", source="api", action="old_change", event_code="config_change",
        entity_type="configuration", entity_id="old-event", details={"evidence": {"nested": "retained"}},
    )
    with db_connection.db_session() as connection:
        connection.execute(
            "UPDATE operational_logs SET created_at = '2020-01-01 00:00:00' WHERE event_id = ?",
            (old.event_id,),
        )
    write_audit_event(actor="admin", source="api", action="new_change", event_code="config_change")
    client = TestClient(create_app(enable_startup_tasks=False))

    recent = client.get("/api/v2/events/recent?type=audit&limit=1").json()
    exact = client.get(f"/api/v2/events/{old.event_id}").json()

    assert all(item["event_id"] != old.event_id for item in recent["audit"])
    assert exact["found"] is True
    assert exact["event_id"] == old.event_id
    assert exact["event"]["details"]["evidence"] == {"nested": "retained"}
    assert exact["event"]["details"]["record_source"] == "operational_sqlite"

    with db_connection.db_session() as connection:
        connection.execute(
            """INSERT INTO operational_logs (event_id, level, event_type, message, details_json, created_at)
               VALUES (NULL, 'warning', 'legacy_runtime_failed', 'Old legacy failure', '{}', '2019-01-01 00:00:00')"""
        )
    from fwrouter_api.services.event_history import upgrade_event_history

    assert upgrade_event_history()["updated"] == 1
    migrated = next(
        item for item in list_recent_events(event_category="operational")["operational"]
        if item["event_type"] == "legacy_runtime_failed"
    )
    recovered = client.get(f"/api/v2/events/{migrated['event_id']}").json()
    assert recovered["found"] is True
    assert recovered["event"]["event_id"] == migrated["event_id"]
    assert recovered["event"]["details"]["record_source"] == "operational_sqlite"


def test_exact_event_lookup_reads_technical_jsonl_and_legacy_deterministic_id() -> None:
    event = write_diagnostic_event(
        component="exact-lookup", severity="warning", event_type="legacy_technical_probe",
        event_code="legacy_technical_probe", message="Probe", details={"nested": {"evidence": "kept"}},
    )
    client = TestClient(create_app(enable_startup_tasks=False))
    full = client.get(f"/api/v2/events/{event.event_id}").json()
    assert full["found"] is True
    assert full["event"]["details"]["nested"] == {"evidence": "kept"}
    assert full["event"]["details"]["record_source"] == "technical_jsonl"

    path = get_settings().paths.technical_log_dir / "legacy-ids.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({
            "timestamp": "2020-01-01T00:00:00Z", "severity": "info",
            "event_type": "legacy_jsonl_without_id", "component": "legacy-ids",
            "message": "Legacy event", "details": {"nested": "legacy"},
        }) + "\n")
    legacy = next(
        item for item in list_recent_events(event_category="diagnostic")["diagnostic"]
        if item["event_type"] == "legacy_jsonl_without_id"
    )
    recovered = client.get(f"/api/v2/events/{legacy['event_id']}").json()
    assert recovered["found"] is True
    assert recovered["event"]["event_id"] == legacy["event_id"]
    assert recovered["event"]["details"]["record_source"] == "technical_jsonl"


def test_operational_log_write_constructs_committed_row_without_readback_select(monkeypatch) -> None:
    counts: dict[str, int] = {}
    original_connect = db_connection.connect

    def traced_connect():
        connection = original_connect()

        def trace(statement: str) -> None:
            kind = statement.lstrip().split(None, 1)[0].split("(", 1)[0].upper() if statement.strip() else "EMPTY"
            counts[kind] = counts.get(kind, 0) + 1

        connection.set_trace_callback(trace)
        return connection

    monkeypatch.setattr(db_connection, "connect", traced_connect)
    event = write_operational_log(
        event_id="pass1-log-readback-free",
        timestamp="2026-10-08T12:34:56.789Z",
        event_type="pass1_log_fixture",
        message="Committed event.",
        subject_id="fixture:1",
        details={"event_code": "pass1.log_fixture", "sequence": 7, "password": "fixture-secret"},
    )

    assert event["event_id"] == "pass1-log-readback-free"
    assert event["created_at"] == "2026-10-08 12:34:56"
    assert event["details"]["sequence"] == 7
    assert event["details"]["password"] == "[REDACTED]"
    assert "fixture-secret" not in get_settings().paths.operational_events_path.read_text(encoding="utf-8")
    assert counts.get("INSERT") == 1
    assert counts.get("SELECT", 0) == 0
    assert counts.get("COMMIT") == 1
    assert list_operational_logs(limit=1, event_type="pass1_log_fixture")[0] == event


def test_operational_log_event_id_conflict_does_not_append_second_jsonl_record() -> None:
    import sqlite3

    target = get_settings().paths.operational_events_path
    event = write_operational_log(
        event_id="pass1-log-unique-conflict",
        event_type="pass1_log_conflict",
        message="First event.",
        details={"event_code": "pass1.log_conflict"},
    )
    before = target.read_bytes()

    try:
        write_operational_log(
            event_id="pass1-log-unique-conflict",
            event_type="pass1_log_conflict",
            message="Duplicate event.",
            details={"event_code": "pass1.log_conflict"},
        )
    except sqlite3.IntegrityError:
        pass
    else:
        raise AssertionError("expected the operational event primary-key conflict")

    assert target.read_bytes() == before
    assert list_operational_logs(limit=2, event_type="pass1_log_conflict") == [event]


def test_operational_log_commit_failure_does_not_append_jsonl(monkeypatch) -> None:
    original_session = logs_service.db_session
    target = get_settings().paths.operational_events_path
    before = target.read_bytes() if target.exists() else b""

    from contextlib import contextmanager

    @contextmanager
    def failed_commit():
        with original_session() as connection:
            yield connection
            raise RuntimeError("injected commit failure")

    monkeypatch.setattr(logs_service, "db_session", failed_commit)
    try:
        write_operational_log(
            event_id="pass1-log-failed-commit",
            event_type="pass1_log_fixture",
            message="Must not appear before commit.",
            details={"event_code": "pass1.log_fixture"},
        )
    except RuntimeError as exc:
        assert str(exc) == "injected commit failure"
    else:
        raise AssertionError("expected the injected commit failure")

    assert (target.read_bytes() if target.exists() else b"") == before


def test_read_only_label_and_system_schema_reads_preserve_database_file_state(monkeypatch) -> None:
    import stat

    from fwrouter_api.routes import system as system_route

    path = get_settings().paths.db_path
    path.chmod(0o640)
    path.parent.chmod(0o750)
    monkeypatch.setattr(system_route, "build_system_summary", lambda *, schema_state: {"schema": schema_state})

    project_recent_event_summary({
        "audit": [{
            "event_code": "server.preferences_changed",
            "entity_type": "server",
            "entity_id": "server-not-in-fixture",
        }],
        "operational": [],
        "diagnostic": [],
    })
    response = system_route.system_summary()

    assert response.ok is True
    assert stat.S_IMODE(path.stat().st_mode) == 0o640
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o750
    assert not Path(f"{path}-wal").exists()
    assert not Path(f"{path}-shm").exists()
    import sqlite3
    with sqlite3.connect(f"{path.absolute().as_uri()}?mode=ro", uri=True) as connection:
        assert connection.execute("PRAGMA journal_mode").fetchone()[0].lower() == "delete"
