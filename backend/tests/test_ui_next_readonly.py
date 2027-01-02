from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from fwrouter_api.main import create_app
from fwrouter_api.routes import ui_next
from fwrouter_api.services.ui_state_inventory import InventorySnapshot


def _client() -> TestClient:
    return TestClient(create_app(enable_startup_tasks=False))


def test_secondary_entry_redirects_and_facade_is_get_only() -> None:
    client = _client()
    entry = client.get("/api/v2/ui-next/", follow_redirects=False)
    assert entry.status_code == 307
    assert entry.headers["location"] == "/ui-next/"

    assert client.post("/api/v2/ui-next/api/inventory").status_code == 405
    assert client.put("/api/v2/ui-next/api/inventory").status_code == 405
    assert client.delete("/api/v2/ui-next/api/inventory").status_code == 405
    assert client.get("/api/v2/ui-next/api/refresh").status_code == 404


def test_inventory_projects_only_safe_read_fields(monkeypatch) -> None:
    secret_id = "xray-client:opaque-subscription-token"
    monkeypatch.setattr(ui_next, "read_ui_settings_inventory_snapshot", lambda **_kwargs: InventorySnapshot([{
        "subject_id": secret_id,
        "display_name": "Router client",
        "inventory_role": "lan_client",
        "ip_address": "192.0.2.10",
        "is_active": True,
        "effective_mode": "vpn",
        "subscription_url": "/s/do-not-return-this-token",
        "client_uuid": "secret-client-uuid",
        "traffic_total_bytes": 999,
        "traffic_month_bytes": 100,
    }], complete=True))
    monkeypatch.setattr(ui_next, "fetch_modules", lambda: [])
    monkeypatch.setattr(ui_next, "list_external_connections", lambda: [])

    response = _client().get("/api/v2/ui-next/api/inventory")
    assert response.status_code == 200
    payload = response.json()["data"]
    assert payload["complete"] is True
    assert len(payload["items"]) == 1
    item = payload["items"][0]
    assert item["id"].startswith("client:")
    assert item["name"] == "Router client"
    assert item["address"] == "192.0.2.10"
    assert item["category"] == "lan"
    assert item["active"] is True
    assert item["editable"] is False
    assert item["egress"] == "VPN"
    assert "weeklyTraffic" not in item
    serialized = response.text
    assert secret_id not in serialized
    assert "do-not-return-this-token" not in serialized
    assert "secret-client-uuid" not in serialized
    assert "traffic_total_bytes" not in serialized


def test_client_details_use_the_same_opaque_inventory_identity(monkeypatch) -> None:
    raw_id = "subject-with-private-material"
    monkeypatch.setattr(ui_next, "read_ui_settings_inventory_snapshot", lambda **_kwargs: InventorySnapshot([{
        "subject_id": raw_id, "display_name": "Device", "inventory_role": "lan_client",
        "ip_address": "198.51.100.7", "is_active": True,
        "subscription_url": "/s/private-token", "client_uuid": "private-uuid",
    }], complete=True))
    monkeypatch.setattr(ui_next, "fetch_modules", lambda: [])
    monkeypatch.setattr(ui_next, "list_external_connections", lambda: [])
    opaque_id = ui_next._opaque_id("client", raw_id)

    response = _client().get(f"/api/v2/ui-next/api/client/{opaque_id}")
    assert response.status_code == 200
    assert response.json()["data"] == {
        "id": opaque_id, "name": "Device", "address": "198.51.100.7",
        "category": "lan", "active": True,
    }
    assert "private-token" not in response.text
    assert "private-uuid" not in response.text


def test_inventory_and_details_classify_vless_by_role_without_exposing_group_members(monkeypatch) -> None:
    rows = [
        {"subject_id": "single-example", "inventory_role": "vless_client", "display_name": "Desk tablet",
         "alias": "Desk tablet", "client_uuid": "fixture-uuid", "subscription_url": "/s/fixture-only"},
        {"subject_id": "unnamed-example", "inventory_role": "vless_client", "alias": None,
         "display_name": "fixturelocalpart", "email": "fixturelocalpart@example.test"},
        {"subject_id": "alias-example", "inventory_role": "vless_client", "alias": "alias-example"},
        {"subject_id": "xray-subscription:example", "inventory_role": "vless_client",
         "display_name": "Group Canary", "alias": "Group Canary", "is_aggregate": True,
         "aggregate_kind": "xray_subscription", "subject_ids": ["member-a", "member-b"],
         "subscription_client": {"display_name": "Group Canary", "token": "group-canary"}},
        {"subject_id": "network-example", "inventory_role": "external_network_source", "display_name": "VLESS"},
    ]
    monkeypatch.setattr(
        ui_next, "read_ui_settings_inventory_snapshot", lambda **_kwargs: InventorySnapshot(rows, complete=True),
    )
    monkeypatch.setattr(ui_next, "fetch_modules", lambda: [])
    monkeypatch.setattr(ui_next, "list_external_connections", lambda: [])
    client = _client()
    items = client.get("/api/v2/ui-next/api/inventory").json()["data"]["items"]
    assert len(items) == len(rows)
    assert len({item["id"] for item in items}) == len(rows)
    names = ("Desk tablet", "Unnamed device", "Unnamed device", "Unnamed device", "VLESS")
    categories = ("external", "external", "external", "external", "network")
    for row, item, name, category in zip(rows, items, names, categories, strict=True):
        opaque_id = ui_next._opaque_id("client", row["subject_id"])
        expected = {"id": opaque_id, "name": name, "category": category}
        assert item == {**expected, "editable": False}
        assert client.get(f"/api/v2/ui-next/api/client/{opaque_id}").json()["data"] == expected
        assert client.get(f"/api/v2/ui-next/api/client/{row['subject_id']}").status_code == 404


