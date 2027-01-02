from __future__ import annotations

import sqlite3
import pytest
from fastapi.testclient import TestClient
from _test_support import (
    configure_test_state_dir, database_table_diff, database_table_snapshot,
)

from fwrouter_api.db.connection import db_session, get_db_path
from fwrouter_api.main import create_app


def _table_rows(table: str) -> list[dict[str, object]]:
    with db_session() as connection:
        rows = connection.execute(f'SELECT * FROM "{table}"').fetchall()
    return [dict(row) for row in rows]


def test_state_endpoints_are_get_only_and_read_only(monkeypatch) -> None:
    monkeypatch.setattr("fwrouter_api.services.dnsmasq._discover_router_dns_bindings", lambda: [])
    monkeypatch.setattr("fwrouter_api.services.state_projection.read_live_dataplane_payload", lambda: {"ok": True})
    monkeypatch.setattr("fwrouter_api.services.state_projection.read_applied_manifest", lambda: {"ok": True})
    monkeypatch.setattr(
        "fwrouter_api.services.state_projection.build_runtime_enforcement_state",
        lambda **_: {
            "traffic_enforcement_guaranteed": True,
            "enforcement_level": "global_direct_enforced",
            "active_mode_matches_intent": True,
            "live_global_mode": "direct",
            "live_selective_default": "direct",
            "supported_modes": {"direct": True, "selective": True, "vpn": True},
        },
    )
    client = TestClient(create_app(enable_startup_tasks=False))
    before = database_table_snapshot()

    for path in (
        "/api/v2/state/system",
        "/api/v2/state/modules",
        "/api/v2/state/subjects",
        "/api/v2/state/routing",
        "/api/v2/state/watchdog",
        "/api/v2/state/rules",
        "/api/v2/state/xray",
        "/api/v2/state/vpn",
    ):
        response = client.get(path)
        assert response.status_code == 200
        assert response.json()["ok"] is True

    after = database_table_snapshot()
    assert after == before, database_table_diff(before, after)


def test_read_endpoints_do_not_bootstrap_builtin_subjects_or_routing_state(monkeypatch) -> None:
    monkeypatch.setattr("fwrouter_api.services.dnsmasq._discover_router_dns_bindings", lambda: [])
    monkeypatch.setattr("fwrouter_api.services.dataplane_status._read_live_dataplane_payload", lambda: None)
    monkeypatch.setattr("fwrouter_api.services.dataplane_status.read_applied_manifest", lambda: None)
    monkeypatch.setattr("fwrouter_api.services.dataplane_status.probe_live_global_mode", lambda: {"ok": True, "mode": "direct"})
    monkeypatch.setattr("fwrouter_api.services.state_projection.read_live_dataplane_payload", lambda: None)
    monkeypatch.setattr("fwrouter_api.services.state_projection.read_applied_manifest", lambda: None)
    monkeypatch.setattr("fwrouter_api.services.state_snapshot.read_live_dataplane_payload", lambda: None)
    monkeypatch.setattr("fwrouter_api.services.state_snapshot.read_applied_manifest", lambda: None)
    monkeypatch.setattr("fwrouter_api.services.reconcile.read_live_dataplane_payload", lambda: None)

    client = TestClient(create_app(enable_startup_tasks=False))
    before_snapshot = database_table_snapshot()
    before_subjects = _table_rows("subjects")
    before_routing = _table_rows("routing_global_state")

    for path in (
        "/api/v2/system/summary",
        "/api/v2/state/system",
        "/api/v2/state/subjects",
        "/api/v2/diagnose",
        "/api/v2/reconcile",
    ):
        response = client.get(path)
        assert response.status_code == 200

    after_snapshot = database_table_snapshot()
    assert after_snapshot == before_snapshot, database_table_diff(before_snapshot, after_snapshot)
    assert _table_rows("subjects") == before_subjects
    assert _table_rows("routing_global_state") == before_routing


