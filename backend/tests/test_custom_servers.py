from __future__ import annotations
from _test_support import (
    configure_test_state_dir_without_schedulers as _configure_env,
    maintenance_import_test_client as _maintenance_client,
)
from fwrouter_api.db.connection import initialize_database


import json
from contextlib import contextmanager
from pathlib import Path

from fastapi.testclient import TestClient
import pytest

from fwrouter_api.adapters.subscription import SubscriptionRefreshResult, SubscriptionRefreshStatus, SubscriptionServer
from fwrouter_api.db.connection import db_session
from fwrouter_api.main import create_app
from fwrouter_api.services.control_plane_transfer import export_control_plane_snapshot
from fwrouter_api.services.custom_servers import (
    VIRTUAL_XRAY_VPN_AUTO_SERVER_ID,
    resolve_runtime_proxy_rows,
)
from fwrouter_api.services.mihomo_config import build_mihomo_config
from fwrouter_api.services.subscription import _source_id, refresh_subscription_inventory




def _client() -> TestClient:
    return TestClient(create_app(enable_startup_tasks=False))


def test_servers_list_excludes_virtual_xray_vpn_auto_by_default(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    with _client() as client:
        default_response = client.get("/api/v2/servers?inventory_state=active&limit=1000")
        explicit_response = client.get(
            "/api/v2/servers?inventory_state=active&include_virtual_xray_vpn_auto=true&limit=1000"
        )

    assert default_response.status_code == 200
    default_servers = default_response.json()["data"]["servers"]
    assert all(server["server_id"] != VIRTUAL_XRAY_VPN_AUTO_SERVER_ID for server in default_servers)

    assert explicit_response.status_code == 200
    explicit_servers = explicit_response.json()["data"]["servers"]
    assert any(server["server_id"] == VIRTUAL_XRAY_VPN_AUTO_SERVER_ID for server in explicit_servers)


@pytest.fixture
def catalog_topology_ids(monkeypatch, tmp_path: Path) -> list[tuple[str, ...]]:
    from fwrouter_api.services import provider_admin_projection, server_inventory

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    observed: list[tuple[str, ...]] = []

    def observe_page(ids: list[str]) -> dict[str, dict[str, object]]:
        observed.append(tuple(ids))
        return {}

    monkeypatch.setattr(server_inventory, "get_runtime_logical_topologies", observe_page)
    monkeypatch.setattr(server_inventory, "get_runtime_logical_topology", lambda _: None)
    monkeypatch.setattr(
        provider_admin_projection, "provider_members_by_logical_id", lambda *_args, **_kwargs: {},
    )
    return observed


def test_server_catalog_ranks_owned_custom_before_limit_and_keeps_filters(
    catalog_topology_ids: list[tuple[str, ...]],
) -> None:
    from fwrouter_api.services.custom_servers import list_servers_api
    from fwrouter_api.services.server_inventory import (
        StoredServerInventoryPage,
        list_servers,
        list_servers_for_readonly_inventory,
    )

    ordinary = "custom-https:fixture-nonowner"
    custom = "fixture:owner-row"
    with db_session() as connection:
        connection.executemany(
            "INSERT INTO servers (server_id, server_name, inventory_state) VALUES (?, ?, 'active')",
            [(ordinary, "Alpha"), (custom, "Zulu")],
        )
        connection.execute(
            """
            INSERT INTO server_custom_https_proxy (server_id, proxy_type, host, port, tls, skip_cert_verify)
            VALUES (?, 'http', 'fixture.example.test', 8080, 0, 0)
            """,
            (custom,),
        )
        connection.execute(
            "INSERT INTO server_preferences (server_id, global_list) VALUES (?, 0)",
            (custom,),
        )

    full = list_servers_api(inventory_state="active", limit=2)
    first = list_servers_api(inventory_state="active", limit=1)
    filtered = list_servers_api(inventory_state="active", global_list=True, limit=1)
    assert [row["server_id"] for row in full] == [custom, ordinary]
    assert [row["kind"] for row in full] == ["custom_https_proxy", "vpn_server"]
    assert first == full[:1]
    assert [row["server_id"] for row in filtered] == [ordinary]
    assert catalog_topology_ids == [(custom, ordinary), (custom,), (ordinary,)]

    assert [row["server_id"] for row in list_servers(inventory_state="active", limit=1)] == [ordinary]
    readonly = list_servers_for_readonly_inventory(limit=1)
    assert [row["server_id"] for row in readonly] == [ordinary]
    assert isinstance(readonly, StoredServerInventoryPage) and readonly.has_more is True


def test_server_catalog_limits_by_unicode_name_order_and_deterministic_ties(
    catalog_topology_ids: list[tuple[str, ...]],
) -> None:
    from fwrouter_api.services.custom_servers import list_servers_api

    with db_session() as connection:
        connection.executemany(
            "INSERT INTO servers (server_id, server_name, inventory_state) VALUES (?, ?, 'active')",
            [
                ("fixture:ya-lower", "я"),
                ("fixture:ya-z", "Я"),
                ("fixture:yu", "ю"),
                ("fixture:ya-a", "Я"),
            ],
        )

    expected = ["fixture:yu", "fixture:ya-a", "fixture:ya-z", "fixture:ya-lower"]
    for limit in range(1, len(expected) + 1):
        assert [row["server_id"] for row in list_servers_api(limit=limit)] == expected[:limit]
    assert catalog_topology_ids == [tuple(expected[:limit]) for limit in range(1, len(expected) + 1)]


def test_custom_https_proxy_server_appears_in_servers_list_without_password(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    with _client() as client:
        create_response = client.post(
            "/api/v2/servers/custom/https",
            json={
                "server_name": "Office Proxy",
                "host": "proxy.example.com",
                "port": 8443,
                "username": "alice",
                "password": "secret-pass",
                "tls": True,
                "sni": "proxy.example.com",
                "vpn_auto": True,
            },
        )

        assert create_response.status_code == 200
        created = create_response.json()["data"]["custom_server"]["server"]
        server_id = created["server_id"]
        assert created["origin"]["kind"] == "custom_https_proxy"
        assert created["custom_proxy"]["password_configured"] is True

        list_response = client.get("/api/v2/servers")
        assert list_response.status_code == 200
        listed = next(
            server
            for server in list_response.json()["data"]["servers"]
            if server["server_id"] == server_id
        )
        assert listed["provider_name"] == "custom proxy"
        assert listed["preferences"]["vpn_auto"] is True
        assert listed["preferences"]["vpn_auto_priority"] == -1
        assert listed["preferences"]["vpn_auto_priority_origin"] == "manual"
        assert listed["preferences"]["global_list"] is True
        assert listed["custom_proxy"]["host"] == "proxy.example.com"
        assert listed["custom_proxy"]["proxy_type"] == "http"
        assert listed["custom_proxy"]["password_configured"] is True
        assert '"password":' not in json.dumps(listed, ensure_ascii=False)

        get_response = client.get(f"/api/v2/servers/{server_id}")
        assert get_response.status_code == 200
        fetched = get_response.json()["data"]["server"]
        assert fetched["custom_proxy"]["username"] == "alice"
        assert fetched["custom_proxy"]["password_configured"] is True


def test_custom_https_proxy_update_keeps_vpn_auto_manual_only_priority(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    with _client() as client:
        create_response = client.post(
            "/api/v2/servers/custom/proxy",
            json={
                "server_name": "Office Proxy",
                "proxy_type": "socks5",
                "host": "proxy.example.com",
                "port": 1080,
                "vpn_auto": True,
                "global_list": True,
            },
        )
        assert create_response.status_code == 200
        server_id = create_response.json()["data"]["custom_server"]["server"]["server_id"]

        update_response = client.put(
            f"/api/v2/servers/custom/proxy/{server_id}",
            json={
                "server_name": "Office Proxy",
                "proxy_type": "socks5",
                "host": "proxy.example.com",
                "port": 1081,
                "vpn_auto": True,
                "global_list": True,
            },
        )

    assert update_response.status_code == 200
    updated = update_response.json()["data"]["custom_server"]["server"]
    assert updated["server_name"] == "Office Proxy"
    assert updated["preferences"]["vpn_auto"] is True
    assert updated["preferences"]["vpn_auto_priority"] == -1
    assert updated["preferences"]["vpn_auto_priority_origin"] == "manual"
    assert updated["preferences"]["global_list"] is True


def test_custom_proxy_name_conflicts_preserve_scope_and_current_server(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    with db_session() as connection:
        connection.execute(
            "INSERT INTO servers (server_id, server_name, inventory_state) VALUES (?, ?, 'missing')",
            ("fixture:subscription", "Reserved Proxy"),
        )

    path = "/api/v2/servers/custom/proxy"
    body = {"server_name": "Office Proxy", "host": "proxy.example.test", "port": 1080, "global_list": False}
    with _client() as client:
        duplicate = client.post(path, json={**body, "server_name": " Reserved Proxy "}).json()
        assert duplicate["error"]["code"] == "CUSTOM_SERVER_NAME_ALREADY_EXISTS"
        assert duplicate["data"]["custom_server"]["server"] is None

        created = client.post(path, json=body).json()
        assert created["ok"]
        server_id = created["data"]["custom_server"]["server"]["server_id"]
        update = f"{path}/{server_id}"
        kept = client.put(update, json={**body, "server_name": " Office Proxy ", "port": 1081}).json()
        assert kept["ok"]

        duplicate = client.put(update, json={**body, "server_name": " Reserved Proxy ", "port": 1082}).json()
        assert duplicate["error"]["code"] == "CUSTOM_SERVER_NAME_ALREADY_EXISTS"
        current = duplicate["data"]["custom_server"]["server"]
        assert current["server_id"] == server_id
        assert current["server_name"] == "Office Proxy"
        assert current["custom_proxy"]["port"] == 1081
        assert client.post(path, json={**body, "server_name": "reserved proxy"}).json()["ok"]

    with db_session() as connection:
        assert connection.execute("SELECT COUNT(*) FROM servers WHERE server_name = ?", ("Reserved Proxy",)).fetchone()[0] == 1


@pytest.mark.parametrize("operation", ["create", "update"])
def test_custom_proxy_rejects_name_claimed_after_validation(
    monkeypatch, tmp_path: Path, isolated_host_observations, operation: str,
) -> None:
    from fwrouter_api.services import custom_servers

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    path = "/api/v2/servers/custom/proxy"
    original = {
        "server_name": "Current Proxy",
        "host": "current.example.test",
        "port": 1080,
        "vpn_auto": False,
        "global_list": False,
    }
    race_name = "Concurrent Proxy"
    winner_input = {
        **original, "server_name": f"  {race_name}", "host": "winner.example.test", "port": 1081,
    }
    loser_input = {
        **original, "server_name": f"{race_name}  ", "host": "loser.example.test", "port": 1082,
    }
    tables = ("servers", "server_preferences", "server_ping_state", "server_custom_https_proxy")

    def snapshot_rows():
        with db_session() as connection:
            return {
                table: {row["server_id"]: tuple(row) for row in connection.execute(f"SELECT * FROM {table}")}
                for table in tables
            }

    winner = None
    committed_rows = None
    original_guard = custom_servers.xray_writer_guard

    @contextmanager
    def commit_winner_before_guard(*, timeout_seconds):
        nonlocal winner, committed_rows
        assert winner is None
        with db_session() as connection:
            assert connection.execute(
                "SELECT 1 FROM servers WHERE server_name = ?", (race_name,),
            ).fetchone() is None

        # The losing request reached its guard after validation. Commit a real
        # winning request in its own session before letting the loser proceed.
        with monkeypatch.context() as winning_write:
            winning_write.setattr(custom_servers, "xray_writer_guard", original_guard)
            result = custom_servers.create_custom_https_proxy_server(**winner_input)
        assert result["ok"]
        winner = result["server"]
        assert winner is not None
        committed_rows = snapshot_rows()
        with original_guard(timeout_seconds=timeout_seconds):
            yield

    with _client() as client:
        server_id = None
        if operation == "update":
            created = client.post(path, json=original).json()
            assert created["ok"]
            server_id = created["data"]["custom_server"]["server"]["server_id"]

        before = snapshot_rows()
        monkeypatch.setattr(custom_servers, "xray_writer_guard", commit_winner_before_guard)
        if operation == "create":
            response = client.post(path, json=loser_input).json()
        else:
            response = client.put(f"{path}/{server_id}", json=loser_input).json()

    assert response["ok"] is False
    assert response["error"]["code"] == "CUSTOM_SERVER_NAME_ALREADY_EXISTS"
    current = response["data"]["custom_server"]["server"]
    if operation == "create":
        assert current is None
    else:
        assert current["server_id"] == server_id
        assert current["server_name"] == original["server_name"]
        assert current["custom_proxy"]["host"] == original["host"]
        assert current["custom_proxy"]["port"] == original["port"]

    assert winner is not None
    assert winner["server_name"] == race_name
    assert winner["custom_proxy"]["host"] == winner_input["host"]
    assert winner["custom_proxy"]["port"] == winner_input["port"]
    assert committed_rows is not None
    winner_id = winner["server_id"]
    for table in tables:
        assert set(committed_rows[table]) - set(before[table]) == {winner_id}
        assert {key: value for key, value in committed_rows[table].items() if key != winner_id} == before[table]
    assert snapshot_rows() == committed_rows


def test_custom_https_proxy_server_runtime_raw_includes_credentials(
    monkeypatch,
    tmp_path: Path,
    isolated_host_observations,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    with _client() as client:
        response = client.post(
            "/api/v2/servers/custom/https",
            json={
                "server_name": "Secure Proxy",
                "host": "secure.example.com",
                "port": 9443,
                "username": "bob",
                "password": "top-secret",
                "tls": True,
                "skip_cert_verify": True,
                "path": "/connect",
                "global_list": True,
            },
        )
    assert response.status_code == 200
    created = response.json()["data"]["custom_server"]["server"]

    runtime_rows = resolve_runtime_proxy_rows(inventory_state="active", limit=1000)
    custom_row = next(
        row
        for row in runtime_rows
        if row["server_id"] == created["server_id"]
    )
    assert custom_row["raw"]["password"] == "top-secret"
    assert custom_row["raw"]["username"] == "bob"
    assert custom_row["raw"]["type"] == "http"

    config = build_mihomo_config()
    proxy = next(item for item in config["proxies"] if item["name"] == "Secure Proxy")
    assert proxy["server"] == "secure.example.com"
    assert proxy["skip-cert-verify"] is True
    listeners = config["listeners"]
    mixed_listener = next(item for item in listeners if item["type"] == "mixed")
    redir_listener = next(item for item in listeners if item["type"] == "redir")
    tproxy_listener = next(item for item in listeners if item["type"] == "tproxy")
    assert mixed_listener["proxy"] == "vpn-global"
    assert redir_listener["port"] == 5202
    assert redir_listener["rule"] == "fwrouter-transparent"
    assert tproxy_listener["port"] == 5203
    assert tproxy_listener["rule"] == "fwrouter-transparent"
    assert config["rules"] == ["MATCH,DIRECT"]
    assert config["fwrouter"]["resolved_selective_default"] == "direct"
    assert config["fwrouter"]["final_match_rule"] == "MATCH,DIRECT"
    assert config["fwrouter"]["transparent_final_match_rule"] == "MATCH,DIRECT"


def test_custom_socks5_proxy_server_runtime_raw_uses_socks5(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    with _client() as client:
        response = client.post(
            "/api/v2/servers/custom/proxy",
            json={
                "server_name": "Proxy6 SOCKS5",
                "proxy_type": "socks5",
                "host": "192.0.2.44",
                "port": 8000,
                "username": "user1",
                "password": "pw1",
                "vpn_auto": True,
            },
        )
    assert response.status_code == 200
    created = response.json()["data"]["custom_server"]["server"]

    runtime_rows = resolve_runtime_proxy_rows(inventory_state="active", limit=1000)
    custom_row = next(
        row
        for row in runtime_rows
        if row["server_id"] == created["server_id"]
    )
    assert custom_row["raw"]["type"] == "socks5"
    assert custom_row["raw"]["username"] == "user1"
    assert custom_row["raw"]["password"] == "pw1"
    assert "tls" not in custom_row["raw"]


def test_mihomo_config_renders_simple_rules(
    monkeypatch,
    tmp_path: Path,
    isolated_host_observations,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    config = build_mihomo_config()
    assert config["rules"] == ["MATCH,DIRECT"]
    assert config["fwrouter"]["resolved_selective_default"] == "direct"



def test_subscription_refresh_does_not_mark_custom_servers_missing(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    with _client() as client:
        response = client.post(
            "/api/v2/servers/custom/https",
            json={
                "server_name": "Keep Me",
                "host": "keep.example.com",
                "port": 8443,
                "password": "pw",
            },
        )
    assert response.status_code == 200
    custom_server_id = response.json()["data"]["custom_server"]["server"]["server_id"]

    monkeypatch.setattr(
        "fwrouter_api.adapters.subscription.DEFAULT_SUBSCRIPTION_ADAPTER.refresh",
        lambda url: SubscriptionRefreshResult(
            status=SubscriptionRefreshStatus.SUCCESS,
            servers=[
                SubscriptionServer(
                    server_id="sub-1",
                    server_name="Subscription Server",
                    provider_name="subscription",
                    raw={"name": "Subscription Server", "type": "http", "server": "sub.example.com", "port": 8080},
                )
            ],
            message="ok",
        ),
    )

    with db_session() as connection:
        connection.execute(
            """
            INSERT INTO subscription_state (id, url, status)
            VALUES (1, 'https://provider.example.test/config', 'idle')
            ON CONFLICT(id) DO UPDATE SET url = excluded.url, status = 'idle'
            """
        )

    result = refresh_subscription_inventory()
    assert result["ok"] is True

    with db_session() as connection:
        row = connection.execute(
            "SELECT inventory_state FROM servers WHERE server_id = ?",
            (custom_server_id,),
        ).fetchone()
    assert row is not None
    assert row["inventory_state"] == "active"


def test_subscription_refresh_identity_churn_preserves_custom_server_state(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    with _client() as client:
        response = client.post(
            "/api/v2/servers/custom/proxy",
            json={
                "server_name": "Proxy не заходит",
                "proxy_type": "socks5",
                "host": "192.0.2.44",
                "port": 8000,
                "username": "user",
                "password": "pw",
                "vpn_auto": True,
            },
        )
    assert response.status_code == 200
    custom_server_id = response.json()["data"]["custom_server"]["server"]["server_id"]
    source_url = "https://provider.example.test/config"
    source_id = _source_id(source_url)
    with db_session() as connection:
        connection.execute(
            """
            UPDATE server_preferences
            SET vpn_auto = 1,
                vpn_auto_priority = 4,
                vpn_auto_priority_origin = 'manual',
                global_list = 1
            WHERE server_id = ?
            """,
            (custom_server_id,),
        )
        connection.execute(
            """
            UPDATE server_ping_state
            SET status = 'success',
                last_ping_ms = 77,
                checked_at = '2026-01-01T00:00:00+00:00',
                checked_by = 'ui'
            WHERE server_id = ?
            """,
            (custom_server_id,),
        )
        connection.execute(
            """
            INSERT INTO subscription_state (id, url, status)
            VALUES (1, 'https://provider.example.test/config', 'idle')
            ON CONFLICT(id) DO UPDATE SET url = excluded.url, status = 'idle'
            """
        )
        connection.execute(
            """
            INSERT INTO servers (server_id, server_name, provider_name, raw_json, inventory_state)
            VALUES ('sub:old', 'Subscription Churn', 'subscription', '{}', 'active')
            """
        )
        connection.execute("INSERT INTO server_preferences (server_id) VALUES ('sub:old')")
        connection.execute("INSERT INTO server_ping_state (server_id) VALUES ('sub:old')")
        connection.execute(
            """
            INSERT INTO subscription_server_memberships (
                source_id,
                server_id,
                source_url,
                entry_identity_hash,
                parser_format,
                display_name,
                is_active
            )
            VALUES (?, 'sub:old', ?, 'old', 'pytest', 'Subscription Churn', 1)
            """,
            (source_id, source_url),
        )

    monkeypatch.setattr(
        "fwrouter_api.adapters.subscription.DEFAULT_SUBSCRIPTION_ADAPTER.refresh",
        lambda url: SubscriptionRefreshResult(
            status=SubscriptionRefreshStatus.SUCCESS,
            servers=[
                SubscriptionServer(
                    server_id="sub:new",
                    server_name="Subscription Churn",
                    provider_name="subscription",
                    raw={
                        "name": "Subscription Churn",
                        "type": "http",
                        "server": "new-sub.example.com",
                        "port": 8080,
                    },
                )
            ],
            message="ok",
        ),
    )

    result = refresh_subscription_inventory()
    assert result["ok"] is True

    with db_session() as connection:
        custom = connection.execute(
            """
            SELECT s.server_id, s.server_name, s.provider_name, s.inventory_state,
                   p.vpn_auto, p.vpn_auto_priority, p.vpn_auto_priority_origin,
                   p.global_list, ps.status, ps.last_ping_ms, ps.checked_by
            FROM servers AS s
            JOIN server_preferences AS p ON p.server_id = s.server_id
            JOIN server_ping_state AS ps ON ps.server_id = s.server_id
            WHERE s.server_id = ?
            """,
            (custom_server_id,),
        ).fetchone()
        custom_memberships = connection.execute(
            "SELECT COUNT(*) AS count FROM subscription_server_memberships WHERE server_id = ?",
            (custom_server_id,),
        ).fetchone()["count"]
        custom_duplicates = connection.execute(
            """
            SELECT COUNT(*) AS count
            FROM servers
            WHERE server_name = 'Proxy не заходит'
              AND provider_name = 'custom proxy'
            """
        ).fetchone()["count"]
        old_subscription = connection.execute(
            "SELECT inventory_state FROM servers WHERE server_id = 'sub:old'"
        ).fetchone()
        new_subscription = connection.execute(
            "SELECT inventory_state FROM servers WHERE server_id = 'sub:new'"
        ).fetchone()

    assert dict(custom) == {
        "server_id": custom_server_id,
        "server_name": "Proxy не заходит",
        "provider_name": "custom proxy",
        "inventory_state": "active",
        "vpn_auto": 1,
        "vpn_auto_priority": 4,
        "vpn_auto_priority_origin": "manual",
        "global_list": 1,
        "status": "success",
        "last_ping_ms": 77,
        "checked_by": "ui",
    }
    assert custom_memberships == 0
    assert custom_duplicates == 1
    assert old_subscription["inventory_state"] == "missing"
    assert new_subscription["inventory_state"] == "active"


def test_custom_server_transfer_redacts_credentials_by_default_and_imports_with_secrets(
    monkeypatch,
    tmp_path: Path,
    isolated_host_observations,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    with _client() as client:
        response = client.post(
            "/api/v2/servers/custom/https",
            json={
                "server_name": "Transfer Proxy",
                "host": "transfer.example.com",
                "port": 443,
                "username": "carol",
                "password": "secret-transfer",
            },
        )
    assert response.status_code == 200

    redacted_snapshot = export_control_plane_snapshot(include_secrets=False, write_file=False)["snapshot"]
    redacted_rows = redacted_snapshot["state"]["server_custom_https_proxy"]
    assert redacted_rows[0]["username"] is None
    assert redacted_rows[0]["password"] is None
    assert redacted_rows[0]["credentials_redacted"] is True
    assert "custom_server_credentials_redacted" in redacted_snapshot["warnings"]

    full_snapshot = export_control_plane_snapshot(include_secrets=True, write_file=False)["snapshot"]

    with db_session() as connection:
        connection.execute("DELETE FROM servers")

    with _maintenance_client(monkeypatch, tmp_path) as client:
        import_response = client.post(
            "/api/v2/transfer/control-plane/import",
            json={"snapshot": full_snapshot, "normalize_runtime_state": True},
        )
    assert import_response.status_code == 200
    assert import_response.json()["data"]["import"]["ok"] is True

    with db_session() as connection:
        row = connection.execute(
            """
            SELECT username, password
            FROM server_custom_https_proxy
            WHERE server_id IN (SELECT server_id FROM servers WHERE server_name = 'Transfer Proxy')
            """
        ).fetchone()
    assert row is not None
    assert row["username"] == "carol"
    assert row["password"] == "secret-transfer"


@pytest.mark.parametrize("route", ["https", "proxy"])
def test_proxy_options_are_not_silently_discarded(monkeypatch, tmp_path, route):
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    url = f"/api/v2/servers/custom/{route}"
    payload = {"server_name": "Office", "host": "proxy.example.test", "port": 1080, "proxy_type": "socks5", "global_list": False}
    with _client() as client:
        for option in ({"tls": True}, {"sni": "example.test"}, {"skip_cert_verify": True}, {"path": "/test"}):
            rejected = client.post(url, json={**payload, **option}).json()
            assert rejected["ok"] is False
            assert rejected["error"]["code"] == "CUSTOM_SERVER_OPTION_UNSUPPORTED"
        invalid = client.post(url, json={**payload, "unknown_option": "private-value"})
        assert invalid.status_code == 422
        assert "private-value" not in invalid.text
        created = client.post(url, json=payload).json()["data"]["custom_server"]["server"]
        assert created["custom_proxy"]["tls"] is False
        update = client.put(f"{url}/{created['server_id']}", json={**payload, "port": 1081, "sni": "example.test"})
        assert update.json()["error"]["code"] == "CUSTOM_SERVER_OPTION_UNSUPPORTED"
        with db_session() as connection:
            row = connection.execute(
                "SELECT port, tls, sni FROM server_custom_https_proxy WHERE server_id = ?", (created["server_id"],)
            ).fetchone()
            assert tuple(row) == (1080, 0, None)
        https = client.post(url, json={**payload, "server_name": "HTTPS", "proxy_type": "http"}).json()
        assert https["data"]["custom_server"]["server"]["custom_proxy"]["tls"] is True
