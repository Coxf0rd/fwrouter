from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path

import pytest
from _example_provider import provider_catalog as provider_catalog

pytestmark = pytest.mark.usefixtures("provider_catalog")


def test_provider_admin_member_projection_keeps_current_applied_and_preferences_separate(monkeypatch) -> None:
    from fwrouter_api.db import provider_managed as store
    from fwrouter_api.services import provider_admin_projection as projection
    from fwrouter_api.services import provider_managed

    binding = {
        "source_ref": "src:" + "a" * 64,
        "provider_id": "example",
        "logical_server_id": "logical-provider",
        "protocol": "hysteria2",
        "observed_protocol": "hysteria2",
        "enabled": 1,
        "binding_revision": 4,
        "current_member_id": "102",
        "current_location_id": "us",
        "applied_member_id": "101",
        "applied_protocol": "hysteria2",
        "applied_at": 1234.0,
        "applied_revision": 3,
    }
    members = [
        {"provider_member_id": "101", "location_id": "us", "protocol": "hysteria2", "auto_enabled": 0, "priority": -1, "advertised": 1},
        {"provider_member_id": "102", "location_id": "us", "protocol": "hysteria2", "auto_enabled": 1, "priority": 3, "advertised": 0},
    ]

    @contextmanager
    def fake_db_session():
        yield object()

    monkeypatch.setattr(projection, "db_session", fake_db_session)
    monkeypatch.setattr(store, "list_bindings", lambda _conn: [binding])
    monkeypatch.setattr(store, "list_members", lambda _conn, _source: members)
    monkeypatch.setattr(store, "location_labels", lambda _conn, _source: {"us": "United States"})
    monkeypatch.setattr(provider_managed, "provider_runtime_member_id", lambda b, member, protocol: f"sub:{b['source_ref']}:{member}:{protocol}")

    rows = projection.provider_members_by_logical_id(["logical-provider"])["logical-provider"]

    applied, current = rows
    assert applied["member_id"] == "sub:src:" + "a" * 64 + ":101:hysteria2"
    assert applied["location_label"] == "United States"
    assert applied["is_provider_applied"] is False
    assert applied["is_provider_current"] is False
    assert applied["auto_enabled"] is False
    assert applied["priority"] == -1
    assert current["is_provider_current"] is True
    assert current["is_provider_applied"] is False
    assert current["auto_enabled"] is True
    assert current["priority"] == 3
    assert current["provider_advertised"] is False
    assert current["is_active"] is True


def test_runtime_logical_projection_shows_provider_only_intent_as_unknown(monkeypatch) -> None:
    from fwrouter_api.services import logical_topology

    member = {
        "member_id": "sub:provider:member-a",
        "runtime_name": "sub:provider:member-a",
        "provider_member_id": "member-a",
        "provider_source_ref": "src:" + "b" * 64,
        "provider_protocol": "hysteria2",
        "location_id": "us",
        "location_label": "United States",
        "provider_member_ordinal": 1,
        "is_provider_member": True,
        "is_provider_current": True,
        "is_provider_applied": False,
        "auto_enabled": True,
        "priority": 0,
        "is_active": True,
    }
    monkeypatch.setattr(logical_topology, "get_logical_topologies", lambda _ids: {})
    monkeypatch.setattr(logical_topology, "_provider_members_for_logical_ids", lambda _ids: {"logical-provider": [dict(member)]})

    topology = logical_topology.get_runtime_logical_topologies(["logical-provider"])["logical-provider"]

    assert topology["health"]["status"] == "unknown"
    assert topology["health"]["usable_members"] == 0
    assert topology["health"]["total_members"] == 1
    projected, = topology["members"]
    assert projected["status"] == "unknown"
    assert projected["latency_ms"] is None
    assert projected["is_provider_current"] is True
    assert projected["is_provider_applied"] is False
    assert projected["is_effective_active"] is False
    assert projected["provider_member_id"] == "member-a"