def test_inventory_does_not_infer_completeness_from_projected_count(monkeypatch) -> None:
    def snapshot(**scope):
        assert scope == {
            "role": "all", "limit": 1000, "include_inactive": True, "live_observations": False,
            "include_traffic": False,
        }
        return InventorySnapshot([{"subject_id": "one-client", "inventory_role": "lan_client"}], complete=False)

    monkeypatch.setattr(ui_next, "read_ui_settings_inventory_snapshot", snapshot)
    monkeypatch.setattr(ui_next, "fetch_modules", lambda: [])
    monkeypatch.setattr(ui_next, "list_external_connections", lambda: [])
    response = _client().get("/api/v2/ui-next/api/inventory")
    assert response.status_code == 200
    assert len(response.json()["data"]["items"]) == 1
    assert response.json()["data"]["complete"] is False


def test_server_inventory_uses_stored_data_and_never_claims_unknown_runtime(monkeypatch, tmp_path) -> None:
    from fwrouter_api.db import connection as database
    from fwrouter_api.services import server_inventory

    raw_server_id = "provider-server-internal-id"
    monkeypatch.setattr(database, "get_db_path", lambda: tmp_path / "inventory.sqlite3")
    database.initialize_database()
    monkeypatch.setattr(server_inventory, "get_logical_topologies", lambda _ids: {})
    monkeypatch.setattr(server_inventory, "get_logical_topology", lambda _id: None)

    decoded_ids = []
    original_decoder = server_inventory._row_to_server

    def decode_page_row(row, **kwargs):
        decoded_ids.append(row["server_id"])
        return original_decoder(row, **kwargs)

    monkeypatch.setattr(server_inventory, "_row_to_server", decode_page_row)
    monkeypatch.setattr(ui_next, "get_routing_global_state", lambda **_kwargs: {
        "desired_mode": "direct", "server_mode": "fixed", "desired_fixed_server_id": raw_server_id,
        "selective_default": "direct",
    })
    monkeypatch.setattr("fwrouter_api.services.vpn_auto_exclusive.get_vpn_auto_exclusive_source_ref", lambda: None)
    monkeypatch.setattr(ui_next, "peek_live_probe_cache_with_expiry", lambda _key: None)
    monkeypatch.setattr(ui_next, "peek_readonly_mihomo_observation", lambda _adapter: (_ for _ in ()).throw(
        AssertionError("DIRECT must not read VPN health")))

    client = _client()

    def read_inventory():
        response = client.get("/api/v2/ui-next/api/servers")
        assert response.status_code == 200
        assert raw_server_id not in response.text
        return response.json()["data"]

    empty = read_inventory()
    assert empty["items"] == []
    assert empty.get("complete", True) is True

    insert = "INSERT INTO servers (server_id, server_name, inventory_state) VALUES (?, ?, 'active')"
    with database.db_session() as connection:
        connection.execute(insert, (raw_server_id, "0000 Example VPN"))
        connection.executemany(insert, [(f"server-{index}", f"{index:04d}") for index in range(1, 1000)])

    data = read_inventory()
    assert len(data["items"]) == 1000
    assert data.get("complete", True) is True
    assert data["items"][0]["id"] == ui_next._opaque_id("server", raw_server_id)
    assert data["items"][0]["check"]["state"] == "unknown"
    assert data["activeServerId"] is None
    assert data["selection"]["mode"] == "manual"
    assert data["selection"]["targetServerId"] == ui_next._opaque_id("server", raw_server_id)
    assert "vpnState" not in data["routing"]

    decoded_ids.clear()
    with database.db_session() as connection:
        connection.execute(insert, ("extra-id", "z last"))
    overflow = read_inventory()
    assert overflow["complete"] is False
    assert len(overflow["items"]) == 1000
    assert len(decoded_ids) == 1000
    assert "extra-id" not in decoded_ids

    with database.db_session() as connection:
        connection.execute("DELETE FROM servers WHERE server_id = ?", ("extra-id",))
        connection.execute("UPDATE servers SET server_id = '' WHERE server_id = ?", ("server-1",))
    masked = read_inventory()
    assert masked["complete"] is False
    assert len(masked["items"]) == 999