@pytest.mark.no_database_autoinit
def test_system_summary_get_does_not_initialize_empty_database(monkeypatch, tmp_path) -> None:
    configure_test_state_dir(monkeypatch, tmp_path)
    db_path = get_db_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(db_path) as connection:
        connection.execute("CREATE TABLE fixture_only (value TEXT)")
    db_path.chmod(0o640)
    before_bytes = db_path.read_bytes()
    before_mode = db_path.stat().st_mode & 0o777

    client = TestClient(create_app(enable_startup_tasks=False))

    with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True) as connection:
        before_tables = connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
        ).fetchall()

    response = client.get("/api/v2/system/summary")

    with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True) as connection:
        after_tables = connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
        ).fetchall()

    assert response.status_code == 200
    assert response.json()["ok"] is False
    assert [row[0] for row in after_tables] == [row[0] for row in before_tables]
    assert db_path.read_bytes() == before_bytes
    assert db_path.stat().st_mode & 0o777 == before_mode


def test_public_system_responses_do_not_expose_database_paths_or_exceptions(
    monkeypatch,
    isolated_host_observations,
) -> None:
    from fwrouter_api.routes import system

    def failed_db_session():
        raise sqlite3.OperationalError("unable to open /srv/private/fwrouter.db")

    with monkeypatch.context() as faultpatch:
        faultpatch.setattr(system, "db_session", failed_db_session)
        faultpatch.setattr(system, "get_cached_schema_state", failed_db_session)
        client = TestClient(create_app(enable_startup_tasks=False))

        for path in ("/api/v2/health", "/api/v2/system/summary"):
            payload = client.get(path).json()
            assert payload["ok"] is False
            assert payload["error"]["code"] == "DATABASE_UNAVAILABLE"
            assert payload["error"]["message"] == "The control-plane database is unavailable."
            assert "/srv/private" not in str(payload)
            assert "unable to open" not in str(payload)

    response = TestClient(create_app(enable_startup_tasks=False)).get("/api/v2/system/summary")
    assert response.status_code == 200
    payload = response.json()
    assert payload["ok"] is True
    assert "paths" not in payload["data"]
    from fwrouter_api.services import runtime_prewarm

    assert runtime_prewarm._PREWARM_RUNNING is True


def test_routing_global_get_does_not_expire_fixed_server_ttl(
    monkeypatch,
    isolated_host_observations,
) -> None:
    with db_session() as connection:
        connection.execute(
            """
            INSERT INTO servers (
                server_id,
                server_name,
                provider_name,
                inventory_state
            )
            VALUES ('server-old', 'server-old', 'pytest', 'active')
            """
        )
        connection.execute(
            """
            INSERT INTO routing_global_state (
                id,
                desired_mode,
                applied_mode,
                selective_default,
                server_mode,
                desired_fixed_server_id,
                applied_fixed_server_id,
                fixed_server_until,
                apply_state
            )
            VALUES (
                1,
                'vpn',
                'vpn',
                'direct',
                'fixed',
                'server-old',
                'server-old',
                '2026-01-01 00:00:00',
                'clean'
            )
            """
        )
    before = _table_rows("routing_global_state")
    client = TestClient(create_app(enable_startup_tasks=False))

    response = client.get("/api/v2/routing/global")

    assert response.status_code == 200
    assert response.json()["data"]["routing"]["server_mode"] == "fixed"
    assert _table_rows("routing_global_state") == before


def test_state_subject_endpoint_returns_canonical_fields(monkeypatch) -> None:
    with db_session() as connection:
        connection.execute(
            """
            INSERT INTO subjects (
                subject_id, subject_type, subject_role, implementation_kind, stable_key,
                display_name, desired_mode, applied_mode, apply_state, runtime_state, is_active
            )
            VALUES ('lan:route-test', 'lan', 'lan_client', 'lan', 'lan:route-test',
                    'LAN route test', 'global', NULL, 'clean', 'active', 1)
            """
        )
        connection.execute(
            """
            INSERT INTO subject_lan (subject_id, ip_address)
            VALUES ('lan:route-test', '192.168.50.20')
            """
        )
    monkeypatch.setattr(
        "fwrouter_api.services.state_projection.build_runtime_enforcement_state",
        lambda **_: {
            "supported_modes": {"direct": True, "selective": True, "vpn": True},
            "traffic_enforcement_guaranteed": True,
            "enforcement_level": "global_direct_enforced",
            "active_mode_matches_intent": True,
        },
    )
    client = TestClient(create_app(enable_startup_tasks=False))

    response = client.get("/api/v2/state/subjects/lan:route-test")

    assert response.status_code == 200
    subject = response.json()["data"]["subject"]
    assert subject["intent"]["mode"] == "global"
    assert subject["execution"]["apply_state"] == "clean"
    assert "intent" in subject
    assert "legacy" not in subject
    assert "projection" in subject