def test_runtime_logical_projection_preserves_local_health_only_for_applied_identity(monkeypatch) -> None:
    from fwrouter_api.services import logical_topology

    provider_row = {
        "member_id": "sub:provider:member-a", "runtime_name": "runtime-member-a",
        "provider_member_id": "member-a", "provider_source_ref": "src:" + "c" * 64,
        "provider_protocol": "hysteria2", "location_id": "us", "location_label": "United States",
        "provider_member_ordinal": 1, "is_provider_member": True,
        "is_provider_current": False, "is_provider_applied": True,
        "auto_enabled": True, "priority": 1, "is_active": True,
    }
    topology = {
        "logical_server_id": "logical-provider", "topology_kind": "provider_managed",
        "selection_policy": "provider_managed", "active_member_id": "sub:provider:member-a",
        "active_member_source": "runtime_native", "runtime_observation_ok": True,
        "effective_latency_ms": 82, "health": {"status": "usable", "usable_members": 1, "total_members": 1},
        "members": [{"member_id": "sub:provider:member-a", "runtime_name": "runtime-member-a",
                     "member_order": 0, "is_active": True, "is_effective_active": True,
                     "presentation_index": 1, "status": "healthy", "fresh": True, "stale": False,
                     "latency_ms": 82, "checked_at": "2026-10-01 00:00:00", "freshness": "fresh"}],
    }
    monkeypatch.setattr(logical_topology, "_provider_members_for_logical_ids", lambda _ids: {"logical-provider": [dict(provider_row)]})
    projected = {"logical-provider": topology}
    logical_topology._merge_provider_members(projected, ["logical-provider"], provider_members={"logical-provider": [dict(provider_row)]})

    member, = projected["logical-provider"]["members"]
    assert member["status"] == "healthy"
    assert member["latency_ms"] == 82
    assert member["is_provider_applied"] is True
    assert member["is_effective_active"] is True
    assert member["is_provider_current"] is False
    assert member["runtime_name"] == "runtime-member-a"
    assert member["is_active"] is True


def test_revision_mismatch_clears_health_and_rebuilds_provider_group_summary() -> None:
    from fwrouter_api.services import logical_topology

    provider_row = {
        "member_id": "sub:provider:member-a", "runtime_name": "synthetic-provider-hash",
        "provider_member_id": "member-a", "provider_source_ref": "src:" + "e" * 64,
        "provider_protocol": "hysteria2", "provider_binding_revision": 9,
        "provider_advertised": True, "location_id": "us", "location_label": "United States",
        "provider_member_ordinal": 1, "is_provider_member": True,
        "is_provider_current": False, "is_provider_applied": False,
        "auto_enabled": True, "priority": 1, "is_active": True,
    }
    topology = {
        "logical_server_id": "logical-provider", "topology_kind": "provider_managed",
        "selection_policy": "provider_managed", "active_member_id": "sub:provider:member-a",
        "active_member_source": "runtime_native", "runtime_observation_ok": True,
        "effective_latency_ms": 82,
        "health": {"status": "usable", "usable_members": 1, "total_members": 1},
        "health_reason": "effective_member_healthy", "breakdown": {"healthy": 1, "failed": 0, "stale": 0, "unknown": 0, "unsupported": 0},
        "members": [{"member_id": "sub:provider:member-a", "runtime_name": "actual-runtime-endpoint",
                     "member_order": 0, "is_active": True, "is_effective_active": True,
                     "presentation_index": 1, "status": "healthy", "fresh": True, "stale": False,
                     "latency_ms": 82, "checked_at": "2026-10-01 00:00:00", "freshness": "fresh"}],
    }
    topologies = {"logical-provider": topology}
    logical_topology._merge_provider_members(
        topologies, ["logical-provider"], provider_members={"logical-provider": [provider_row]},
    )

    result = topologies["logical-provider"]
    member, = result["members"]
    assert member["runtime_name"] == "actual-runtime-endpoint"
    assert member["is_active"] is True
    assert member["status"] == "unknown"
    assert member["latency_ms"] is None
    assert result["effective_latency_ms"] is None
    assert result["health"] == {"status": "unknown", "usable_members": 0, "total_members": 1}
    assert result["breakdown"] == {"healthy": 0, "failed": 0, "stale": 0, "unknown": 1, "unsupported": 0}
    assert result["health_reason"] == "health_evidence_incomplete"


def test_readvertised_member_keeps_inactive_runtime_history_out_of_health() -> None:
    from fwrouter_api.services import logical_topology

    topology = {"active_member_id": "b", "members": [
        {"member_id": "a", "is_active": False, "status": "healthy", "latency_ms": 12},
        {"member_id": "b", "is_active": True, "is_effective_active": True,
         "status": "healthy", "fresh": True, "latency_ms": 91},
    ]}
    advertised = {"is_provider_member": True, "provider_advertised": True,
                  "is_active": True, "is_provider_applied": False}
    logical_topology._merge_provider_members({"root": topology}, ["root"], provider_members={"root": [
        dict(advertised, member_id="a"),
        {"member_id": "b", "is_provider_member": True, "provider_advertised": False,
         "is_provider_current": True, "is_provider_applied": True, "is_active": True},
        dict(advertised, member_id="c"),
    ]})

    previous, current, new = topology["members"]
    assert previous["member_id"] == "a" and previous["provider_advertised"] is True
    assert previous["is_active"] is False and previous["is_effective_active"] is False
    assert previous["status"] == "unknown" and previous["latency_ms"] is None
    assert current["member_id"] == "b" and current["is_effective_active"] is True
    assert new["member_id"] == "c" and new["provider_advertised"] is True
    assert topology["effective_latency_ms"] == 91
    assert topology["health"] == {"status": "usable", "usable_members": 1, "total_members": 2}


