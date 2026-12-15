from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from fwrouter_api.main import create_app
from fwrouter_api.routes import ui_next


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
    monkeypatch.setattr(ui_next, "list_ui_settings_inventory", lambda **_kwargs: [{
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
    }])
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
    monkeypatch.setattr(ui_next, "list_ui_settings_inventory", lambda **_kwargs: [{
        "subject_id": raw_id, "display_name": "Device", "inventory_role": "lan_client",
        "ip_address": "198.51.100.7", "is_active": True,
        "subscription_url": "/s/private-token", "client_uuid": "private-uuid",
    }])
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
    monkeypatch.setattr(ui_next, "list_ui_settings_inventory", lambda **_kwargs: rows)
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


def test_server_inventory_uses_stored_data_and_never_claims_unknown_runtime(monkeypatch) -> None:
    raw_server_id = "provider-server-internal-id"
    monkeypatch.setattr(ui_next, "list_servers", lambda **_kwargs: [{
        "server_id": raw_server_id,
        "server_name": "Example VPN",
        "inventory_state": "active",
        "selectable": True,
        "auto_eligible": True,
        "country_code": "NL",
        "preferences": {"vpn_auto": True, "vpn_auto_priority": 2},
        "ping": {"background": {"status": "unknown", "checked_at": None}},
    }])
    monkeypatch.setattr(ui_next, "get_routing_global_state", lambda **_kwargs: {
        "desired_mode": "direct", "server_mode": "fixed", "desired_fixed_server_id": raw_server_id,
        "selective_default": "direct",
    })
    monkeypatch.setattr("fwrouter_api.services.vpn_auto_exclusive.get_vpn_auto_exclusive_source_ref", lambda: None)
    monkeypatch.setattr(ui_next, "peek_live_probe_cache_with_expiry", lambda _key: None)
    monkeypatch.setattr(ui_next, "peek_readonly_mihomo_observation", lambda _adapter: (_ for _ in ()).throw(
        AssertionError("DIRECT must not read VPN health")))

    response = _client().get("/api/v2/ui-next/api/servers")
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["items"][0]["id"] == ui_next._opaque_id("server", raw_server_id)
    assert data["items"][0]["check"]["state"] == "unknown"
    assert data["activeServerId"] is None
    assert data["selection"]["mode"] == "manual"
    assert data["selection"]["targetServerId"] == ui_next._opaque_id("server", raw_server_id)
    assert "vpnState" not in data["routing"]
    assert raw_server_id not in response.text


def test_modules_and_subscriptions_drop_urls_secrets_and_actions(monkeypatch) -> None:
    monkeypatch.setattr(ui_next, "fetch_modules", lambda: [{
        "module_name": "vpn", "desired_state": "enabled", "runtime_state": "running",
        "apply_state": "clean", "installed": True,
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
    assert modules.json()["data"]["items"][1]["connected"] is None
    assert modules.json()["data"]["items"][1]["actions"] == {}
    assert subscriptions.json()["data"]["sources"][0]["serverCount"] == 3
    assert "url" not in subscriptions.json()["data"]["sources"][0]
    for body in (modules.text, subscriptions.text):
        assert "not-returned" not in body
        assert "private-token" not in body
        assert "user:pass" not in body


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


def test_secondary_ui_does_not_attribute_default_health_to_a_possible_replacement(monkeypatch) -> None:
    from dataclasses import replace
    from fwrouter_api.services import runtime_adapters as adapters

    modules, connections, cached = _managed_health_modules(monkeypatch)
    monkeypatch.setattr(ui_next, "get_cached_schema_state", lambda: {})
    monkeypatch.setattr(ui_next, "summarize_schema_state", lambda _state: {"ok": True})
    _health_clock(monkeypatch)
    monkeypatch.setattr(ui_next, "peek_live_probe_cache_with_expiry", lambda _key: ({
        "runtime_state": "running", "checked_at": "2026-01-01T00:00:00Z"}, 2.0))
    monkeypatch.setattr(ui_next, "peek_readonly_mihomo_observation", lambda _adapter: (
        ui_next.MihomoHealth(ui_next.MihomoRuntimeState.RUNNING, active_server_id="example"),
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

    connections.append({"connection_type": "external_vpn_module", "replacement_target": ""})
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


def test_secondary_ui_does_not_attribute_default_health_to_a_possible_replacement(monkeypatch) -> None:
    from dataclasses import replace
    from fwrouter_api.services import runtime_adapters as adapters

    modules, connections, cached = _managed_health_modules(monkeypatch)
    monkeypatch.setattr(ui_next, "get_cached_schema_state", lambda: {})
    monkeypatch.setattr(ui_next, "summarize_schema_state", lambda _state: {"ok": True})
    _xray_health_clock(monkeypatch)
    monkeypatch.setattr(ui_next, "peek_live_probe_cache_with_expiry", lambda _key: ({
        "runtime_state": "running", "checked_at": "2026-01-01T00:00:00Z"}, 2.0))
    monkeypatch.setattr(ui_next, "peek_readonly_mihomo_health", lambda _adapter: {
        "runtime_state": "running", "active_server_id": "example"})
    monkeypatch.setattr(ui_next, "peek_readonly_mihomo_observation", lambda _adapter: (
        ui_next.MihomoHealth(ui_next.MihomoRuntimeState.RUNNING), 2.0, ui_next.datetime.now(ui_next.UTC),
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

    connections.append({"connection_type": "external_vpn_module", "replacement_target": ""})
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


def test_facade_reads_initialized_fixture_without_starting_runtime_checks(monkeypatch) -> None:
    from fwrouter_api.adapters import mihomo, xray

    def forbidden(*_args, **_kwargs):
        raise AssertionError("Read-only UI must not start a runtime check")

    monkeypatch.setattr(mihomo.DEFAULT_MIHOMO_ADAPTER, "health", forbidden)
    monkeypatch.setattr(xray.DEFAULT_XRAY_ADAPTER, "health", forbidden)
    client = _client()
    for resource in ("servers", "inventory", "subscriptions", "modules", "events", "health", "rules", "traffic-monthly"):
        response = client.get(f"/api/v2/ui-next/api/{resource}")
        assert response.status_code == 200, (resource, response.text)
        assert response.json()["ok"] is True
