from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from fwrouter_api.db.connection import db_session
from fwrouter_api.main import create_app
from fwrouter_api.routes.events import list_recent_events_endpoint
from fwrouter_api.services.apply_orchestrator_commits import (
    _commit_global_mode,
    _commit_global_server_mode,
    _commit_selective_default,
    _stage_subject_admin_mode,
)
from fwrouter_api.services.apply_orchestrator_results import _log_mutation_result
from fwrouter_api.services.events import create_event_context, list_recent_events as list_recent_events, write_audit_event
from fwrouter_api.services.event_contract import reset_event_context, set_event_context
from fwrouter_api.services.modules import set_module_desired_state, set_module_lifecycle_mode
from fwrouter_api.services import server_preferences
from fwrouter_api.services.server_preferences import update_server_preferences
from fwrouter_api.services.server_subject_overrides import clear_subject_server_override, set_subject_server_override
from fwrouter_api.services.subjects import update_subject_alias
from fwrouter_api.services.rules_state_readmodel import save_manual_draft
from fwrouter_api.services.rules_state_metadata import mark_rules_job_success
from fwrouter_api.services.rules_state_store import get_rules_state
from fwrouter_api.services.server_global_selection import clear_global_fixed_server, set_global_fixed_server
from fwrouter_api.adapters.xray import XrayApplyResult
from fwrouter_api.services import xray_clients


def _insert_subject(subject_id: str, *, alias: str | None = None) -> None:
    with db_session() as connection:
        connection.execute(
            """
            INSERT INTO subjects (
                subject_id, subject_type, subject_role, implementation_kind,
                stable_key, display_name, alias, desired_mode, applied_mode,
                is_active, is_deleted
            ) VALUES (?, 'lan', 'lan_client', 'native', ?, ?, ?, 'global', 'global', 1, 0)
            """,
            (subject_id, subject_id, subject_id, alias),
        )


def _audit_rows(event_code: str) -> list[dict[str, object]]:
    with db_session() as connection:
        rows = connection.execute(
            "SELECT event_id, subject_id, level, event_type, details_json FROM operational_logs ORDER BY created_at DESC"
        ).fetchall()
    matching = []
    for row in rows:
        details = json.loads(row["details_json"] or "{}")
        if details.get("event_code") == event_code:
            matching.append({"event_id": row["event_id"], "subject_id": row["subject_id"], "level": row["level"], "event_type": row["event_type"], "details": details})
    return matching


def _audit_summary_by_id(rows: list[dict[str, object]]) -> dict[str, dict]:
    summary = list_recent_events_endpoint(type="audit", limit=100, view="summary")
    audit = summary["audit"]
    assert isinstance(audit, list)
    expected_ids = {row["event_id"] for row in rows}
    matched = [event for event in audit if event["event_id"] in expected_ids]
    assert len(matched) == len(rows)
    by_id = {event["event_id"]: event for event in matched}
    assert by_id.keys() == expected_ids
    return by_id


def _event_rows(event_code: str) -> list[dict[str, object]]:
    with db_session() as connection:
        rows = connection.execute(
            "SELECT event_id, level, event_type, message, details_json FROM operational_logs ORDER BY created_at DESC"
        ).fetchall()
    return [
        {
            "event_id": row["event_id"],
            "level": row["level"],
            "event_type": row["event_type"],
            "message": row["message"],
            "details": json.loads(row["details_json"] or "{}"),
        }
        for row in rows
        if json.loads(row["details_json"] or "{}").get("event_code") == event_code
    ]


def test_typed_audit_writer_sanitizes_actor_and_values_and_rolls_back_atomically() -> None:
    with pytest.raises(RuntimeError):
        with db_session() as connection:
            write_audit_event(
                actor="https://example.invalid/token=do-not-store",
                actor_attribution="caller_supplied",
                source="api",
                action="preferences_changed",
                event_code="server.preferences_changed",
                entity_type="server",
                entity_id="server-1",
                previous_value={"mode": "direct", "password": "secret-value"},
                new_value={"mode": "vpn", "private_key": "private-value"},
                context=create_event_context(request_id="req-audit-1", job_id="job-audit-1"),
                connection=connection,
            )
            raise RuntimeError("force transaction rollback")

    assert _audit_rows("server.preferences_changed") == []

    event = write_audit_event(
        actor="pytest:admin",
        actor_attribution="caller_supplied",
        source="api",
        action="preferences_changed",
        event_code="server.preferences_changed",
        entity_type="server",
        entity_id="server-1",
        previous_value={"mode": "direct", "password": "secret-value"},
        new_value={"mode": "vpn", "private_key": "private-value"},
        context=create_event_context(request_id="req-audit-2", job_id="job-audit-2"),
    )

    row = _audit_rows("server.preferences_changed")[0]
    serialized = json.dumps(row["details"])
    assert row["level"] == "info"
    assert event.actor == "pytest:admin"
    assert event.actor_attribution == "caller_supplied"
    assert event.request_id == "req-audit-2"
    assert event.job_id == "job-audit-2"
    assert event.details["event_category"] == "audit"
    assert "secret-value" not in serialized
    assert "private-value" not in serialized
    assert "https://example.invalid" not in serialized


def test_typed_audit_writer_fingerprints_xray_subject_ids_everywhere() -> None:
    raw_client_id = "client-uuid-that-is-a-subscription-token"
    event = write_audit_event(
        actor="pytest",
        actor_attribution="caller_supplied",
        source="api",
        action="mode_changed",
        event_code="client.mode_changed",
        entity_type="subject",
        entity_id=f"xray:{raw_client_id}",
        previous_value={"client_id": raw_client_id, "desired_mode": "global"},
        new_value={"desired_mode": "vpn"},
        details={"subject_id": f"xray:{raw_client_id}"},
    )

    row = next(item for item in _audit_rows("client.mode_changed") if item["event_id"] == event.event_id)
    serialized = json.dumps(row["details"])
    assert raw_client_id not in serialized
    assert event.entity_id.startswith("xray-client:")
    assert row["subject_id"] == event.entity_id
    assert row["details"]["entity_id"] == event.entity_id
    assert row["details"]["previous_value"]["client_id"] == "[REDACTED]"


def test_subject_alias_audit_is_atomic_safe_and_skips_noop() -> None:
    _insert_subject("lan:audit-alias", alias="Old name")

    update_subject_alias(
        "lan:audit-alias",
        "New name",
        requested_by="pytest",
    )
    update_subject_alias(
        "lan:audit-alias",
        "New name",
        requested_by="pytest",
    )

    rows = _audit_rows("client.alias_changed")
    assert len(rows) == 1
    assert rows[0]["level"] == "info"
    assert rows[0]["details"]["actor_attribution"] == "caller_supplied"
    assert rows[0]["details"]["previous_value"] == {"alias_present": True, "alias_label": "Old name"}
    assert rows[0]["details"]["new_value"] == {"alias_present": True, "alias_label": "New name"}
    assert rows[0]["details"]["entity_label"] == "New name"


def test_guarded_lan_alias_checks_exact_base_before_audit(monkeypatch) -> None:
    from fwrouter_api.services import subjects
    from fwrouter_api.services.subject_inventory import _structured_lan_records, _upsert_subject

    lan, = _structured_lan_records([{"mac": "02:11:22:33:44:55"}])
    _upsert_subject(lan)
    with db_session() as connection:
        connection.execute("UPDATE subjects SET alias = ' Desk ' WHERE subject_id = ?", (lan.subject_id,))

    for stale in (None, "", "Desk"):
        with pytest.raises(subjects.SubjectAliasRejected, match="SUBJECT_ALIAS_CONFLICT"):
            update_subject_alias(lan.subject_id, "Office", expected_alias=stale)
    assert not _audit_rows("client.alias_changed")
    monkeypatch.setattr(subjects, "get_subject", lambda *_: pytest.fail("post-commit readback"))
    update_subject_alias(lan.subject_id, "Office", expected_alias=" Desk ")
    retry = update_subject_alias(lan.subject_id, "Office", expected_alias=" Desk ")
    assert retry["alias"] == "Office" and len(_audit_rows("client.alias_changed")) == 1

    def fail_audit(**kwargs):
        raise RuntimeError("audit failure")

    monkeypatch.setattr(subjects, "write_audit_event", fail_audit)
    with pytest.raises(RuntimeError, match="audit failure"):
        update_subject_alias(lan.subject_id, None, expected_alias="Office")
    with db_session() as connection:
        assert connection.execute("SELECT alias FROM subjects WHERE subject_id = ?", (lan.subject_id,)).fetchone()[0] == "Office"


def test_subject_alias_audit_omits_unsafe_alias_snapshots() -> None:
    unsafe_aliases = [
        "https://example.test/client/token",
        "access token secret",
        "123e4567-e89b-12d3-a456-426614174000",
    ]
    for index, alias in enumerate(unsafe_aliases):
        subject_id = f"lan:audit-alias-unsafe-{index}"
        _insert_subject(subject_id, alias="Safe old name")
        update_subject_alias(subject_id, alias, requested_by="pytest")
        [row] = [row for row in _audit_rows("client.alias_changed") if row["subject_id"] == subject_id]
        assert row["details"]["previous_value"]["alias_label"] == "Safe old name"
        assert "alias_label" not in row["details"]["new_value"]
        assert "entity_label" not in row["details"]
        assert alias not in json.dumps(row["details"])