def test_modules_and_subscriptions_drop_urls_secrets_and_actions(monkeypatch) -> None:
    monkeypatch.setattr(ui_next, "fetch_modules", lambda: [{
        "module_name": "vpn", "desired_state": "enabled", "runtime_state": "running",
        "apply_state": "clean", "installed": True,
    }, {
        "module_name": "client", "desired_state": "enabled", "runtime_state": "failed",
        "apply_state": "applying", "installed": True,
    }])
    monkeypatch.setattr(ui_next, "list_external_connections", lambda: [{
        "connection_id": "provider-one", "connection_type": "external_vpn_module",
        "label": "Provider", "enabled": True,
        "config": {"password": "not-returned", "endpoint": "https://user:pass@example.test/key"},
    }])
    monkeypatch.setattr(ui_next, "get_subscription_state", lambda: {
        "metadata": {"subscriptions": {"items": [{"url": "https://example.test/private-token", "name": "Source"}]}},
        "vpn_auto_exclusive": {"source_ref": None},
    })
    monkeypatch.setattr(ui_next, "_subscription_sources", lambda metadata: metadata["subscriptions"]["items"])
    monkeypatch.setattr(ui_next, "_source_id", lambda _url: "src:" + "a" * 64)
    monkeypatch.setattr(ui_next, "_source_server_count", lambda _source: 3)

    client = _client()
    modules = client.get("/api/v2/ui-next/api/modules")
    subscriptions = client.get("/api/v2/ui-next/api/subscriptions")
    assert modules.status_code == subscriptions.status_code == 200
    assert modules.json()["data"]["items"][0]["status"] == "active"
    failed, external = modules.json()["data"]["items"][1:]
    assert failed["status"] == "unavailable" and failed["configState"] == "applying"
    assert external["connected"] is None and external["actions"] == {}
    assert subscriptions.json()["data"]["sources"][0]["serverCount"] == 3
    assert "url" not in subscriptions.json()["data"]["sources"][0]
    for body in (modules.text, subscriptions.text):
        assert "not-returned" not in body
        assert "private-token" not in body
        assert "user:pass" not in body


def test_modules_expose_only_known_lifecycle_declarations(monkeypatch) -> None:
    module = {"desired_state": "enabled", "runtime_state": "running", "apply_state": "clean"}
    monkeypatch.setattr(ui_next, "fetch_modules", lambda: [
        {**module, "module_name": mode, "lifecycle_mode": mode}
        for mode in ("managed", "external", "none")
    ] + [
        {**module, "module_name": "legacy"},
        {**module, "module_name": "invalid", "lifecycle_mode": "fixture-private-mode"},
        {**module, "module_name": "wrong-case", "lifecycle_mode": "MANAGED"},
        {**module, "module_name": "wrong-type", "lifecycle_mode": ["managed"]},
    ])
    monkeypatch.setattr(ui_next, "list_external_connections", lambda: [{
        "connection_id": "registered", "connection_type": "external_vpn_module",
        "label": "Registered", "enabled": False, "lifecycle_mode": "external",
    }])

    response = _client().get("/api/v2/ui-next/api/modules")
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["types"] == [] and data["complete"] is True
    items = {item["id"]: item for item in data["items"]}
    for mode in ("managed", "external", "none"):
        assert items[f"module:{mode}"]["lifecycleMode"] == mode
    for mode in ("legacy", "invalid", "wrong-case", "wrong-type"):
        assert "lifecycleMode" not in items[f"module:{mode}"]
    for item in (row for key, row in items.items() if key.startswith("module:")):
        assert item["status"] == "active"
        assert item["enabled"] is True and item["connected"] is True
        assert item["actions"] == {} and item["configState"] == "clean"
    connection = ui_next._opaque_id("connection", "registered")
    assert items[connection] == {
        "id": connection, "typeId": "external_vpn_module", "typeName": "external_vpn_module",
        "name": "Registered", "status": "disabled", "enabled": False, "connected": None,
        "configState": "saved", "configuredSecrets": [], "actions": {},
    }
    assert "fixture-private-mode" not in response.text


def test_failed_read_is_sanitized_and_readonly_database_guard_is_kept(monkeypatch) -> None:
    from fwrouter_api.db.connection import db_session

    def attempted_write() -> dict[str, object]:
        with db_session() as connection:
            connection.execute("UPDATE modules SET desired_state='disabled'")
        return {"unexpected": True}

    # The public allowlist reader is patched only to demonstrate that the
    # route's SQLite read-only context blocks accidental writes even when a
    # nested service regresses.
    monkeypatch.setitem(ui_next.ui_next_read_resource.__globals__, "_inventory_payload", attempted_write)
    response = _client().get("/api/v2/ui-next/api/inventory")
    assert response.status_code == 503
    assert response.json()["detail"] == "Read-only data is temporarily unavailable"
    assert "UPDATE" not in response.text


def _managed_health_modules(monkeypatch):
    from fwrouter_api.services import external_connections_registry, runtime_adapters

    modules = {name: {"lifecycle_mode": "managed", "desired_state": "enabled", "runtime_state": "running"}
               for name in ("vpn", "xray")}
    monkeypatch.setattr(runtime_adapters, "_module_state", modules.get)
    connections, cached = [], {}
    monkeypatch.setattr(external_connections_registry, "list_external_connections", lambda *, enabled_only: connections)
    monkeypatch.setattr(runtime_adapters, "peek_live_probe_cache", cached.get)
    return modules, connections, cached


def _health_clock(monkeypatch):
    from datetime import UTC, datetime, timedelta
    from fwrouter_api.services import live_probe_cache

    elapsed = [0.0]

    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return datetime(2026, 1, 1, tzinfo=UTC) + timedelta(seconds=elapsed[0])

    monkeypatch.setattr(ui_next, "datetime", Clock)
    monkeypatch.setattr(live_probe_cache, "datetime", Clock)
    monkeypatch.setattr(ui_next, "monotonic", lambda: elapsed[0])
    monkeypatch.setattr(live_probe_cache, "monotonic", ui_next.monotonic)
    return elapsed