def test_servers_api_enriches_existing_logical_row_and_only_adds_missing_provider_group(monkeypatch, tmp_path: Path) -> None:
    from _test_support import configure_test_state_dir
    from fwrouter_api.db.connection import initialize_database
    from fwrouter_api.services import custom_servers, logical_topology, provider_admin_projection

    configure_test_state_dir(monkeypatch, tmp_path)
    initialize_database()
    existing = {"server_id": "logical-provider", "server_name": "Existing name", "kind": "vpn_server"}
    monkeypatch.setattr(custom_servers, "list_servers", lambda **_kwargs: [dict(existing)])
    monkeypatch.setattr(custom_servers, "enrich_server_with_custom_metadata", lambda server: server)
    monkeypatch.setattr(provider_admin_projection, "provider_members_by_logical_id", lambda: {"logical-provider": [], "logical-new": []})
    monkeypatch.setattr(logical_topology, "get_runtime_logical_topology", lambda _logical_id: {
        "topology_kind": "provider_managed", "selection_policy": "provider_managed",
        "active_member_id": None, "active_member_source": "runtime_unavailable",
        "runtime_observation_ok": False, "effective_latency_ms": None,
        "health": {"status": "unknown", "usable_members": 0, "total_members": 0},
        "health_reason": "runtime_not_applied", "members": [],
    })

    servers = custom_servers.list_servers_api(inventory_state="active", limit=20)
    by_id = {server["server_id"]: server for server in servers}

    assert set(by_id) == {"logical-provider", "logical-new"}
    assert by_id["logical-provider"]["provider_admin_group"] is True
    assert by_id["logical-provider"]["server_name"] == "Existing name"
    assert by_id["logical-provider"]["kind"] == "vpn_server"
    assert by_id["logical-new"]["provider_group_label"] == "Provider vpn"
    assert by_id["logical-new"]["kind"] == "provider_vpn"
    assert by_id["logical-new"]["topology"]["health_status"] == "unknown"


def test_servers_api_filters_real_groups_before_synthesis_and_limits_projection(monkeypatch, tmp_path: Path) -> None:
    from _test_support import configure_test_state_dir
    from fwrouter_api.db.connection import db_session, initialize_database
    from fwrouter_api.services import custom_servers, logical_topology, provider_admin_projection, server_inventory

    configure_test_state_dir(monkeypatch, tmp_path)
    initialize_database()
    rows = [
        ("visible", "Alpha", "active", 0, 0),
        ("auto", "Beta", "active", 1, 0),
        ("listed", "Gamma", "active", 0, 1),
        ("second", "Zebra", "active", 0, 0),
        ("truncated", "Zulu", "active", 0, 0),
        ("inactive", "Earlier", "missing", 0, 0),
    ]
    with db_session() as connection:
        connection.executemany(
            "INSERT INTO servers (server_id, server_name, inventory_state) VALUES (?, ?, ?)",
            [row[:3] for row in rows],
        )
        connection.executemany(
            "INSERT INTO server_preferences (server_id, vpn_auto, global_list) VALUES (?, ?, ?)",
            [(row[0], row[3], row[4]) for row in rows],
        )

    groups = ["auto", "listed", "inactive", "truncated", "first-new", "next-new", "last-new", "visible"]
    monkeypatch.setattr(provider_admin_projection, "provider_members_by_logical_id", lambda: {key: [] for key in groups})
    monkeypatch.setattr(server_inventory, "get_runtime_logical_topologies", lambda _ids: {})
    monkeypatch.setattr(server_inventory, "get_runtime_logical_topology", lambda _id: None)
    projected = []
    monkeypatch.setattr(logical_topology, "get_runtime_logical_topology", lambda key: projected.append(key) or {})

    servers = custom_servers.list_servers_api(inventory_state="active", vpn_auto=False, global_list=False, limit=2)
    assert [row["server_id"] for row in servers] == ["visible", "first-new"]
    assert servers[0]["provider_admin_group"] is True and servers[0]["server_name"] == "Alpha"
    assert servers[1]["kind"] == "provider_vpn"
    assert projected == ["first-new", "next-new"]

    projected.clear()
    for limit in (1, 2):
        servers = custom_servers.list_servers_api(vpn_auto=True, include_virtual_xray_vpn_auto=True, limit=limit)
        assert [row["server_id"] for row in servers] == ["auto", custom_servers.VIRTUAL_XRAY_VPN_AUTO_SERVER_ID][:limit]
    assert projected == []