def test_server_preferences_audit_is_atomic_and_contains_only_preference_fields(monkeypatch) -> None:
    with db_session() as connection:
        connection.execute(
            "INSERT INTO servers (server_id, server_name, inventory_state) VALUES ('audit-server', 'Audit server', 'active')"
        )
    result = update_server_preferences(
        "audit-server",
        vpn_auto_priority=3,
        requested_by="pytest",
        reconcile_after_preferences=lambda *, enabled: None,
    )

    assert result["ok"] is True
    rows = _audit_rows("server.preferences_changed")
    assert len(rows) == 1
    details = rows[0]["details"]
    assert rows[0]["level"] == "info"
    assert details["actor"] == "pytest"
    assert details["actor_attribution"] == "caller_supplied"
    assert details["previous_value"]["vpn_auto_priority"] == 0
    assert details["new_value"]["vpn_auto_priority"] == 3
    assert "raw_json" not in json.dumps(details)


def test_server_preference_mutation_rolls_back_when_audit_write_fails(monkeypatch) -> None:
    with db_session() as connection:
        connection.execute(
            "INSERT INTO servers (server_id, server_name, inventory_state) VALUES ('audit-rollback-server', 'Rollback server', 'active')"
        )

    def fail_audit(**kwargs):
        raise RuntimeError("audit insert failed")

    monkeypatch.setattr(server_preferences, "write_audit_event", fail_audit)
    with pytest.raises(RuntimeError, match="audit insert failed"):
        update_server_preferences(
            "audit-rollback-server",
            vpn_auto_priority=4,
            requested_by="pytest",
            reconcile_after_preferences=lambda *, enabled: None,
        )

    with db_session() as connection:
        preference = connection.execute(
            "SELECT vpn_auto_priority FROM server_preferences WHERE server_id = 'audit-rollback-server'"
        ).fetchone()
    assert preference is None


def test_external_registry_audit_tracks_only_configuration_and_redacts_values() -> None:
    from fwrouter_api.services import external_connections_registry as registry

    vpn = {
        "connection_id": "private-vpn-instance",
        "system_id": "shared-private-system",
        "connection_type": "external_vpn_module",
        "replacement_target": "mihomo",
        "label": "Private instance label",
        # The stored 240th character is a space until the readback strips it.
        "description": "d" * 239 + " suffix",
        "address": "private-host.invalid",
        "endpoints": {"tcp_redir_port": "11001", "udp_tproxy_port": "11002"},
    }
    explicit = {
        **vpn,
        "connection_id": "private-explicit-instance",
        "replacement_target": "xray",
        "endpoints": {"controller_url": "https://private-controller.invalid/control?token=synthetic-secret"},
    }
    event_code = "external_connection.registry_changed"
    context = set_event_context(request_id="registry-request", connection_id=vpn["connection_id"])
    try:
        assert registry.upsert_external_connection_record(vpn)["description"] == "d" * 239
        registry.upsert_external_connection_record(explicit)
        registry.mark_external_connection_seen(vpn["connection_id"], details={"synthetic_observation": True})
        registry.upsert_external_connection_record(vpn)
        assert len(_audit_rows(event_code)) == 2

        changed = {
            **vpn, "label": "Private replacement label",
            "endpoints": {**vpn["endpoints"], "healthcheck_url": "https://private-health.invalid/?token=next-secret"},
        }
        registry.upsert_external_connection_record(changed)
        assert registry.get_external_connection(vpn["connection_id"])["label"] == changed["label"]
        assert registry.delete_external_connection_record(explicit["connection_id"]) is True
        assert registry.delete_external_connection_record(explicit["connection_id"]) is False
    finally:
        reset_event_context(context)

    assert registry.get_external_connection(vpn["connection_id"]) is not None
    assert registry.get_external_connection(explicit["connection_id"]) is None
    assert registry.get_external_connection_generated_state(vpn["connection_id"]) is not None
    with db_session() as connection:
        generated_ids = {row["connection_id"] for row in connection.execute(
            "SELECT connection_id FROM external_connection_generated_state"
        )}
    assert vpn["connection_id"] in generated_ids
    assert explicit["connection_id"] not in generated_ids

    rows = _audit_rows(event_code)
    details = [row["details"] for row in rows]
    assert len(details) == 4
    expected = {
        ("external_connection_created", vpn["connection_id"]),
        ("external_connection_created", explicit["connection_id"]),
        ("external_connection_updated", vpn["connection_id"]),
        ("external_connection_deleted", explicit["connection_id"]),
    }
    assert {(event["action"], event["entity_id"]) for event in details} == {
        (action, "external-connection:" + hashlib.sha256(key.encode("utf-8")).hexdigest())
        for action, key in expected
    }
    for event in details:
        assert event["event_category"] == "audit"
        assert event["entity_type"] == "external_connection"
        assert event["source"] == "external_connections_registry"
        assert event["request_id"] == "registry-request"
        assert event.get("actor_attribution") is None
        assert event.get("changed_fields") == (
            ["label", "endpoints"] if event["action"] == "external_connection_updated" else None
        )
        assert "connection_id" not in event and "connection_id" not in event["event_context"]
        assert "previous_value" not in event and "new_value" not in event
    projected = _audit_summary_by_id(rows)
    for row in rows:
        event = row["details"]
        summary = projected[str(row["event_id"])]
        assert {key: summary[key] for key in (
            "event_code", "entity_type", "entity_id", "action", "result", "source",
            "request_id", "job_id", "apply_id", "entity_label_source",
        )} == {
            "event_code": event_code,
            "entity_type": "external_connection",
            "entity_id": event["entity_id"],
            "action": event["action"],
            "result": "success",
            "source": "external_connections_registry",
            "request_id": "registry-request",
            "job_id": None,
            "apply_id": None,
            "entity_label_source": "missing",
        }
        assert summary.get("connection_id") is None
        assert "event_context" not in summary and "event_context" not in summary["details"]
        assert "changed_fields" not in summary and "outcome" not in summary
        assert summary["details"]["outcome"] == "intent_committed"
        assert summary["details"].get("changed_fields") == event.get("changed_fields")
        for field in ("previous_value", "new_value"):
            assert field not in summary and field not in summary["details"]
    encoded = json.dumps([details, list(projected.values())])
    for private in (
        vpn["connection_id"], explicit["connection_id"], vpn["system_id"], vpn["label"],
        changed["label"], vpn["address"], "private-controller.invalid", "synthetic-secret",
        "private-health.invalid", "next-secret", "synthetic_observation",
    ):
        assert private not in encoded