def test_health_consumes_only_completed_cache_without_starting_probes(monkeypatch, request) -> None:
    from fwrouter_api.adapters import mihomo, xray

    def forbidden(*_args, **_kwargs):
        raise AssertionError("Secondary UI must not initiate runtime probes")

    _managed_health_modules(monkeypatch)
    monkeypatch.setattr(mihomo.DEFAULT_MIHOMO_ADAPTER, "health", forbidden)
    monkeypatch.setattr(xray.DEFAULT_XRAY_ADAPTER, "health", forbidden)
    monkeypatch.setattr(ui_next, "get_cached_schema_state", lambda: {})
    monkeypatch.setattr(ui_next, "summarize_schema_state", lambda _state: {"ok": True})
    from fwrouter_api.services import live_probe_cache

    elapsed = _health_clock(monkeypatch)
    live_probe_cache.clear_live_probe_cache()
    request.addfinalizer(live_probe_cache.clear_live_probe_cache)
    response = _client().get("/api/v2/ui-next/api/health")
    assert response.status_code == 200
    components = response.json()["data"]["components"]
    assert components["database"]["state"] == "ok"
    assert all(value["state"] == "unknown" for key, value in components.items() if key != "database")
    assert all("checkedAt" not in value for value in components.values())

    key = "state_snapshot.xray_health"
    value = {"runtime_state": "running", "checked_at": "2026-01-01T00:00:00Z"}
    elapsed[0] = 0.5
    live_probe_cache.get_live_probe_cache(key, ttl_seconds=2, loader=lambda: value)
    client = _client()

    def read_clients():
        components = client.get("/api/v2/ui-next/api/health").json()["data"]["components"]
        assert components["vpn"]["state"] == "unknown"
        return components["clients"]

    for offset in (0.5, 1.5):
        elapsed[0] = offset
        assert read_clients() == {
            "state": "ok", "checkedAt": value["checked_at"], "freshUntil": "2026-01-01T00:00:02Z",
            "summary": "Xray runtime", "issues": [],
        }
    unknown = {"state": "unknown", "summary": "Xray runtime", "issues": []}
    elapsed[0] = 2.0
    assert live_probe_cache.peek_live_probe_cache(key) is value
    assert read_clients() == unknown

    value = {**value, "checked_at": "2026-01-01T00:00:02Z"}
    live_probe_cache.get_live_probe_cache(key, ttl_seconds=1, loader=lambda: value, force_refresh=True)
    assert read_clients()["freshUntil"] == "2026-01-01T00:00:03Z"
    elapsed[0] = 3.0
    assert read_clients() == unknown
    monkeypatch.setattr(ui_next, "peek_live_probe_cache_with_expiry", lambda _key: (value, 3.0))
    assert read_clients() == unknown  # Expired during the applicability guard.
    for invalid in (
        {"checked_at": "2026-02-30T00:00:03Z"}, {"checked_at": "2026-01-01T00:00:04Z"},
        {"checked_at": "2026-01-01T00:00:03"}, {"runtime_state": "not_configured"},
        {"runtime_state": "failed", "error_code": "RUNTIME_HEALTH_PROBE_FAILED"},
    ):
        monkeypatch.setattr(ui_next, "peek_live_probe_cache_with_expiry", lambda _key: ({**value, **invalid}, 4.0))
        assert read_clients() == unknown


@pytest.mark.parametrize("active_server_id", ["example", None])
def test_secondary_ui_does_not_attribute_default_health_to_a_possible_replacement(
    monkeypatch, active_server_id: str | None,
) -> None:
    from dataclasses import replace
    from fwrouter_api.services import runtime_adapters as adapters

    modules, connections, cached = _managed_health_modules(monkeypatch)
    monkeypatch.setattr(ui_next, "get_cached_schema_state", lambda: {})
    monkeypatch.setattr(ui_next, "summarize_schema_state", lambda _state: {"ok": True})
    _health_clock(monkeypatch)
    monkeypatch.setattr(ui_next, "peek_live_probe_cache_with_expiry", lambda _key: ({
        "runtime_state": "running", "checked_at": "2026-01-01T00:00:00Z"}, 2.0))
    monkeypatch.setattr(ui_next, "peek_readonly_mihomo_observation", lambda _adapter: (
        ui_next.MihomoHealth(ui_next.MihomoRuntimeState.RUNNING, active_server_id=active_server_id),
        2.0, ui_next.datetime.now(ui_next.UTC),
    ))
    monkeypatch.setattr(ui_next, "list_servers", lambda **_kwargs: [{"server_id": "example"}])
    monkeypatch.setattr(ui_next, "get_routing_global_state", lambda **_kwargs: {"desired_mode": "vpn"})
    monkeypatch.setattr("fwrouter_api.services.vpn_auto_exclusive.get_vpn_auto_exclusive_source_ref", lambda: None)
    client = _client()

    def assert_unknown():
        components = client.get("/api/v2/ui-next/api/health").json()["data"]["components"]
        for key in ("vpn", "clients"):
            assert components[key]["state"] == "unknown"
            assert "checkedAt" not in components[key] and "freshUntil" not in components[key]
        servers = client.get("/api/v2/ui-next/api/servers").json()["data"]
        assert servers["activeServerId"] is None
        assert "vpnState" not in servers["routing"]

    # An unassigned connection cannot claim either runtime.
    connections.append({"connection_type": "external_vpn_module", "replacement_target": ""})
    health = client.get("/api/v2/ui-next/api/health").json()["data"]["components"]
    assert health["vpn"]["state"] == "ok" and health["clients"]["state"] == "ok"
    connections[0]["replacement_target"] = "mihomo"
    health = client.get("/api/v2/ui-next/api/health").json()["data"]["components"]
    assert health["vpn"]["state"] == "unknown" and health["clients"]["state"] == "ok"
    connections.append({"connection_type": "external_vpn_module", "replacement_target": "xray"})
    assert_unknown()
    connections.clear()
    cached["external_vpn.active_module.mihomo"] = {"connection_id": "old-vpn"}
    cached["runtime_adapters.external_explicit_client_runtime"] = {"connection_id": "old-clients"}
    assert_unknown()
    cached.clear()
    modules["vpn"]["desired_state"] = "disabled"
    modules["xray"]["runtime_state"] = "stopped"
    assert_unknown()
    modules["vpn"]["desired_state"] = "enabled"
    modules["xray"]["runtime_state"] = "running"

    def forbidden(*_args):
        raise AssertionError("Secondary UI must not resolve or probe custom registrations")

    registrations = adapters.registered_runtime_adapters()
    monkeypatch.setattr(adapters, "_RUNTIME_ADAPTER_REGISTRY", list(registrations))
    for item in registrations:
        if item.adapter_id in {"mihomo", "xray"}:
            adapters.register_runtime_adapter(replace(
                item, adapter_id="custom" if item.adapter_id == "mihomo" else "xray",
                priority=200, resolver=forbidden, operations_factory=forbidden,
            ))
    assert_unknown()