def test_servers_and_logical_members_endpoints_project_provider_intent_locally(monkeypatch, tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    from fwrouter_api.core.config import get_settings
    from fwrouter_api.db.connection import db_session, initialize_database
    from fwrouter_api.db import provider_managed as store
    from fwrouter_api.main import create_app
    from fwrouter_api.services.provider_managed import provider_runtime_member_id

    monkeypatch.setenv("FWROUTER_STATE_DIR", str(tmp_path / "state"))
    get_settings.cache_clear()
    initialize_database()
    source_ref = "src:" + "d" * 64
    binding = {
        "source_ref": source_ref,
        "provider_id": "example",
        "logical_server_id": "logical-provider-api",
        "protocol": "hysteria2",
    }
    with db_session() as connection:
        binding = store.save_binding(
            connection, source_ref, "example", "123", "logical-provider-api", "hysteria2", True,
        )
        store.save_locations(connection, source_ref, [{"id": "us", "name": "United States"}])
        store.save_members(connection, source_ref, [{
            "provider_member_id": "901", "location_id": "us", "protocol": "hysteria2",
        }], revision=binding["binding_revision"])
        store.record_config(connection, source_ref, binding["binding_revision"], {
            "server_id": "901", "location_id": "us", "protocol": "hysteria2",
        }, expected_binding_revision=binding["binding_revision"])
        connection.execute("UPDATE provider_members SET advertised=0 WHERE source_ref=? AND provider_member_id='901'", (source_ref,))
        store.update_member_preference(
            connection, source_ref, "901", "us", "hysteria2", auto_enabled=False, priority=-1,
            expected_binding_revision=binding["binding_revision"],
        )

    client = TestClient(create_app(enable_startup_tasks=False))
    servers_response = client.get("/api/v2/servers?inventory_state=active&limit=1000")
    assert servers_response.status_code == 200
    [server] = servers_response.json()["data"]["servers"]
    assert server["server_id"] == "logical-provider-api"
    assert server["server_name"] == "Provider vpn"
    assert server["kind"] == "provider_vpn"
    assert server["topology"]["health_status"] == "unknown"
    assert server["topology"]["effective_latency_ms"] is None

    members_response = client.get("/api/v2/servers/logical-provider-api/members")
    assert members_response.status_code == 200
    topology = members_response.json()["data"]["topology"]
    [member] = topology["members"]
    assert topology["health"]["status"] == "unknown"
    assert member["member_id"] == provider_runtime_member_id(binding, "901", "hysteria2")
    assert member["location_label"] == "United States"
    assert member["provider_member_id"] == "901"
    assert member["provider_advertised"] is False
    assert member["is_active"] is True
    assert member["is_provider_current"] is True
    assert member["auto_enabled"] is False
    assert member["priority"] == -1
    assert member["latency_ms"] is None
    assert member["is_provider_applied"] is False
    assert member["is_effective_active"] is False


def test_members_get_readvertises_previous_provider_member_without_reactivating_it(
    monkeypatch, tmp_path: Path, isolated_host_observations,
) -> None:
    import json
    from types import SimpleNamespace

    from fastapi.testclient import TestClient

    from _test_support import configure_test_state_dir_without_schedulers, database_table_snapshot
    from fwrouter_api.db import provider_managed as store
    from fwrouter_api.db.connection import db_session, initialize_database
    from fwrouter_api.main import create_app
    from fwrouter_api.services import logical_topology
    from fwrouter_api.services.provider_managed import provider_runtime_member_id

    configure_test_state_dir_without_schedulers(monkeypatch, tmp_path)
    initialize_database()
    ref, logical_id, protocol, location = "src:" + "d" * 64, "logical-provider-api", "hysteria2", "6"
    previous, current, alternative = "901", "902", "903"
    with db_session() as connection:
        connection.execute("INSERT INTO servers (server_id, server_name) VALUES (?, 'Provider vpn')", (logical_id,))
        binding = store.save_binding(connection, ref, "example", "123", logical_id, protocol, True)
        revision = binding["binding_revision"]
        identities = {
            member: provider_runtime_member_id(binding, member, protocol)
            for member in (previous, current, alternative)
        }
        # Real topology sync retires A when B replaces it; A's old measurement survives.
        for member, latency in ((previous, 12), (current, 91)):
            store.record_config(connection, ref, revision, {
                "server_id": member, "location_id": location, "protocol": protocol,
            })
            logical_topology.sync_logical_topology(connection, [{
                "server_id": logical_id,
                "raw": {"_fwrouter_topology": {
                    "kind": "logical_profile", "source_semantic": "provider_managed",
                    "endpoints": [{"identity": identities[member], "runtime": {"name": logical_id}}],
                }},
            }])
            store.record_applied(connection, ref, revision=revision, member_id=member, protocol=protocol)
            # Bind each simulated health sample to its own applied generation.
            [row] = logical_topology._provider_material_rows(connection, [logical_id])[logical_id]
            material = logical_topology._provider_material_digest(row)
            assert material
            connection.execute(
                "DELETE FROM provider_evidence WHERE source_ref=? AND evidence_kind=?",
                (ref, logical_topology._PROVIDER_APPLIED_MATERIAL),
            )
            connection.execute(
                """INSERT INTO provider_evidence
                   (source_ref, evidence_kind, scope_key, binding_revision, observed_at, safe_json, outcome)
                   VALUES (?, ?, 'current', ?, unixepoch(), ?, 'success')""",
                (ref, logical_topology._PROVIDER_APPLIED_MATERIAL, revision, json.dumps({"material": material})),
            )
            scope = logical_topology._provider_probe_scopes(connection, [logical_id])[logical_id]
            assert scope[1] and scope[1][0] == material
            evidence = logical_topology._private_probe_evidence({}, scope, material)
            connection.execute(
                """INSERT INTO logical_server_member_health
                   (logical_server_id, member_id, provider_role, status, latency_ms, checked_at, evidence_json)
                   VALUES (?, ?, ?, 'healthy', ?, CURRENT_TIMESTAMP, ?)""",
                (logical_id, identities[member], logical_topology.PROVIDER_ROLE_VPN_DATAPLANE, latency, json.dumps(evidence)),
            )
        runtime_name = connection.execute(
            "SELECT member_runtime_name FROM logical_server_members WHERE logical_server_id=? AND member_id=?",
            (logical_id, identities[current]),
        ).fetchone()[0]

    operations = SimpleNamespace(list_servers=lambda: [{"server_name": runtime_name}])
    monkeypatch.setattr(logical_topology, "_runtime_context", lambda: (
        {"adapter_id": "local"}, operations, {logical_topology.RUNTIME_CAPABILITY_LIST_SERVERS},
    ))
    client = TestClient(create_app(enable_startup_tasks=False))
    for window in ((alternative,), (previous, alternative)):
        with db_session() as connection:
            store.record_discovery(connection, ref, revision, location, protocol, [
                {"server_id": member, "available_slots": 1} for member in window
            ])
        before = database_table_snapshot()
        response = client.get(f"/api/v2/servers/{logical_id}/members")
        assert database_table_snapshot() == before
        assert response.status_code == 200 and response.json()["ok"] is True
        topology = response.json()["data"]["topology"]
        assert topology["runtime_observation_ok"] is True and topology["active_member_source"] == "runtime_inventory"
        assert topology["active_member_id"] == identities[current] and topology["effective_latency_ms"] == 91
        assert topology["health"] == {"status": "usable", "usable_members": 1, "total_members": 2}
        assert topology["breakdown"] == {"healthy": 1, "failed": 0, "stale": 0, "unknown": 1, "unsupported": 0}
        rows = topology["members"]
        assert len(rows) == len({row["member_id"] for row in rows}) == 3
        assert {row["provider_member_id"]: row["member_id"] for row in rows} == identities
        by_id = {row["provider_member_id"]: row for row in rows}
        for flag in ("is_effective_active", "is_provider_current", "is_provider_applied"):
            assert [member for member, row in by_id.items() if row[flag]] == [current]
        assert by_id[current]["status"] == "healthy" and by_id[current]["latency_ms"] == 91
        assert by_id[current]["provider_advertised"] is False
        assert by_id[previous]["provider_advertised"] is (previous in window)
        assert by_id[previous]["is_active"] is False
        assert by_id[alternative]["provider_advertised"] is True
        for member in (previous, alternative):
            assert by_id[member]["status"] == "unknown"
            assert by_id[member]["latency_ms"] is None and by_id[member]["checked_at"] is None
        assert any(row["member_id"] == identities[previous] and row["latency_ms"] == 12
                   for row in before["logical_server_member_health"])