def test_external_collector_heartbeat_preserves_registry_payload_and_audit(monkeypatch) -> None:
    from fwrouter_api.services import external_collectors, external_connections_registry as registry

    owner_id, sibling_id = "heartbeat-owner", "heartbeat-sibling"
    url = "https://heartbeat.invalid/status"
    event_code = "external_connection.registry_changed"
    config = {"system_id": "heartbeat-system", "connection_type": "external_management", "location": "host"}
    registry.upsert_external_connection_record({
        **config, "connection_id": owner_id, "integration_mode": "http_poll", "refresh_mode": "interval",
        "collector_config": {"url": url, "timeout_seconds": 5, "apply_traffic": False},
    })
    registry.upsert_external_connection_record({**config, "connection_id": sibling_id})

    def record(connection_id):
        # Also called from the cache observer; this opens an independent SQLite connection.
        with db_session() as connection:
            return dict(connection.execute(
                "SELECT * FROM external_connections WHERE connection_id = ?", (connection_id,),
            ).fetchone())

    def generated():
        with db_session() as connection:
            return [tuple(row) for row in connection.execute(
                "SELECT * FROM external_connection_generated_state ORDER BY connection_id",
            )]

    old_seen, old_updated = "2001-02-03 04:05:06", "2002-03-04 05:06:07"
    payload = json.loads(record(owner_id)["value_json"])
    payload["last_event"] = {"previous_observation": True}
    payload["legacy_extra"] = {"verbatim": "café"}
    raw = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"

    def seed_old_timestamps(value_json):
        with db_session() as connection:
            connection.execute(
                "UPDATE external_connections SET value_json=?, last_seen_at=?, updated_at=? WHERE connection_id=?",
                (value_json, old_seen, old_updated, owner_id),
            )
        return record(owner_id)

    sibling = record(sibling_id)
    generated_before = generated()
    audit_before = sorted(_audit_rows(event_code), key=lambda row: row["event_id"])
    assert len(generated_before) == len(audit_before) == 2

    reads, cache = [], []

    def read_http(target, timeout):
        reads.append((target, timeout))
        return {"status": "ok", "provider_payload": "do-not-persist-fixture"}

    def cache_observer(connection_id):
        cache.append((connection_id, record(connection_id)))

    def no_traffic(*_args, **_kwargs):
        pytest.fail("A non-accounting heartbeat must not ingest traffic")

    monkeypatch.setattr(external_collectors, "_read_http_json", read_http)
    monkeypatch.setattr(external_collectors, "record_traffic_samples", no_traffic)
    monkeypatch.setattr(registry, "clear_live_probe_cache_for_connection", cache_observer)

    def verify_update(before, expected_raw):
        current = record(owner_id)
        changed = {"value_json", "last_seen_at", "updated_at"}
        assert {key: current[key] for key in current.keys() - changed} == {key: before[key] for key in before.keys() - changed}
        assert current["value_json"].encode("utf-8") == expected_raw.encode("utf-8")
        assert current["last_seen_at"] == current["updated_at"]
        assert current["last_seen_at"] not in (None, old_seen, old_updated)
        assert cache[-1] == (owner_id, current)
        assert record(sibling_id) == sibling and generated() == generated_before
        assert sorted(_audit_rows(event_code), key=lambda row: row["event_id"]) == audit_before

    before = seed_old_timestamps(raw)
    result = external_collectors.run_external_connection_collector("Heartbeat Owner", dry_run=False)
    assert result["ok"] is True and result["connection_id"] == owner_id and result["traffic_result"] is None
    assert reads == [(url, 5)] and len(cache) == 1
    verify_update(before, raw)

    before = seed_old_timestamps(raw)
    assert registry.mark_external_connection_seen("Heartbeat Owner", details={}) is None
    assert len(cache) == 2
    verify_update(before, raw)

    before = seed_old_timestamps(raw)
    details = {"legacy_observation": True}
    assert registry.mark_external_connection_seen("Heartbeat Owner", details=details) is None
    assert len(cache) == 3
    expected = json.dumps({**payload, "last_event": details}, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    verify_update(before, expected)


@pytest.mark.parametrize(
    "raw", ["{}", "", "[]", "{", None], ids=["empty-object", "empty-raw", "non-object", "malformed", "missing"],
)
def test_external_registry_heartbeat_validates_stored_object(monkeypatch, raw) -> None:
    from fwrouter_api.services import external_connections_registry as registry

    connection_id = "heartbeat-object"
    original = "2001-02-03 04:05:06"
    if raw is not None:
        registry.upsert_external_connection_record({"connection_id": connection_id})
        with db_session() as connection:
            connection.execute(
                "UPDATE external_connections SET value_json=?, last_seen_at=?, updated_at=? WHERE connection_id=?",
                (raw, original, original, connection_id),
            )

    def readback():
        with db_session() as connection:
            row = connection.execute(
                "SELECT value_json, last_seen_at, updated_at FROM external_connections WHERE connection_id=?",
                (connection_id,),
            ).fetchone()
            return tuple(row) if row is not None else None

    invalidated = []
    monkeypatch.setattr(registry, "clear_live_probe_cache_for_connection", invalidated.append)
    if raw == "{}":
        registry.mark_external_connection_seen(connection_id)
        value, seen, updated = readback()
        assert value == raw and seen == updated and seen not in (None, original)
        assert invalidated == [connection_id]
    else:
        for details in (None, {"legacy_observation": True}):
            if raw == "{":
                with pytest.raises(json.JSONDecodeError):
                    registry.mark_external_connection_seen(connection_id, details=details)
            else:
                assert registry.mark_external_connection_seen(connection_id, details=details) is None
            assert readback() == ((raw, original, original) if raw is not None else None)
            assert invalidated == []


def _http_event_rows(client: TestClient, category: str, event_code: str) -> list[dict]:
    response = client.get("/api/v2/events/recent", params={"type": category, "limit": 100, "view": "summary"})
    assert response.status_code == 200
    return [event for event in response.json()[category] if event["event_code"] == event_code]


def test_external_registry_http_keeps_sibling_connections_and_typed_audit_separate() -> None:
    client = TestClient(create_app(enable_startup_tasks=False))
    path = "/api/v2/ui/external-connections"
    code = "external_connection.registry_changed"
    config = {
        "system_id": "shared-audit-fixture",
        "connection_type": "external_management",
        "integration_mode": "api_push",
        "location": "manual",
        "runtime_type": "synthetic",
        "address": "registry-fixture.invalid",
        "label": "Shared audit fixture",
        "description": "Original sibling description",
    }
    preview_id = "isolated-audit-preview"

    def mutate(method, url, request_id, *, body=None, error=None):
        response = client.request(method, url, json=body, headers={"X-Request-ID": request_id})
        assert response.status_code == 200
        assert response.headers["X-Request-ID"] == request_id
        payload = response.json()
        assert payload["ok"] is (error is None)
        if error is not None:
            assert payload["error"]["code"] == error
        return payload["data"]

    def contract(connection_id):
        response = client.get(f"{path}/{connection_id}/contract")
        assert response.status_code == 200
        return response.json()

    preview = mutate("POST", f"{path}/preview", "registry-preview", body={**config, "connection_id": preview_id})
    assert preview["external_connection"]["connection_id"] == preview_id
    assert contract(preview_id)["error"]["code"] == "EXTERNAL_CONNECTION_NOT_FOUND"
    assert _http_event_rows(client, "audit", code) == []

    a = mutate("POST", path, "registry-create-a", body=config)["external_connection"]["connection_id"]
    b = mutate("POST", path, "registry-create-b", body=config)["external_connection"]["connection_id"]
    assert a != b and config["system_id"] not in {a, b}
    for connection_id in (a, b):
        row = contract(connection_id)["data"]["external_connection"]
        assert row["connection_id"] == connection_id and row["enabled"] is True
        assert all(row[field] == value for field, value in config.items())

    label, description = "Changed A label", "Changed B description"
    mutate("PATCH", f"{path}/{a}", "registry-edit-a", body={"label": label})
    mutate("PUT", f"{path}/{b}", "registry-edit-b", body={**config, "description": description})
    mutate("PATCH", f"{path}/{a}", "registry-repeat-a", body={"label": label})
    mutate("PATCH", f"{path}/{config['system_id']}", "registry-refused", body={"label": "Not stored"},
           error="EXTERNAL_CONNECTION_NOT_FOUND")
    display_path = "/api/v2/ui/settings/display"
    mutate("PUT", display_path, "registry-hide-a", body={"system_visibility": [{"system_id": a, "visible": False}]})
    response = client.get(display_path)
    assert response.status_code == 200 and response.json()["ok"] is True
    display = response.json()["data"]["display_settings"]
    assert display["system_visibility"][a] is False and display["system_visibility"][b] is True
    siblings = {row["connection_id"]: row for row in display["custom_external_systems"]}
    assert siblings[a]["enabled"] is siblings[b]["enabled"] is True
    assert contract(a)["data"]["external_connection"]["label"] == label
    assert contract(a)["data"]["external_connection"]["description"] == config["description"]
    assert contract(b)["data"]["external_connection"]["label"] == config["label"]
    assert contract(b)["data"]["external_connection"]["description"] == description

    mutate("DELETE", f"{path}/{a}", "registry-delete-a")
    mutate("DELETE", f"{path}/{a}", "registry-delete-repeat", error="EXTERNAL_CONNECTION_NOT_FOUND")
    assert contract(a)["error"]["code"] == "EXTERNAL_CONNECTION_NOT_FOUND"
    remaining = contract(b)["data"]["external_connection"]
    assert (remaining["connection_id"], remaining["enabled"], remaining["description"]) == (b, True, description)

    events = _http_event_rows(client, "audit", code)
    expected = {
        "registry-create-a": ("created", a, None),
        "registry-create-b": ("created", b, None),
        "registry-edit-a": ("updated", a, ["label"]),
        "registry-edit-b": ("updated", b, ["description"]),
        "registry-delete-a": ("deleted", a, None),
    }
    assert len(events) == len(expected)
    assert {event["request_id"] for event in events} == expected.keys()
    for event in events:
        action, connection_id, changed = expected[event["request_id"]]
        assert event["entity_type"] == "external_connection"
        assert event["entity_id"] == "external-connection:" + hashlib.sha256(connection_id.encode()).hexdigest()
        assert event["action"] == f"external_connection_{action}"
        assert event["source"] == "external_connections_registry" and event["result"] == "success"
        assert event["entity_label_source"] == "missing"
        assert event.get("connection_id") is event["job_id"] is event["apply_id"] is None
        assert event["details"]["outcome"] == "intent_committed"
        assert event["details"].get("changed_fields") == changed
        assert not {"event_context", "previous_value", "new_value"} & (event.keys() | event["details"].keys())
    published = json.dumps(events)
    for value in (a, b, preview_id, config["system_id"], config["address"], config["label"],
                  config["description"], label, description):
        assert value not in published


def test_external_registry_rechecks_exclusive_target_in_the_write_transaction(monkeypatch) -> None:
    from contextlib import contextmanager

    from fwrouter_api.services import external_connections_registry as registry
    from fwrouter_api.services.ui_display_settings_common import ExternalConnectionValidationError

    owner = {
        "connection_id": "primary-owner",
        "connection_type": "external_vpn_module",
        "endpoints": {"tcp_redir_port": "12001"},
    }
    with pytest.raises(ExternalConnectionValidationError) as unassigned:
        registry.upsert_external_connection_record(owner)
    assert unassigned.value.code == "INVALID_EXTERNAL_CONNECTION"
    owner["replacement_target"] = "mihomo"
    registry.upsert_external_connection_record(owner)
    denied = {
        **owner, "connection_id": "contender", "replacement_target": "mihomo",
        "collector_config": {"accounting_source": True},
    }
    with pytest.raises(ExternalConnectionValidationError) as conflict:
        registry.upsert_external_connection_record(denied)
    assert conflict.value.code == "EXTERNAL_VPN_MODULE_TARGET_CONFLICT"
    with pytest.raises(ExternalConnectionValidationError) as invalid_accounting:
        registry.upsert_external_connection_record({**denied, "replacement_target": "xray"})
    assert invalid_accounting.value.code == "INVALID_TRAFFIC_ACCOUNTING_OWNER"

    registry.upsert_external_connection_record({
        **owner, "connection_id": "disabled-owner", "enabled": False,
    })
    traces = []

    @contextmanager
    def trace_session():
        with db_session() as connection:
            steps = []
            traces.append(steps)

            def observe(sql):
                statement = " ".join(sql.split()).upper()
                if statement == "BEGIN IMMEDIATE":
                    steps.append("begin")
                elif statement.startswith("SELECT * FROM EXTERNAL_CONNECTIONS WHERE ENABLED = 1"):
                    steps.append("target_scan")
                elif statement.startswith("INSERT INTO EXTERNAL_CONNECTIONS ("):
                    steps.append("registry")
                elif statement.startswith("INSERT INTO EXTERNAL_CONNECTION_GENERATED_STATE ("):
                    steps.append("generated")
                elif statement.startswith("INSERT INTO OPERATIONAL_LOGS ("):
                    steps.append("audit")

            connection.set_trace_callback(observe)
            try:
                yield connection
            finally:
                connection.set_trace_callback(None)

    monkeypatch.setattr(registry, "db_session", trace_session)
    stored = registry.upsert_external_connection_record({**owner, "label": "Updated"})
    assert stored["label"] == "Updated"
    assert traces == [
        ["target_scan"],
        # Return the committed projection, without rereading a possibly replaced owner.
        ["begin", "target_scan", "registry", "generated", "audit"],
    ]
    assert len(_audit_rows("external_connection.registry_changed")) == 3


@pytest.mark.parametrize("operation", ["create", "update", "delete"])
def test_external_registry_rolls_back_registry_generated_state_and_audit(monkeypatch, operation) -> None:
    from _test_support import database_table_snapshot
    from fwrouter_api.services import events, external_collectors
    from fwrouter_api.services import external_connections_registry as registry

    item = {
        "connection_id": "rollback-ext", "label": "Original",
        "connection_type": "display_only",
    }
    if operation != "create":
        registry.upsert_external_connection_record(item)
    before = database_table_snapshot()
    calls = []
    original_writer = events.write_audit_event

    def fail_after_insert(**kwargs):
        connection = kwargs["connection"]
        assert connection.in_transaction
        event = original_writer(**kwargs)
        assert connection.execute(
            "SELECT 1 FROM operational_logs WHERE event_id = ?", (event.event_id,),
        ).fetchone() is not None
        calls.append(kwargs["action"])
        raise RuntimeError("synthetic audit failure")

    monkeypatch.setattr(events, "write_audit_event", fail_after_insert)
    cleanup = []
    monkeypatch.setattr(registry, "clear_live_probe_cache_for_connection", cleanup.append)
    monkeypatch.setattr(external_collectors, "clear_external_connection_collector_state", cleanup.append)
    with pytest.raises(RuntimeError, match="synthetic audit failure"):
        if operation == "delete":
            registry.delete_external_connection_record(item["connection_id"])
        else:
            registry.upsert_external_connection_record({**item, "label": "New"})
    action = {
        "create": "external_connection_created", "update": "external_connection_updated",
        "delete": "external_connection_deleted",
    }[operation]
    assert calls == [action]
    assert cleanup == []
    after = database_table_snapshot()
    for table in ("external_connections", "external_connection_generated_state", "operational_logs"):
        assert after[table] == before[table]


def test_rules_manual_draft_audit_is_safe_and_identical_save_is_a_true_noop() -> None:
    draft = "VPN example.invalid\n"
    context = set_event_context(request_id="rules-draft-audit-request")
    try:
        save_manual_draft(draft, requested_by="pytest:ui")
        state_after_change = get_rules_state()
        save_manual_draft(draft, requested_by="pytest:ui")
        state_after_noop = get_rules_state()
    finally:
        reset_event_context(context)

    rows = _audit_rows("rules.manual_draft_changed")
    assert len(rows) == 1
    event = rows[0]["details"]
    assert event["actor"] == "pytest:ui"
    assert event["actor_attribution"] == "caller_supplied"
    assert event["previous_value"]["sha256"] != event["new_value"]["sha256"]
    assert event["new_value"]["rule_count"] == 1
    assert "example.invalid" not in json.dumps(event)
    assert state_after_noop["updated_at"] == state_after_change["updated_at"]

    [summary] = _audit_summary_by_id(rows).values()
    assert {key: summary[key] for key in (
        "event_code", "entity_type", "entity_id", "action", "result", "source",
        "request_id", "job_id", "apply_id",
    )} == {
        "event_code": "rules.manual_draft_changed",
        "entity_type": "rules",
        "entity_id": "manual-draft",
        "action": "manual_rules_draft_changed",
        "result": "success",
        "source": "rules_admin_api",
        "request_id": "rules-draft-audit-request",
        "job_id": None,
        "apply_id": None,
    }
    assert not {"outcome", "previous_value", "new_value"} & summary.keys()
    assert summary["details"]["outcome"] == "intent_committed"
    assert summary["details"]["previous_value"] == event["previous_value"]
    assert set(summary["details"]["previous_value"]) == {"present", "sha256", "rule_count", "valid"}
    assert summary["details"]["new_value"] == {
        "present": True,
        "sha256": hashlib.sha256(draft.encode("utf-8")).hexdigest(),
        "rule_count": 1,
        "valid": True,
    }
    assert "example.invalid" not in json.dumps(summary)


@pytest.mark.parametrize("failure", ["audit-sql", "before-replace"])
def test_rules_manual_draft_refusal_keeps_previous_pin_and_state(monkeypatch, tmp_path: Path, failure: str) -> None:
    from fwrouter_api.services import rules_state_readmodel
    from fwrouter_api.services.rules_state_files import get_manual_rules_texts

    code = "rules.manual_draft_changed"
    active = "DIRECT active-rollback-fixture.invalid\n"
    old = "VPN prior-draft-fixture.invalid\n"
    replacement = "VPN replacement-draft-fixture.invalid\n"
    before = save_manual_draft(old)["manual"]
    files = get_manual_rules_texts()
    draft_path = files["draft_path"]
    active_path = files["active_path"]
    assert draft_path.resolve().is_relative_to(tmp_path) and active_path.resolve().is_relative_to(tmp_path)
    active_path.write_bytes(active.encode())
    with db_session() as connection:
        connection.execute("UPDATE rules_state SET status = 'success' WHERE id = 1")
    previous_state = get_rules_state()
    previous_audit = _audit_rows(code)
    assert previous_state["status"] == "success" and len(previous_audit) == 1
    original_audit = rules_state_readmodel._audit_draft_change
    original_replace = Path.replace
    calls = []

    def audit_change(connection, current, text, actor):
        assert connection.in_transaction
        assert get_rules_state(connection)["status"] == "pending"
        calls.append("state-staged")
        if failure == "audit-sql":
            connection.execute(
                """
                CREATE TEMP TRIGGER refuse_draft_audit BEFORE INSERT ON main.operational_logs
                WHEN NEW.event_type = 'rules.manual_draft_changed'
                BEGIN SELECT RAISE(ABORT, 'fixture audit SQL refusal'); END
                """
            )
        original_audit(connection, current, text, actor)
        assert connection.execute(
            "SELECT count(*) FROM operational_logs WHERE event_type = ?", (code,)
        ).fetchone()[0] == 2
        calls.append("audit-staged")

    def replace_before_publication(path, target):
        if target != draft_path:
            return original_replace(path, target)
        calls.append("replace-attempt")
        assert path.read_bytes() == replacement.encode()
        assert draft_path.read_bytes() == old.encode()
        if failure == "before-replace":
            raise OSError("fixture draft replacement refused")
        return original_replace(path, target)

    with monkeypatch.context() as scoped:
        scoped.setattr(rules_state_readmodel, "_audit_draft_change", audit_change)
        scoped.setattr(Path, "replace", replace_before_publication)
        if failure == "audit-sql":
            with pytest.raises(sqlite3.IntegrityError, match="fixture audit SQL refusal"):
                save_manual_draft(replacement, expected_draft_version=before["draft_version"])
            assert calls == ["state-staged"]
        else:
            with pytest.raises(OSError, match="fixture draft replacement refused"):
                save_manual_draft(replacement, expected_draft_version=before["draft_version"])
            assert calls == ["state-staged", "audit-staged", "replace-attempt"]

    assert draft_path.read_bytes() == old.encode()
    assert active_path.read_bytes() == active.encode()
    assert get_manual_rules_texts()["draft_version"] == before["draft_version"]
    assert get_rules_state() == previous_state
    assert _audit_rows(code) == previous_audit

    retry = save_manual_draft(replacement, expected_draft_version=before["draft_version"])["manual"]
    assert retry["draft_version"] != before["draft_version"]
    assert draft_path.read_bytes() == replacement.encode() and active_path.read_bytes() == active.encode()
    after_audit = _audit_rows(code)
    assert len(after_audit) == len(previous_audit) + 1 and previous_audit[0] in after_audit
    [new_event] = [row for row in after_audit if row not in previous_audit]
    [summary] = _audit_summary_by_id([new_event]).values()
    assert summary["details"]["new_value"]["sha256"] == hashlib.sha256(replacement.encode()).hexdigest()


def test_manual_rules_http_links_draft_and_terminal_apply_to_typed_audit(monkeypatch) -> None:
    from fwrouter_api.jobs.manager import JobManager
    from fwrouter_api.services import (
        apply_orchestrator as orchestrator,
        apply_orchestrator_public,
        apply_orchestrator_results,
        apply_orchestrator_rules_handlers,
        apply_orchestrator_state,
        dnsmasq,
        rules_compile,
    )
    from fwrouter_api.services.rules_state_files import get_manual_rules_texts

    manager = JobManager()
    manager.register_handler(orchestrator.JOB_TYPE_APPLY_MUTATION, orchestrator.execute_apply_mutation)
    monkeypatch.setattr(apply_orchestrator_public, "get_default_job_manager", lambda: manager)
    monkeypatch.setattr(manager, "start_job", manager.get_job)
    enforcement = {"enforcement_level": "unknown", "traffic_enforcement_guaranteed": False}
    for owner in (apply_orchestrator_results, apply_orchestrator_state, rules_compile):
        monkeypatch.setattr(owner, "build_runtime_enforcement_state", lambda: enforcement)
    monkeypatch.setattr(apply_orchestrator_results, "get_dataplane_capability", lambda: "unknown")
    reconciles = []

    def reconcile():
        reconciles.append(True)
        return {"ok": True}

    calls = []
    active, rejected = "VPN active-audit-fixture.invalid\n", "DIRECT refused-audit-fixture.invalid\n"

    def pipeline(*, job_id, reason, extra, **_):
        assert reason == "apply_manual_rules"
        [rule] = extra["rules_effective"]["manual_rules"]
        candidate = f"{rule['action']} {rule['value']}\n"
        assert candidate == (active if len(calls) < 2 else rejected)
        calls.append(job_id)
        apply_id = f"synthetic-rules-apply-{len(calls)}"
        if candidate == rejected:
            return {
                "ok": False, "apply_id": apply_id, "stage": "runtime_apply",
                "dataplane": {"error_code": "RULES_APPLY_FAILED", "error_message": "Synthetic runtime refusal"},
            }
        assert len(calls) <= 2
        return {"ok": True, "apply_id": apply_id, "dataplane_capability": "unknown", **enforcement}

    monkeypatch.setattr(apply_orchestrator_rules_handlers, "_run_pipeline_for_state", pipeline)
    monkeypatch.setattr(dnsmasq, "reconcile_dnsmasq_rules", reconcile)
    client = TestClient(create_app(enable_startup_tasks=False))
    path = "/api/v2/rules/manual"

    def post(url, request_id, body):
        response = client.post(url, json=body, headers={"X-Request-ID": request_id})
        assert response.status_code == 200 and response.headers["X-Request-ID"] == request_id
        payload = response.json()
        assert payload["ok"] is True
        return payload["data"]

    def save(text, request_id):
        return post(path, request_id, {"text": text})["rules"]["manual"]["draft_version"]

    def apply(pin, request_id):
        queued = post(f"{path}/apply", request_id, {"run_now": False, "expected_draft_version": pin})["job"]
        assert queued["status"] == "queued" and queued["input"]["payload"] == {"draft_version": pin}
        return manager.run_job(queued["job_id"])

    pin = save(active, "rules-save-a")
    assert save(active, "rules-save-repeat") == pin
    drafts = _http_event_rows(client, "audit", "rules.manual_draft_changed")
    assert [event["request_id"] for event in drafts] == ["rules-save-a"]
    first = apply(pin, "rules-activate-a")
    assert first["status"] == "success"
    active_path = get_manual_rules_texts()["active_path"]
    assert active_path.read_bytes() == active.encode()

    equal = apply(pin, "rules-apply-equal")
    assert equal["status"] == "success"
    failed = apply(save(rejected, "rules-save-b"), "rules-apply-refused")
    assert failed["status"] == "failed" and failed["error_code"] == "RULES_APPLY_FAILED"
    assert active_path.read_bytes() == active.encode()
    assert calls == [first["job_id"], equal["job_id"], failed["job_id"]]
    assert len(reconciles) == 2  # Failed pipeline never reached publication/finalize.

    drafts = _http_event_rows(client, "audit", "rules.manual_draft_changed")
    assert len(drafts) == 2
    assert {row["request_id"]: row["details"]["new_value"]["sha256"] for row in drafts} == {
        "rules-save-a": hashlib.sha256(active.encode()).hexdigest(),
        "rules-save-b": hashlib.sha256(rejected.encode()).hexdigest(),
    }
    assert all(row["entity_type"] == "rules" and row["entity_id"] == "manual-draft" for row in drafts)

    [activation] = _http_event_rows(client, "audit", "rules.manual_set_activated")
    assert (activation["entity_type"], activation["entity_id"], activation["action"], activation["result"]) == (
        "rules", "manual-active", "manual_rules_set_activated", "success",
    )
    assert (activation["request_id"], activation["job_id"], activation["apply_id"]) == (
        "rules-activate-a", first["job_id"], "synthetic-rules-apply-1",
    )
    assert activation["details"]["outcome"] == "intent_committed"
    assert activation["details"]["new_value"] == {
        "sha256": hashlib.sha256(active.encode()).hexdigest(), "rule_count": 1,
    }

    terminal = _http_event_rows(client, "audit", "job.terminal_outcome")
    assert len(terminal) == 3
    assert {(row["request_id"], row["job_id"], row["details"]["outcome"]) for row in terminal} == {
        ("rules-activate-a", first["job_id"], "success"),
        ("rules-apply-equal", equal["job_id"], "success"),
        ("rules-apply-refused", failed["job_id"], "failed"),
    }
    completed = _http_event_rows(client, "operational", "manual_rules_apply_completed")
    assert len(completed) == 2
    assert {(row["request_id"], row["job_id"], row["apply_id"]) for row in completed} == {
        ("rules-activate-a", first["job_id"], "synthetic-rules-apply-1"),
        ("rules-apply-equal", equal["job_id"], "synthetic-rules-apply-2"),
    }
    [refusal] = _http_event_rows(client, "operational", "manual_rules_apply_failed")
    assert (refusal["request_id"], refusal["job_id"], refusal["apply_id"]) == (
        "rules-apply-refused", failed["job_id"], "synthetic-rules-apply-3",
    )
    assert refusal["details"]["stage"] == "runtime_apply"
    assert refusal["details"]["error_code"] == "RULES_APPLY_FAILED"
    published = json.dumps([*drafts, activation, *terminal, *completed, refusal])
    assert "active-audit-fixture.invalid" not in published and "refused-audit-fixture.invalid" not in published


def test_rules_full_update_http_separates_file_publication_from_terminal_outcome(
    monkeypatch, tmp_path: Path, isolated_host_observations,
) -> None:
    from fwrouter_api.core.config import get_settings
    from fwrouter_api.jobs.manager import JobManager
    from fwrouter_api.services import dnsmasq, rules, rules_compile

    manager = JobManager()
    monkeypatch.setattr(rules, "get_default_job_manager", lambda: manager)
    monkeypatch.setattr(rules_compile, "build_runtime_enforcement_state", lambda: {})
    assert get_settings().paths.db_path.is_relative_to(tmp_path)

    generation, pipeline_ok, mihomo_ok = "original", True, True
    dns_raises = False
    calls = []
    source_reads: set[tuple[str, str, str]] = set()

    def source_payload(kind):
        version = f"{generation}-{kind}"
        value = f"{version}.rules-fixture.invalid"
        source_reads.add((kind, version, value))
        return {"values": [value], "version_name": version}

    class Sources:
        def fetch_big_direct_sources(self):
            return source_payload("direct")

        def fetch_big_vpn_sources(self):
            return source_payload("vpn")

    def pipeline(**_kwargs):
        calls.append("apply")
        if not pipeline_ok:
            return {
                "ok": False, "stage": "apply",
                "dataplane": {"error_code": "RULES_APPLY_FAILED", "error_message": "Synthetic apply refusal."},
            }
        return {
            "ok": True, "dataplane_capability": "unavailable",
            "enforcement_level": "unknown", "traffic_enforcement_guaranteed": False,
        }

    write_active = rules.write_active_rules_state

    def promote(**kwargs):
        result = write_active(**kwargs)
        calls.append("publish")
        return result

    def reconcile_dns():
        calls.append("dnsmasq")
        if dns_raises:
            raise RuntimeError("Synthetic DNS reconcile exception after publication.")
        return {
            "ok": True,
            "dns_capture": {"ok": True, "errors": []},
            "selective_status": {"ok": True, "missing": []},
        }

    def reconcile_mihomo():
        calls.append("mihomo")
        if not mihomo_ok:
            return {"ok": mihomo_ok, "stage": "reconcile"}
        return {
            "ok": True, "state_consistency_ok": True,
            "reconcile_reason": "unchanged_config", "reconcile_action": "none",
            "promoted": {"ok": True, "promoted": False, "reason": "unchanged_config"},
            "container": {"ok": True, "action": "none", "reason": "unchanged_config"},
        }

    monkeypatch.setattr(rules, "DEFAULT_RULES_SOURCE_ADAPTER", Sources())
    monkeypatch.setattr(rules, "run_apply_pipeline", pipeline)
    monkeypatch.setattr(rules, "write_active_rules_state", promote)
    monkeypatch.setattr(rules, "reconcile_mihomo_runtime", reconcile_mihomo)
    monkeypatch.setattr(dnsmasq, "reconcile_dnsmasq_rules", reconcile_dns)

    texts = rules.get_manual_rules_texts()
    active_keys = ("active_path", "big_direct_path", "big_vpn_path", "effective_json_path", "effective_text_path")
    assert all(texts[key].is_relative_to(tmp_path) for key in (*active_keys, "metadata_path"))
    manual_active = b"DIRECT manual.rules-fixture.invalid\n"
    texts["active_path"].parent.mkdir(parents=True, exist_ok=True)
    texts["active_path"].write_bytes(manual_active)

    def active_files():
        return {key: texts[key].read_bytes() for key in active_keys}

    client = TestClient(create_app(enable_startup_tasks=False))
    terminal_event_ids = {}

    def update(request_id, status, *, error_code=None):
        response = client.post(
            "/api/v2/rules/full-update", json={"run_now": False}, headers={"X-Request-ID": request_id},
        )
        assert response.status_code == 200 and response.headers["X-Request-ID"] == request_id
        queued = response.json()
        assert queued["ok"] is True and queued["data"]["status"] == "queued"
        job_id = queued["data"]["job_id"]
        manager.run_job(job_id)
        response = client.get(f"/api/v2/rules/jobs/{job_id}")
        assert response.status_code == 200
        readback = response.json()
        assert readback["ok"] is True
        job = readback["data"]["job"]
        assert (job["job_id"], job["status"], job["error_code"]) == (job_id, status, error_code)

        [terminal] = [
            event for event in _http_event_rows(client, "audit", "job.terminal_outcome")
            if event["job_id"] == job_id
        ]
        assert (terminal["request_id"], terminal["result"], terminal["details"]["outcome"]) == (
            request_id, status, status,
        )
        terminal_event_ids[job_id] = terminal["event_id"]
        # The ordinary summary omits assurance and execution classification.
        [stored] = [row for row in _audit_rows("job.terminal_outcome") if row["event_id"] == terminal["event_id"]]
        assert stored["details"]["snapshot_assurance"] == "terminal_commit"
        assert stored["details"]["execution_classification"] == (
            "handler_failed" if status == "failed" else "handler_completed"
        )
        return job

    seeded = update("full-update-seed", "success")
    assert seeded["result"]["stage"] == "commit" and seeded["result"]["changed"] is True
    assert seeded["result"]["promoted_paths"] == {
        "manual_active_path": str(texts["active_path"]),
        "big_direct_path": str(texts["big_direct_path"]),
        "big_vpn_path": str(texts["big_vpn_path"]),
        "effective_json_path": str(texts["effective_json_path"]),
        "effective_text_path": str(texts["effective_text_path"]),
        "effective_path": str(texts["effective_json_path"]),
        "metadata_path": str(texts["metadata_path"]),
    }
    assert calls == ["apply", "publish", "dnsmasq", "mihomo"]
    original = active_files()

    calls.clear()
    unchanged = update("full-update-noop", "success")
    assert unchanged["result"]["stage"] == "noop" and unchanged["result"]["changed"] is False
    assert calls == [] and active_files() == original
    noop_stamp = json.loads(texts["metadata_path"].read_bytes())
    assert (noop_stamp["status"], noop_stamp["last_job_id"]) == ("success", unchanged["job_id"])

    generation, pipeline_ok = "changed", False
    early = update("full-update-prepublication", "failed", error_code="RULES_APPLY_FAILED")
    assert calls == ["apply"] and active_files() == original

    calls.clear()
    source_reads.clear()
    pipeline_ok, mihomo_ok = True, False
    late = update("full-update-postpublication", "failed", error_code="MIHOMO_RECONCILE_FAILED")
    assert late["result"]["stage"] == "reconcile"
    assert late["result"]["mihomo"] == {"ok": False, "stage": "reconcile"}
    assert calls == ["apply", "publish", "dnsmasq", "mihomo"]
    late_files = active_files()
    late_inputs = source_reads.copy()
    assert {kind for kind, _, _ in late_inputs} == {"direct", "vpn"}
    late_stamp = json.loads(texts["metadata_path"].read_bytes())
    assert late_stamp["last_job_id"] == late["job_id"]
    assert late_stamp["versions"][rules.RULESET_BIG_DIRECT] == "changed-direct"
    assert late_stamp["versions"][rules.RULESET_BIG_VPN] == "changed-vpn"

    calls.clear()
    source_reads.clear()
    mihomo_ok = True
    retried = update("full-update-same-generation-retry", "success")
    assert retried["job_id"] != late["job_id"]
    assert retried["result"]["stage"] == "commit" and retried["result"]["reconcile_complete"] is True
    assert calls == ["apply", "publish", "dnsmasq", "mihomo"]
    assert source_reads == late_inputs
    retry_stamp = json.loads(texts["metadata_path"].read_bytes())
    assert (retry_stamp["last_job_id"], retry_stamp["versions"]) == (
        retried["job_id"], late_stamp["versions"],
    )
    retry_files = active_files()
    for key in ("active_path", "big_direct_path", "big_vpn_path"):
        assert retry_files[key] == late_files[key]

    terminal_events = _http_event_rows(client, "audit", "job.terminal_outcome")
    [failed_event] = [event for event in terminal_events if event["job_id"] == late["job_id"]]
    [retry_event] = [event for event in terminal_events if event["job_id"] == retried["job_id"]]
    assert (failed_event["event_id"], failed_event["result"], failed_event["details"]["outcome"]) == (
        terminal_event_ids[late["job_id"]], "failed", "failed",
    )
    assert (retry_event["event_id"], retry_event["result"], retry_event["details"]["outcome"]) == (
        terminal_event_ids[retried["job_id"]], "success", "success",
    )
    assert retry_event["event_id"] != failed_event["event_id"]

    calls.clear()
    generation, mihomo_ok, dns_raises = "exception", True, True
    raised = update("full-update-postpublication-exception", "failed", error_code="JOB_HANDLER_FAILED")
    assert raised["result"] is None
    assert calls == ["apply", "publish", "dnsmasq"]
    raised_files = active_files()
    raised_stamp = json.loads(texts["metadata_path"].read_bytes())
    assert (raised_stamp["status"], raised_stamp["last_job_id"]) == ("success", raised["job_id"])

    for label, published in (("changed", late_files), ("exception", raised_files)):
        assert published["active_path"] == original["active_path"] == manual_active
        for kind in ("direct", "vpn"):
            value = f".{label}-{kind}.rules-fixture.invalid"
            assert published[f"big_{kind}_path"] == f"{value}\n".encode()
            assert f"{kind.upper()} {value}\n".encode() in published["effective_text_path"]
            assert any(
                row["source"] == f"big_{kind}" and row["value"] == value and row["action"] == kind.upper()
                for row in json.loads(published["effective_json_path"])["rules"]
            )

    job_ids_without_success_event = {unchanged["job_id"], early["job_id"], late["job_id"], raised["job_id"]}
    succeeded_job_ids = [row["details"]["job_id"] for row in _event_rows("rules_full_update_succeeded")]
    assert sorted(succeeded_job_ids) == sorted([seeded["job_id"], retried["job_id"]])
    assert not any(
        row["details"].get("job_id") in job_ids_without_success_event
        for row in _audit_rows("rules.manual_set_activated")
    )


def test_manual_active_set_audit_records_changed_set_once_without_rule_text() -> None:
    old_text = "DIRECT old.example\n"
    new_text = "VPN new.example\n"
    old_hash = hashlib.sha256(old_text.encode("utf-8")).hexdigest()
    new_hash = hashlib.sha256(new_text.encode("utf-8")).hexdigest()
    with db_session() as connection:
        connection.execute(
            "INSERT INTO jobs (job_id, job_type, status) VALUES ('job-manual-apply-audit', 'apply', 'success')"
        )

    context = set_event_context(request_id="rules-active-audit-request")
    try:
        mark_rules_job_success(
            job_id="job-manual-apply-audit",
            update_type="manual_apply",
            audit_change={
                "changed": True,
                "requested_by": "pytest:ui",
                "apply_id": "apply-manual-apply-audit",
                "previous_value": {"sha256": old_hash, "rule_count": 1},
                "new_value": {"sha256": new_hash, "rule_count": 1},
            },
        )
        mark_rules_job_success(
            job_id="job-manual-apply-audit",
            update_type="manual_apply",
            audit_change={"changed": False, "requested_by": "pytest:ui"},
        )
    finally:
        reset_event_context(context)

    rows = _audit_rows("rules.manual_set_activated")
    assert len(rows) == 1
    details = rows[0]["details"]
    assert details["actor"] == "pytest:ui"
    assert details["actor_attribution"] == "caller_supplied"
    assert details["job_id"] == "job-manual-apply-audit"
    assert details["apply_id"] == "apply-manual-apply-audit"
    assert details["previous_value"] == {"sha256": old_hash, "rule_count": 1}
    assert details["new_value"] == {"sha256": new_hash, "rule_count": 1}
    assert old_text not in json.dumps(details)
    assert new_text not in json.dumps(details)

    [summary] = _audit_summary_by_id(rows).values()
    assert {key: summary[key] for key in (
        "event_code", "entity_type", "entity_id", "action", "result", "source",
        "request_id", "job_id", "apply_id",
    )} == {
        "event_code": "rules.manual_set_activated",
        "entity_type": "rules",
        "entity_id": "manual-active",
        "action": "manual_rules_set_activated",
        "result": "success",
        "source": "rules_admin_api",
        "request_id": "rules-active-audit-request",
        "job_id": "job-manual-apply-audit",
        "apply_id": "apply-manual-apply-audit",
    }
    assert not {"outcome", "previous_value", "new_value"} & summary.keys()
    assert summary["details"]["outcome"] == "intent_committed"
    assert summary["details"]["previous_value"] == {"sha256": old_hash, "rule_count": 1}
    assert summary["details"]["new_value"] == {"sha256": new_hash, "rule_count": 1}
    encoded_summary = json.dumps(summary)
    assert "old.example" not in encoded_summary
    assert "new.example" not in encoded_summary


def test_global_mode_audit_records_only_actual_persistent_change() -> None:
    _commit_global_mode(mode="direct", requested_by="pytest", job_id="job-noop")
    assert _audit_rows("routing.global_mode_changed") == []

    _commit_global_mode(mode="vpn", requested_by="pytest", job_id="job-change")
    _commit_global_mode(mode="vpn", requested_by="pytest", job_id="job-noop-again")
    rows = _audit_rows("routing.global_mode_changed")
    assert len(rows) == 1
    details = rows[0]["details"]
    assert details["actor_attribution"] == "caller_supplied"
    assert details["previous_value"]["mode"] == "direct"
    assert details["new_value"]["mode"] == "vpn"


def test_global_server_mode_and_selective_default_audit_only_changes() -> None:
    _commit_global_server_mode(server_mode="auto", requested_by="pytest")
    assert _audit_rows("routing.server_mode_changed") == []
    _commit_global_server_mode(server_mode="fixed", requested_by="pytest", job_id="job-server-mode")
    _commit_global_server_mode(server_mode="fixed", requested_by="pytest")
    server_mode_rows = _audit_rows("routing.server_mode_changed")
    assert len(server_mode_rows) == 1
    assert server_mode_rows[0]["details"]["job_id"] == "job-server-mode"

    _commit_selective_default(selective_default="direct", requested_by="pytest")
    assert _audit_rows("routing.selective_default_changed") == []
    _commit_selective_default(selective_default="vpn", requested_by="pytest", job_id="job-default")
    _commit_selective_default(selective_default="vpn", requested_by="pytest")
    default_rows = _audit_rows("routing.selective_default_changed")
    assert len(default_rows) == 1
    assert default_rows[0]["details"]["previous_value"]["selective_default"] == "direct"
    assert default_rows[0]["details"]["new_value"]["selective_default"] == "vpn"


def test_global_fixed_server_audit_uses_hashed_reference_and_skips_noop() -> None:
    server_id = "sensitive-internal-server-reference"
    with db_session() as connection:
        connection.execute(
            "INSERT INTO servers (server_id, server_name, inventory_state) VALUES (?, 'Audit server', 'active')",
            (server_id,),
        )

    assert set_global_fixed_server(server_id, requested_by="pytest", job_id="job-fixed-server")["ok"]
    assert set_global_fixed_server(server_id, requested_by="pytest")["ok"]
    with db_session() as connection:
        connection.execute("UPDATE servers SET server_name = 'Renamed audit server' WHERE server_id = ?", (server_id,))
    assert clear_global_fixed_server(requested_by="pytest", job_id="job-clear-server")["ok"]
    assert clear_global_fixed_server(requested_by="pytest")["ok"]

    rows = _audit_rows("routing.global_fixed_server_changed")
    assert len(rows) == 2
    serialized = json.dumps([row["details"] for row in rows])
    assert server_id not in serialized
    assert all(row["details"]["actor_attribution"] == "caller_supplied" for row in rows)
    assert any(row["details"]["new_value"].get("server_ref") for row in rows)
    assert any(row["details"]["new_value"].get("server_label") == "Audit server" for row in rows)
    assert any(row["details"]["previous_value"].get("server_label") == "Renamed audit server" for row in rows)


def test_manual_rules_operational_log_is_allowlisted_recursively() -> None:
    full_text = "VPN sensitive.example\n"
    _log_mutation_result(
        {
            "intent": "apply_manual_rules",
            "ok": True,
            "requested_by": "pytest",
            "job_id": "job-rules-safe",
            "apply_id": "apply-rules-safe",
            "stage": "commit",
            "details": {
                "nested": {
                    "rules": {
                        "active_text": full_text,
                        "effective_counts": {"total": 1, "vpn": 1},
                    }
                },
                "validation": {"valid": True, "errors": []},
                "provider_url": "https://private.invalid/token-secret",
            },
        }
    )

    rows = _event_rows("manual_rules_apply_completed")
    assert len(rows) == 1
    details = rows[0]["details"]
    serialized = json.dumps(details)
    assert full_text not in serialized
    assert "private.invalid" not in serialized
    assert "token-secret" not in serialized
    assert details["job_id"] == "job-rules-safe"
    assert details["apply_id"] == "apply-rules-safe"
    assert details["stage"] == "commit"
    assert details["effective_counts"] == {"total": 1, "vpn": 1}
    assert details["manual_rule_set"]["sha256"]


def test_manual_rules_failed_apply_keeps_safe_error_and_request_context() -> None:
    context_token = set_event_context(request_id="req-manual-rules-apply")
    try:
        _log_mutation_result(
            {
                "intent": "apply_manual_rules",
                "ok": False,
                "requested_by": "pytest",
                "job_id": "job-rules-failed",
                "apply_id": "apply-rules-failed",
                "stage": "runtime_apply",
                "code": "RULES_APPLY_FAILED",
                "details": {"nested": {"debug": "private path /etc/fwrouter/secret"}},
            }
        )
    finally:
        reset_event_context(context_token)

    rows = _event_rows("manual_rules_apply_failed")
    assert len(rows) == 1
    details = rows[0]["details"]
    assert rows[0]["level"] == "error"
    assert details["error_code"] == "RULES_APPLY_FAILED"
    assert details["stage"] == "runtime_apply"
    assert details["request_id"] == "req-manual-rules-apply"
    assert details["job_id"] == "job-rules-failed"
    assert details["apply_id"] == "apply-rules-failed"
    assert "/etc/fwrouter/secret" not in json.dumps(details)


def test_module_mutations_emit_atomic_audit_events_only_for_changes() -> None:
    set_module_desired_state("watchdog", "disabled", requested_by="pytest", run_now=False)
    set_module_desired_state("watchdog", "disabled", requested_by="pytest", run_now=False)
    set_module_lifecycle_mode("vpn", "external", requested_by="pytest")

    desired = _audit_rows("module.desired_state_changed")
    lifecycle = _audit_rows("module.lifecycle_changed")
    assert len(desired) == 1
    assert len(lifecycle) == 1
    assert desired[0]["level"] == lifecycle[0]["level"] == "info"
    assert desired[0]["details"]["previous_value"] == {"desired_state": "enabled"}
    assert desired[0]["details"]["new_value"] == {"desired_state": "disabled"}
    assert lifecycle[0]["details"]["previous_value"] == {"lifecycle_mode": "managed"}
    assert lifecycle[0]["details"]["new_value"] == {"lifecycle_mode": "external"}


def test_subject_mode_and_server_assignment_audit_include_job_context_and_no_duplicate() -> None:
    _insert_subject("lan:audit-mode")
    _stage_subject_admin_mode(
        subject_id="lan:audit-mode",
        mode="vpn",
        requested_by="pytest",
        job_id="job-mode-audit",
    )
    mode_rows = _audit_rows("client.mode_changed")
    assert len(mode_rows) == 1
    assert mode_rows[0]["details"]["job_id"] == "job-mode-audit"
    assert mode_rows[0]["details"]["previous_value"]["desired_mode"] == "global"
    assert mode_rows[0]["details"]["new_value"]["desired_mode"] == "vpn"

    with db_session() as connection:
        connection.execute(
            "INSERT INTO servers (server_id, server_name, inventory_state) VALUES ('audit-assignment-server', 'Assignment server', 'active')"
        )
    assigned = set_subject_server_override(
        "lan:audit-mode",
        "audit-assignment-server",
        requested_by="pytest",
        job_id="job-assignment-audit",
    )
    assert assigned["ok"] is True
    assignment_rows = _audit_rows("server.assignment_changed")
    assert len(assignment_rows) == 1
    assert assignment_rows[0]["details"]["job_id"] == "job-assignment-audit"
    assert assignment_rows[0]["details"]["previous_value"] == {
        "server_id": None, "server_mode": "global", "server_label": None,
    }
    assert assignment_rows[0]["details"]["new_value"] == {
        "server_id": "audit-assignment-server", "server_mode": "fixed", "server_label": "Assignment server",
    }
    cleared = clear_subject_server_override("lan:audit-mode", requested_by="pytest")
    assert cleared["ok"] is True
    assignment_rows = _audit_rows("server.assignment_changed")
    clear_row = next(row for row in assignment_rows if row["details"]["new_value"].get("server_mode") == "global")
    assert clear_row["details"]["previous_value"] == {
        "server_id": "audit-assignment-server", "server_mode": "fixed", "server_label": "Assignment server",
    }
    assert clear_row["details"]["new_value"] == {
        "server_id": None, "server_mode": "global", "server_label": None,
    }

    before = len(_audit_rows("client.mode_changed"))
    _log_mutation_result({
        "ok": True,
        "intent": "set_subject_admin_mode",
        "job_id": "job-mode-audit",
        "requested_by": "pytest",
        "audit_context": {"action": "mode_changed", "entity_id": "lan:audit-mode"},
    })
    assert len(_audit_rows("client.mode_changed")) == before


def test_runtime_apply_failure_after_committed_intent_is_a_separate_operational_event() -> None:
    job_id = "job-mode-runtime-failed-audit"
    _log_mutation_result({
        "ok": False,
        "intent": "set_subject_admin_mode",
        "job_id": job_id,
        "requested_by": "pytest",
        "stage": "runtime_apply",
        "code": "RUNTIME_APPLY_FAILED",
        "audit_context": {
            "action": "mode_changed",
            "entity_type": "subject",
            "entity_id": "lan:audit-runtime-failure",
            "previous_value": {"desired_mode": "global"},
            "new_value": {"desired_mode": "vpn"},
        },
    })

    assert not any(item["details"].get("job_id") == job_id for item in _audit_rows("client.mode_changed"))
    with db_session() as connection:
        failure = connection.execute(
            "SELECT level, details_json FROM operational_logs WHERE details_json LIKE ?",
            (f'%"job_id": "{job_id}"%',),
        ).fetchall()
    failure_events = [json.loads(row["details_json"]) for row in failure]
    operational = {event.get("event_code"): event for event in failure_events}
    assert operational["admin.audit_event_missing"]["outcome"] == "committed_intent_missing_audit"
    assert operational["client.mode_apply_failed"]["outcome"] == "runtime_apply_failed_after_intent_commit"


def test_xray_client_alias_success_normalizes_existing_event_without_raw_alias(monkeypatch) -> None:
    class FakeAdapter:
        def update_client_alias(self, client_id: str, alias: str | None) -> XrayApplyResult:
            return XrayApplyResult(ok=True, message="Alias updated.", details={})

    monkeypatch.setattr(xray_clients, "_xray_managed_runtime_blocked", lambda operation: None)
    monkeypatch.setattr(xray_clients, "_xray_adapter", lambda: FakeAdapter())
    monkeypatch.setattr(xray_clients, "_client_alias_map", lambda: {"sensitive-client-id": "Old alias"})
    monkeypatch.setattr(xray_clients, "_set_local_alias", lambda client_id, alias: None)

    result = xray_clients.update_xray_client_alias(
        "sensitive-client-id",
        alias="New alias",
        requested_by="pytest",
    )

    assert result["ok"] is True
    rows = _audit_rows("client.alias_changed")
    assert len(rows) == 1
    row = rows[0]
    assert row["event_type"] == "xray_client_alias_updated"
    details = row["details"]
    assert details["actor"] == "pytest"
    assert details["actor_attribution"] == "caller_supplied"
    assert details["previous_value"] == {"alias_present": True, "alias_label": "Old alias"}
    assert details["new_value"] == {"alias_present": True, "alias_label": "New alias"}
    serialized = json.dumps(details)
    assert "sensitive-client-id" not in serialized
    assert "Old alias" in serialized
    assert "New alias" in serialized


def test_xray_client_alias_audit_omits_unsafe_alias_snapshots(monkeypatch) -> None:
    class FakeAdapter:
        def update_client_alias(self, client_id: str, alias: str | None) -> XrayApplyResult:
            return XrayApplyResult(ok=True, message="Alias updated.", details={})

    monkeypatch.setattr(xray_clients, "_xray_managed_runtime_blocked", lambda operation: None)
    monkeypatch.setattr(xray_clients, "_xray_adapter", lambda: FakeAdapter())
    monkeypatch.setattr(xray_clients, "_client_alias_map", lambda: {"safe-client-id": "Safe old alias"})
    monkeypatch.setattr(xray_clients, "_set_local_alias", lambda client_id, alias: None)
    raw_alias = "https://example.test/client/token"

    xray_clients.update_xray_client_alias("safe-client-id", alias=raw_alias, requested_by="pytest")

    row = _audit_rows("client.alias_changed")[-1]
    assert row["details"]["previous_value"]["alias_label"] == "Safe old alias"
    assert "alias_label" not in row["details"]["new_value"]
    assert "entity_label" not in row["details"]
    assert raw_alias not in json.dumps(row["details"])


def test_xray_client_create_audit_preserves_legacy_type_without_client_id(monkeypatch) -> None:
    raw_client_id = "create-client-uuid-secret"

    class FakeAdapter:
        def create_client(self, *, alias: str | None, email: str | None) -> XrayApplyResult:
            return XrayApplyResult(
                ok=True,
                message="Created.",
                details={
                    "stage": "completed",
                    "client": {
                        "client_id": raw_client_id,
                        "client_uuid": raw_client_id,
                        "email": None,
                        "enabled": True,
                        "raw": {},
                    },
                },
            )

    subscription_service = __import__("fwrouter_api.services.xray_subscription_service", fromlist=["export_xray_subscription"])
    monkeypatch.setattr(xray_clients, "_xray_managed_runtime_blocked", lambda operation: None)
    monkeypatch.setattr(xray_clients, "_xray_client_create_preflight", lambda **kwargs: {"ok": True})
    monkeypatch.setattr(xray_clients, "_xray_adapter", lambda: FakeAdapter())
    monkeypatch.setattr(xray_clients, "_sync_xray_inventory", lambda requested_by: {"ok": True})
    monkeypatch.setattr(xray_clients, "_set_local_alias", lambda client_id, alias: None)
    monkeypatch.setattr(xray_clients, "_materialize_xray_runtime_bindings", lambda **kwargs: {"ok": True})
    monkeypatch.setattr(xray_clients, "verify_xray_client_runtime_convergence", lambda **kwargs: {"ok": True})
    monkeypatch.setattr(subscription_service, "export_xray_subscription", lambda client_id: {"ok": True, "subscription_uri": None})

    payload = xray_clients.create_xray_client(alias="Test client", requested_by="pytest")

    assert payload["ok"] is True
    expected_entity_id = xray_clients._xray_audit_entity_ref(raw_client_id)
    row = next(item for item in _audit_rows("client.created") if item["details"].get("entity_id") == expected_entity_id)
    assert row["event_type"] == "external_client.created"
    assert row["level"] == "info"
    assert row["subject_id"] is None
    assert row["details"]["event_category"] == "audit"
    assert row["details"]["entity_id"] == expected_entity_id
    assert raw_client_id not in json.dumps(row["details"])


def test_xray_client_delete_audit_preserves_legacy_type_without_client_id(monkeypatch) -> None:
    raw_client_id = "delete-client-uuid-secret"

    class FakeAdapter:
        def delete_client(self, client_id: str) -> XrayApplyResult:
            return XrayApplyResult(
                ok=True,
                message="Deleted.",
                details={"stage": "completed", "client": {"client_id": raw_client_id, "email": None}},
            )

    monkeypatch.setattr(xray_clients, "_xray_managed_runtime_blocked", lambda operation: None)
    monkeypatch.setattr(xray_clients, "_xray_adapter", lambda: FakeAdapter())
    monkeypatch.setattr(xray_clients, "_sync_xray_inventory", lambda requested_by: {"ok": True})
    monkeypatch.setattr(xray_clients, "cleanup_xray_client_projection", lambda client_id: {
        "subject_ids": [], "subjects_deleted": 0, "server_overrides_deleted": 0, "user_overrides_deleted": 0,
    })
    monkeypatch.setattr(xray_clients, "_materialize_xray_runtime_bindings", lambda **kwargs: {"ok": True})
    monkeypatch.setattr(xray_clients, "verify_xray_client_runtime_convergence", lambda **kwargs: {"ok": True})

    payload = xray_clients.delete_xray_client(raw_client_id, requested_by="pytest")

    assert payload["ok"] is True
    expected_entity_id = xray_clients._xray_audit_entity_ref(raw_client_id)
    row = next(item for item in _audit_rows("client.deleted") if item["details"].get("entity_id") == expected_entity_id)
    assert row["event_type"] == "external_client.deleted"
    assert row["level"] == "info"
    assert row["subject_id"] is None
    assert row["details"]["event_category"] == "audit"
    assert row["details"]["entity_id"] == expected_entity_id
    assert raw_client_id not in json.dumps(row["details"])


@pytest.mark.parametrize("active", [True, False])
def test_repeat_server_clear_audits_only_active_assignment(monkeypatch, active):
    from contextlib import contextmanager
    from fwrouter_api.services import server_subject_overrides

    key = "lan:repeat-assignment"
    _insert_subject(key)
    with db_session() as connection:
        connection.execute("INSERT INTO servers (server_id, server_name, inventory_state) VALUES ('fixed', 'Fixed', 'active')")
        connection.execute(
            """INSERT INTO subject_server_overrides (subject_id, selected_server_id, selected_until)
               VALUES (?, 'fixed', datetime('now', ?))""", (key, "+1 day" if active else "-1 day"),
        )

    statements = []

    @contextmanager
    def traced_session():
        with db_session() as connection:
            connection.set_trace_callback(lambda sql: statements.append(sql.strip().upper()))
            yield connection

    monkeypatch.setattr(server_subject_overrides, "db_session", traced_session)
    first = clear_subject_server_override(key, requested_by="pytest")
    assert first["cleared_override"]["selected_server_id"] == "fixed"
    assert statements[0] == "BEGIN IMMEDIATE"
    assert clear_subject_server_override(key, requested_by="pytest")["cleared_override"] is None
    rows = _audit_rows("server.assignment_changed")
    assert len(rows) == int(active)
    if active:
        assert rows[0]["details"]["previous_value"]["server_id"] == "fixed"
        assert rows[0]["details"]["new_value"]["server_mode"] == "global"