def test_cached_mihomo_health_uses_canonical_readonly_cache_and_expires(monkeypatch, request) -> None:
    from fwrouter_api.adapters.mihomo import MihomoHealth, MihomoRuntimeState
    from fwrouter_api.services import live_probe_cache

    _managed_health_modules(monkeypatch)
    adapter = ui_next.DEFAULT_MIHOMO_ADAPTER
    raw_server_id = "cached-server-id"
    now = _health_clock(monkeypatch)
    live_probe_cache.clear_live_probe_cache()
    request.addfinalizer(live_probe_cache.clear_live_probe_cache)

    def probe():
        now[0] = 0.5
        return MihomoHealth(
            runtime_state=MihomoRuntimeState.RUNNING,
            active_server_id=raw_server_id,
            message="must not be projected",
            details={"secret": "must not be projected"},
        )

    monkeypatch.setattr(adapter, "health", probe)
    cached = live_probe_cache.get_readonly_mihomo_health(adapter)
    monkeypatch.setattr(adapter, "health", lambda: (_ for _ in ()).throw(
        AssertionError("secondary UI must not initiate Mihomo health probes")
    ))
    assert live_probe_cache.peek_readonly_mihomo_health(adapter) is cached

    monkeypatch.setattr(ui_next, "list_servers", lambda **_kwargs: [{
        "server_id": raw_server_id,
        "server_name": "Example VPN",
        "inventory_state": "active",
        "selectable": True,
        "auto_eligible": True,
        "preferences": {},
        "ping": {"background": {"status": "unknown"}},
    }])
    monkeypatch.setattr(ui_next, "get_routing_global_state", lambda **_kwargs: {
        "desired_mode": "vpn", "server_mode": "auto", "active_auto_server_id": raw_server_id,
    })
    monkeypatch.setattr(
        "fwrouter_api.services.vpn_auto_exclusive.get_vpn_auto_exclusive_source_ref",
        lambda: None,
    )
    monkeypatch.setattr(ui_next, "get_cached_schema_state", lambda: {})
    monkeypatch.setattr(ui_next, "summarize_schema_state", lambda _state: {"ok": True})

    server_data = _client().get("/api/v2/ui-next/api/servers").json()["data"]
    assert server_data["activeServerId"] == ui_next._opaque_id("server", raw_server_id)
    assert server_data["routing"]["vpnState"] == "up"
    with monkeypatch.context() as patch:
        patch.setattr(ui_next, "list_servers", lambda **_kwargs: [])
        unmatched = _client().get("/api/v2/ui-next/api/servers").json()["data"]
        assert unmatched["activeServerId"] is None and unmatched["routing"]["vpnState"] == "up"
    health_data = _client().get("/api/v2/ui-next/api/health").json()["data"]["components"]
    assert health_data["vpn"] == {
        "state": "ok", "summary": "Mihomo runtime", "issues": [],
        "checkedAt": "2026-01-01T00:00:00.500000Z", "freshUntil": "2026-01-01T00:00:02.500000Z",
    }
    assert "must not be projected" not in str(health_data)
    assert "secret" not in str(health_data)

    client = _client()

    def read_mihomo():
        return client.get("/api/v2/ui-next/api/health").json()["data"]["components"]["vpn"]

    def assert_unconfirmed_server():
        data = client.get("/api/v2/ui-next/api/servers").json()["data"]
        assert data["activeServerId"] is None
        assert "vpnState" not in data["routing"]
        assert data["selection"]["targetServerId"] == server_data["activeServerId"]

    now[0] = 2.0
    assert live_probe_cache.get_readonly_mihomo_health(adapter) is cached
    assert read_mihomo() == health_data["vpn"]
    # A hit at peek time can expire while the adapter selection is checked.
    applicable = ui_next.default_health_cache_applicable
    reads = []

    def peek(selected):
        entry = live_probe_cache.peek_readonly_mihomo_observation(selected)
        reads.append(entry)
        return entry

    def expire_during_guard(role):
        assert role == ui_next.RUNTIME_ROLE_VPN_DATAPLANE and applicable(role)
        now[0] = 2.5
        return True

    with monkeypatch.context() as patch:
        patch.setattr(ui_next, "peek_readonly_mihomo_observation", peek)
        patch.setattr(ui_next, "default_health_cache_applicable", expire_during_guard)
        assert_unconfirmed_server()
    assert len(reads) == 1 and reads[0][0] is cached and now[0] == 2.5
    assert live_probe_cache.peek_readonly_mihomo_health(adapter) is None
    unknown = {"state": "unknown", "summary": "Mihomo runtime", "issues": []}
    assert read_mihomo() == unknown
    assert_unconfirmed_server()

    # A direct reader hitting an existing custom load cannot give it a new timestamp.
    live_probe_cache.get_readonly_mihomo_health(adapter, loader=lambda: cached)
    assert_unconfirmed_server()
    assert live_probe_cache.get_readonly_mihomo_health(adapter) is cached
    assert read_mihomo() == unknown
    assert_unconfirmed_server()

    for state, details in (
        (MihomoRuntimeState.RUNNING, {"error": "probe failed"}),
        (MihomoRuntimeState.DEGRADED, {"error": "probe failed"}),
        (MihomoRuntimeState.FAILED, {"error_code": "MIHOMO_HEALTH_PROBE_FAILED"}),
    ):
        live_probe_cache.clear_live_probe_cache()
        with monkeypatch.context() as patch:
            patch.setattr(adapter, "health", lambda: MihomoHealth(state, active_server_id=raw_server_id, details=details))
            live_probe_cache.get_readonly_mihomo_health(adapter)
        assert read_mihomo() == unknown
        assert_unconfirmed_server()
    live_probe_cache.clear_live_probe_cache()
    with monkeypatch.context() as patch:
        patch.setattr(adapter, "health", lambda: MihomoHealth(MihomoRuntimeState.DEGRADED, active_server_id=raw_server_id))
        live_probe_cache.get_readonly_mihomo_health(adapter)
    assert read_mihomo()["state"] == "degraded"
    assert_unconfirmed_server()
    live_probe_cache.clear_live_probe_cache()


def test_monthly_projection_uses_one_snapshot_and_only_safe_subject_names(monkeypatch) -> None:
    from contextlib import contextmanager
    from fwrouter_api.db.connection import db_session

    with db_session() as connection:
        connection.execute("""
            INSERT INTO subjects (subject_id, subject_type, subject_role, implementation_kind,
                                  stable_key, desired_mode, display_name, alias)
            VALUES ('one', 'explicit_external_client', 'vless_client', 'xray', 'one', 'enabled', 'Profile Canary', NULL),
                   ('two', 'explicit_external_client', 'unknown', 'explicit_external_client', 'two', 'enabled', 'Label Canary', NULL),
                   ('three', 'lan', 'lan_client', 'lan', 'three', 'global', 'Tablet', NULL),
                   ('four', 'lan', 'lan_client', 'lan', 'four', 'global', 'four', NULL),
                   ('five', 'explicit_external_client', 'vless_client', 'xray', 'five', 'enabled', 'Ignored', 'Laptop')
        """)
    ids = ("one", "two", "three", "four", "five", "unmatched")
    rows = [{"subject_id": key, "period_month": "2026-02", "subjectName": "Untrusted"} for key in ids]
    rows[0].update(direct_rx_bytes=0, vpn_tx_bytes=None, updated_at="2026-02-30T12:00:00Z")
    rows[1]["updated_at"] = "2026-02-10 12:00:00"
    rows[2]["updated_at"] = "fixture-only"
    changed = False

    @contextmanager
    def snapshot():
        yield {
            "rows": rows, "complete": False, "source": "custom_metrics", "period_timezone": "UTC",
            "sampled_at": "2026-02-12T12:00:00+00:00", "coverage_started_at": "2026-02-01T00:00:00+00:00",
            "epoch_key": "owner:epoch-canary", "freshness": "stale", "snapshot_id": "internal-only",
        }
        if changed:
            raise ValueError("fixture owner changed")

    monkeypatch.setattr(ui_next, "readonly_monthly_snapshot", snapshot)
    client = _client()
    path = "/api/v2/ui-next/api/traffic-monthly"
    expected = [{"subject_id": ui_next._opaque_id("client", key), "period_month": "2026-02"} for key in ids]
    expected[0].update(direct_rx_bytes=0, vpn_tx_bytes=None, updated_at=None)
    expected[1]["updated_at"] = "2026-02-10 12:00:00"
    expected[2].update(subjectName="Tablet", updated_at=None)
    expected[4]["subjectName"] = "Laptop"
    assert client.get(path).json()["data"] == {
        "items": expected, "complete": False, "aggregation": "subject-calendar-month",
        "source": "custom_metrics", "periodTimezone": "UTC", "freshness": "stale",
        "sampledAt": "2026-02-12T12:00:00+00:00", "coverageStartedAt": "2026-02-01T00:00:00+00:00",
        "accountingEpoch": ui_next._opaque_id("epoch", "owner:epoch-canary"),
        "retentionMonths": None, "lastCollectedAt": None, "signalAuthority": None,
    }
    changed = True
    response = client.get(path)
    assert response.status_code == 503
    assert response.json() == {"detail": "Read-only data is temporarily unavailable"}


@pytest.mark.parametrize(
    ("state", "effective_rows", "routing_default", "expected", "routing_reads"),
    [
        (None, (), None, "unknown", 0),
        (("pending", "direct", False), (("effective", "active", "direct"),), None, "unknown", 0),
        (("failed", "direct", False), (), None, "unknown", 0),
        (("success", "vpn", True), (), None, "unknown", 0),
        (("success", "direct", True), (("effective", "inactive", "direct"),), None, "unknown", 0),
        (("success", "direct", True), (("effective", "active", "vpn"),), None, "unknown", 0),
        (("success", "direct", True), (("imported", "active", "direct"),), None, "unknown", 0),
        (("success", "direct", True), (("copy", "active", "direct"), ("effective", "active", "direct")),
         None, "unknown", 0),
        (("success", "direct", True), (("effective", "active", "direct"),), "vpn", "unknown", 1),
        (("success", "direct", True), (("effective", "active", "direct"),), None, "saved", 1),
        (("success", "vpn", True), (("effective", "success", "vpn"),), "vpn", "saved", 1),
        (("failed", "direct", True), (("effective", "active", "direct"),), "direct", "saved", 1),
        (("pending", "vpn", True), (("effective", "active", "vpn"),), "vpn", "saved", 1),
        (("running", "direct", True), (("effective", "active", "direct"),), "direct", "saved", 1),
    ],
)
def test_rules_default_requires_consistent_saved_evidence(
    monkeypatch, state, effective_rows, routing_default, expected, routing_reads,
) -> None:
    import json

    from _test_support import database_table_snapshot
    from fwrouter_api.db.connection import db_session

    client = _client()
    status, decision, prior_success = state or ("not_configured", "direct", False)
    with db_session() as connection:
        if state:
            connection.execute(
                "INSERT INTO rules_state (id, status, selective_default, last_success_at) VALUES (1, ?, ?, ?)",
                (status, decision, "2024-01-01T00:00:00Z" if prior_success else None),
            )
        for row_id, row_status, value in effective_rows:
            connection.execute(
                "INSERT INTO rules_metadata (ruleset_id, ruleset_type, status, last_job_id, metadata_json) "
                "VALUES (?, 'effective', ?, ?, ?)",
                (row_id, row_status, "later-job" if status == "failed" else None,
                 json.dumps({"selective_default": value})),
            )
        if routing_default:
            connection.execute(
                "INSERT INTO routing_global_state (id, selective_default) VALUES (1, ?)",
                (routing_default,),
            )

    reads = []
    read_global = ui_next.get_routing_global_state

    def track_read(*, expire_ttl):
        reads.append(expire_ttl)
        return read_global(expire_ttl=expire_ttl)

    monkeypatch.setattr(ui_next, "get_routing_global_state", track_read)
    before = database_table_snapshot()
    response = client.get("/api/v2/ui-next/api/rules")
    assert response.status_code == 200
    assert database_table_snapshot() == before
    assert reads == [False] * routing_reads
    data = response.json()["data"]
    assert data["groups"]["default"] == {
        "source": "Routing default", "count": None, "decision": decision.upper(),
        "configuration": expected, "runtime": "unknown",
    }
    assert data["refilter"] == {"configuration": "unknown", "runtime": "unknown"}




@pytest.mark.parametrize(("patch", "expected"), [
    ({}, "reconciled"), ({"reconcile_complete": False}, "saved"),
    ({"stage": "version_noop", "changed": False}, "unchanged"),
    ({"job_id": "different"}, None), ({"__truncated__": True}, None), ({"changed": None}, None),
])
def test_rules_history_is_bound_to_full_update_without_exposing_job(patch, expected) -> None:
    import json

    from _test_support import database_table_snapshot
    from fwrouter_api.db.connection import db_session

    client = _client()
    result = {"job_id": "private-job", "job_status": "success", "status": "success",
              "stage": "commit", "changed": True, "reconcile_complete": True, **patch}
    with db_session() as connection:
        connection.execute(
            "INSERT INTO jobs (job_id, job_type, status, lock_key, finished_at, result_json) "
            "VALUES ('private-job', 'rules_full_update', 'success', 'apply+rules', CURRENT_TIMESTAMP, ?)",
            (json.dumps(result),),
        )
        connection.execute("INSERT INTO rules_state (id, last_update_job_id) VALUES (1, 'private-job')")
    before = database_table_snapshot()
    response = client.get("/api/v2/ui-next/api/rules")
    assert database_table_snapshot() == before and "private-job" not in response.text
    data = response.json()["data"]["refilter"]
    assert data.get("lastUpdate") == expected
    assert data["runtime"] == "unknown" and data["configuration"] == "unknown"


def test_audit_window_is_independent_bounded_and_projected() -> None:
    import json
    from fwrouter_api.services.events import EVENT_SCHEMA_VERSION

    def details(category, **fields):
        return json.dumps({"schema_version": EVENT_SCHEMA_VERSION, "event_category": category,
                           "event_code": f"fixture.{category}", **fields})

    from _test_support import database_table_snapshot
    from fwrouter_api.db.connection import db_session

    client = _client()
    audit_id = "fixture-audit-original-id"
    audit_time = "2024-01-01 10:00:00"
    private_fixture = "fixture-private-audit-value"
    with db_session() as connection:
        connection.executemany(
            "INSERT INTO operational_logs (event_id, event_type, message, details_json, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            [
                (audit_id, private_fixture, private_fixture,
                 details("audit", actor=private_fixture, action=private_fixture, result=private_fixture), audit_time),
                *((f"fixture-routine-{i}", "routine", "Routine", details("operational"),
                   "2024-01-02 10:00:00") for i in range(101)),
                *((f"fixture-earlier-audit-{i}", "audit", "Audit", details("audit"),
                   "2024-01-01 09:00:00") for i in range(100)),
            ],
        )
    before = database_table_snapshot()
    path = "/api/v2/ui-next/api/events"
    general = client.get(path)
    audit = client.get(path, params={"window": "audit"})
    assert general.status_code == audit.status_code == 200
    audit_row = {
        "id": ui_next._opaque_id("event", audit_id),
        "time": audit_time,
        "category": "audit",
        "level": "info",
        "message": "Event",
    }
    general_data = general.json()["data"]
    assert set(general_data) == {"items", "complete"}
    assert general_data["complete"] is True
    assert len(general_data["items"]) == 100
    assert all(row["id"] != audit_row["id"] for row in general_data["items"])
    scoped_data = audit.json()["data"]
    assert set(scoped_data) == {"items", "complete", "window"}
    assert scoped_data["window"] == "audit"
    assert scoped_data["complete"] is True
    assert len({row["id"] for row in scoped_data["items"]}) == len(scoped_data["items"]) == 100
    assert audit_row in scoped_data["items"]
    assert all(row["category"] == "audit" and row.keys() == audit_row.keys() for row in scoped_data["items"])
    assert audit_id not in audit.text and private_fixture not in audit.text
    for query in ("?window=", "?window=operational", "?window=audit&window=audit", "?window=audit&limit=1"):
        assert client.get(path + query).status_code == 422
    assert database_table_snapshot() == before


def test_facade_reads_initialized_fixture_without_starting_runtime_checks(monkeypatch) -> None:
    from fwrouter_api.adapters import mihomo, xray
    from fwrouter_api.services import ui_state_inventory

    def forbidden(*_args, **_kwargs):
        raise AssertionError("Read-only UI must not start probes or fetch unused inventory traffic")

    monkeypatch.setattr(mihomo.DEFAULT_MIHOMO_ADAPTER, "health", forbidden)
    monkeypatch.setattr(xray.DEFAULT_XRAY_ADAPTER, "health", forbidden)
    monkeypatch.setattr(ui_state_inventory, "_traffic_maps", forbidden)
    monkeypatch.setattr(ui_state_inventory, "_populate_traffic", forbidden)
    client = _client()
    for resource in ("servers", "inventory", "subscriptions", "modules", "events", "health", "rules", "traffic-monthly"):
        response = client.get(f"/api/v2/ui-next/api/{resource}")
        assert response.status_code == 200, (resource, response.text)
        assert response.json()["ok"] is True


def test_measured_period_uses_only_bound_subject_and_verified_coverage(monkeypatch):
    import json
    from fwrouter_api.services import traffic

    owner = {"connection_id": "meter", "runtime_type": "fw_metrics",
             "collector_config": {"url": "http://127.0.0.1:9393"}}
    monkeypatch.setattr(traffic, "get_external_traffic_accounting_owner", lambda: owner)
    monkeypatch.setattr(ui_next, "read_ui_settings_inventory_snapshot", lambda **kw: InventorySnapshot(
        [{"subject_id": "private-client", "is_active": True}], complete=True))
    monkeypatch.setattr(ui_next, "fetch_modules", lambda: [])
    monkeypatch.setattr(ui_next, "list_external_connections", lambda: [])
    bounds = {"startAt": "2026-01-01T00:00:00+00:00", "endAt": "2026-01-01T00:01:00+00:00"}
    totals = {"rxBytes": 21, "txBytes": 0, "coveredSeconds": 45}
    payload = {"schema_version": 1, "source": "fw_metrics", "status": "ok",
               "scope": "client", "clientId": "private-client", "complete": False, "empty": False,
               "period": {**bounds, "stepSeconds": 3600}, "totals": totals, "buckets": [{**bounds, **totals}]}
    calls = []

    def read(url, *, limit, timeout):
        calls.append(url)
        assert limit == 65536 and timeout == 5
        return json.dumps(payload).encode()

    monkeypatch.setattr(traffic, "read_metrics_response", read)
    client = _client()
    root = "/api/v2/ui-next/api/traffic/period"
    opaque = ui_next._opaque_id("client", "private-client")
    query = "?start=1767225600&end=1767225660"
    url = root + query + "&subject_id=" + opaque
    assert client.get(root + "?weeks=13").status_code == 422
    assert client.get(root + query + "&weeks=1").status_code == 422
    assert client.get(root + query + "&subject_id=private-client").status_code == 404
    assert client.get(url, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert not calls
    response = client.get(url)
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    assert response.json()["data"]["clientId"] == opaque and "private-client" not in response.text
    assert calls == ["http://127.0.0.1:9393/api/v1/traffic/period" + query + "&subject_id=private-client"]
    for field, value in (("clientId", "another-client"), ("complete", True), ("extra", "private"),
                         ("totals", dict(totals, rxBytes=42)), ("buckets", [])):
        with monkeypatch.context() as context:
            context.setitem(payload, field, value)
            assert client.get(url).status_code == 503
    payload.update(scope="wan", clientId=None)
    assert client.get("/api/v2/traffic/period" + query).json()["data"]["totals"] == totals
    owners = iter([owner, None])
    monkeypatch.setattr(traffic, "get_external_traffic_accounting_owner", lambda: next(owners))
    assert client.get(root + query).status_code == 503
