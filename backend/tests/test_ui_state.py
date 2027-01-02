from __future__ import annotations
from _test_support import configure_test_state_dir_and_clear_live_probe_cache as _configure_env

import json
from pathlib import Path

from fastapi.testclient import TestClient
from contextlib import contextmanager

from fwrouter_api.db.connection import db_session, initialize_database
from fwrouter_api.main import create_app
from fwrouter_api.services.external_collectors import (
    external_connection_collector_last_run,
    run_due_external_collectors_once,
)
from fwrouter_api.services.jobs import create_job, mark_job_running
from fwrouter_api.services.live_probe_cache import clear_live_probe_cache, get_live_probe_cache
from fwrouter_api.services.logs import write_operational_log, write_technical_log
from fwrouter_api.services.external_connections_registry import (
    get_external_connection,
    get_external_connection_generated_state,
    list_external_connections,
    mark_external_connection_seen,
    upsert_external_connection_generated_state,
    upsert_external_connection_record,
)
from fwrouter_api.services.ui_display_settings import external_connection_contract
from fwrouter_api.services.ui_display_settings import (
    ExternalConnectionValidationError,
    create_custom_external_connection,
    delete_custom_external_connection,
    preview_custom_external_connection,
    upsert_custom_external_connection,
)
from fwrouter_api.services.ui_state import (
    _month_key,
    _summarize_log_event,
    filter_ui_clients,
    get_ui_display_settings,
    get_ui_settings_workspace,
    list_ui_settings_inventory,
    list_ui_clients,
    save_ui_display_settings,
)
from fwrouter_api.services import ui_state_summary
from fwrouter_api.services import presentation_client_list_admission
from fwrouter_api.services.ui_client_list_settings import read_client_list_settings
from fwrouter_api.routes.subjects import SetSubjectModeRequest, set_subject_mode_endpoint


@contextmanager
def _verified_client_list_write_for_service_test():
    """Exercise persistence logic with an admitted request grant; HTTP auth is tested separately."""
    grant = presentation_client_list_admission._Grant()
    marker = presentation_client_list_admission._GRANT.set(grant)
    try:
        yield
    finally:
        grant.revoke()
        presentation_client_list_admission._GRANT.reset(marker)


def test_router_summary_keeps_canonical_current_server_id_for_fixed_target(monkeypatch) -> None:
    monkeypatch.setattr(ui_state_summary, "get_routing_global_state", lambda **_: {
        "server_mode": "fixed",
        "applied_fixed_server_id": "canonical-server-id",
        "desired_fixed_server_id": "canonical-server-id",
        "active_auto_server_id": "different-auto-id",
        "applied_mode": "vpn",
    })
    monkeypatch.setattr(ui_state_summary, "get_router_self_subject", lambda: None)
    monkeypatch.setattr(ui_state_summary, "_active_job", lambda _: None)
    monkeypatch.setattr(ui_state_summary, "_server_name_by_id", lambda server_id: "Friendly display name")

    summary = ui_state_summary._build_ui_router_summary()

    assert summary["current_server_id"] == "canonical-server-id"
    assert summary["current_server_name"] == "Friendly display name"
    assert summary["server_mode"] == "FIXED"


def test_settings_workspace_redacts_subscription_urls_but_keeps_source_refs(monkeypatch) -> None:
    secret_url = "https://user:password@provider.example/list?token=private-token"
    monkeypatch.setattr(ui_state_summary, "get_ui_display_settings", lambda: {})
    monkeypatch.setattr(ui_state_summary, "_ui_workspace_counts", lambda **_: {})
    monkeypatch.setattr(ui_state_summary, "fetch_modules", lambda: [])
    monkeypatch.setattr(ui_state_summary, "get_subscription_state", lambda: {
        "url": secret_url,
        "status": "success",
        "error_message": f"download failed: {secret_url}",
        "metadata": {"subscriptions": {"items": [{
            "url": secret_url,
            "enabled": True,
            "display_name": "Safe provider label",
            "metadata": {"final_url": secret_url},
        }]}},
    })
    monkeypatch.setattr(ui_state_summary, "get_xray_status", lambda: {})
    monkeypatch.setattr(ui_state_summary, "_system_subject_counts", lambda: {})
    monkeypatch.setattr(ui_state_summary, "summarize_ui_log_events", lambda _items: [])
    monkeypatch.setattr(ui_state_summary, "list_operational_logs", lambda **_: [])
    monkeypatch.setattr(ui_state_summary, "list_technical_logs", lambda **_: [])
    monkeypatch.setattr(ui_state_summary, "_display_systems", lambda **_: [])
    monkeypatch.setattr(ui_state_summary, "get_ui_router_summary", lambda: {})
    monkeypatch.setattr(ui_state_summary, "get_traffic_accounting_state", lambda: {})

    workspace = ui_state_summary._build_ui_settings_workspace()
    subscription = workspace["subscription"]
    item = subscription["metadata"]["subscriptions"]["items"][0]

    assert "url" not in subscription
    assert subscription["url_saved"] is True
    assert item["source_ref"].startswith("src:")
    assert item["display_name"] == "Safe provider label"
    assert item["metadata"]["final_url"] == "[REDACTED]"
    rendered = repr(subscription)
    assert secret_url not in rendered
    assert "private-token" not in rendered
    assert "password" not in rendered




def _routing_rows() -> list[dict[str, object]]:
    with db_session() as connection:
        rows = connection.execute("SELECT * FROM routing_global_state ORDER BY id").fetchall()
    return [dict(row) for row in rows]


def _seed_expired_fixed_routing_state() -> None:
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
                active_auto_server_id,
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
                NULL,
                'clean'
            )
            """
        )


def _bind_mesh_connections(monkeypatch, *connection_ids: str) -> None:
    from fwrouter_api.services import external_source_observations as observations

    connections = {
        key: {"connection_id": key, "runtime_type": "mesh", "integration_mode": "command_probe", "collector_config": {"script_id": "mesh_status"}}
        for key in connection_ids
    }
    monkeypatch.setattr(observations, "enabled_ingress_connections", lambda: connections)


def _seed_ui_clients() -> None:
    current_month = _month_key()
    with db_session() as connection:
        connection.execute(
            """
            INSERT INTO subjects (
                subject_id, subject_type, subject_role, implementation_kind, stable_key, display_name, alias,
                desired_mode, runtime_state, is_active, last_seen_at
            ) VALUES
                ('lan:aa-bb', 'lan', 'lan_client', 'lan', 'lan:aa-bb', 'Desktop', 'Desktop', 'global', 'active', 1, '2026-06-01T10:00:00Z'),
                ('connection-a:node-1', 'external_network_client', 'external_network_source', 'mesh', 'connection-a:node-1', 'Mesh Macbook', 'Mesh Macbook', 'global', 'active', 1, '2026-06-01T09:00:00Z'),
                ('xray:human-1', 'explicit_external_client', 'vless_client', 'xray', 'xray:human-1', 'stepan', 'Stepan', 'enabled', 'running', 0, '2026-06-01T08:00:00Z'),
                ('xray:internal-1', 'explicit_external_client', 'vless_client', 'xray', 'xray:internal-1', 'vpn-auto-test', 'vpn-auto-test', 'enabled', 'running', 0, '2026-06-01T07:00:00Z')
            """
        )

        connection.execute(
            """
            INSERT INTO subject_lan (subject_id, mac_address, ip_address, hostname)
            VALUES ('lan:aa-bb', 'AA:BB', '192.168.0.10', 'desktop')
            """
        )
        connection.executemany(
            """
            UPDATE subjects
            SET metadata_json = json(?)
            WHERE subject_id = ?
            """,
            [
                (
                    json.dumps(
                        {
                            "provider": "mesh",
                            "connection_id": "connection-a",
                            "detail": {
                                "node_id": "node-1",
                                "provider_ip": "100.64.0.20",
                                "ip_address": "100.64.0.20",
                                "hostname": "macbook",
                                "user_name": "sergey",
                                "online": True,
                            },
                        },
                        ensure_ascii=False,
                        sort_keys=True,
                    ),
                    "connection-a:node-1",
                ),
                (
                    json.dumps(
                        {
                            "provider": "xray",
                            "detail": {
                                "client_id": "human-1",
                                "client_uuid": "human-1",
                                "email": "stepan@fwrouter.local",
                                "enabled": True,
                            },
                        },
                        ensure_ascii=False,
                        sort_keys=True,
                    ),
                    "xray:human-1",
                ),
                (
                    json.dumps(
                        {
                            "provider": "xray",
                            "detail": {
                                "client_id": "internal-1",
                                "client_uuid": "internal-1",
                                "email": "vpn-auto-abcd@fwrouter.local",
                                "enabled": True,
                            },
                        },
                        ensure_ascii=False,
                        sort_keys=True,
                    ),
                    "xray:internal-1",
                ),
            ],
        )
        connection.execute(
            """
            INSERT INTO subscription_accounts (account_id, slug, display_name, enabled)
            VALUES (1, 'stepan', 'Stepan', 1)
            """
        )
        connection.execute(
            """
            INSERT INTO subscription_clients (client_id, account_id, token, app_type, enabled, display_name, last_seen_at, last_user_agent)
            VALUES (1, 1, 'stepan', 'auto', 1, 'Stepan', '2026-06-01 11:00:00', 'TestAgent')
            """
        )
        connection.execute(
            """
            INSERT INTO traffic_monthly (
                subject_id, period_month, direct_rx_bytes, direct_tx_bytes, vpn_rx_bytes, vpn_tx_bytes
            ) VALUES
                ('lan:aa-bb', ?, 1000, 2000, 0, 0),
                ('connection-a:node-1', ?, 0, 0, 4000, 5000),
                ('xray:human-1', ?, 0, 0, 6000, 7000)
            """,
            (current_month, current_month, current_month),
        )


def test_ui_router_summary_get_does_not_expire_fixed_server_ttl(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_expired_fixed_routing_state()
    before = _routing_rows()

    response = TestClient(create_app(enable_startup_tasks=False)).get(
        "/api/v2/ui/router-summary"
    )

    assert response.status_code == 200
    assert _routing_rows() == before


def test_ui_router_summary_uses_display_name_for_active_subscription_server(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    server_id = "sub:abc123"
    with db_session() as connection:
        connection.execute(
            """
            INSERT INTO servers (server_id, server_name, provider_name, inventory_state)
            VALUES (?, '🇩🇪 Auto Server🔋 - Автовыбор', 'subscription', 'active')
            """,
            (server_id,),
        )
        connection.execute(
            """
            INSERT INTO routing_global_state (
                id,
                desired_mode,
                applied_mode,
                selective_default,
                server_mode,
                active_auto_server_id,
                apply_state
            )
            VALUES (1, 'selective', 'selective', 'direct', 'auto', ?, 'clean')
            ON CONFLICT(id) DO UPDATE SET
                desired_mode = excluded.desired_mode,
                applied_mode = excluded.applied_mode,
                selective_default = excluded.selective_default,
                server_mode = excluded.server_mode,
                active_auto_server_id = excluded.active_auto_server_id,
                apply_state = excluded.apply_state
            """,
            (server_id,),
        )

    response = TestClient(create_app(enable_startup_tasks=False)).get(
        "/api/v2/ui/router-summary"
    )
    router = response.json()["data"]["router"]

    assert response.status_code == 200
    assert router["active_auto_server_id"] == server_id
    assert router["current_server_name"] == "🇩🇪 Auto Server🔋 - Автовыбор"
    assert router["current_server_source"] == "auto"
    assert router["fixed_server_id"] is None
    assert not router["current_server_name"].startswith("sub:")


def test_ui_router_summary_ignores_stale_fixed_target_in_auto_mode(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    with db_session() as connection:
        connection.execute(
            "INSERT INTO servers (server_id, server_name, provider_name, inventory_state) VALUES (?, ?, 'pytest', 'active')",
            ("server-auto", "Auto server"),
        )
        connection.execute(
            "INSERT INTO servers (server_id, server_name, provider_name, inventory_state) VALUES (?, ?, 'pytest', 'active')",
            ("server-stale-fixed", "Stale fixed server"),
        )
        connection.execute(
            """
            INSERT INTO routing_global_state (
                id, desired_mode, applied_mode, selective_default, server_mode,
                desired_fixed_server_id, applied_fixed_server_id, active_auto_server_id,
                apply_state
            ) VALUES (1, 'vpn', 'vpn', 'direct', 'auto', ?, ?, ?, 'clean')
            """,
            ("server-stale-fixed", "server-stale-fixed", "server-auto"),
        )

    response = TestClient(create_app(enable_startup_tasks=False)).get(
        "/api/v2/ui/router-summary"
    )
    router = response.json()["data"]["router"]

    assert response.status_code == 200
    assert router["server_mode"] == "AUTO"
    assert router["current_server_name"] == "Auto server"
    assert router["current_server_source"] == "auto"
    assert router["fixed_server_id"] is None


def test_ui_settings_inventory_get_does_not_expire_fixed_server_ttl(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_expired_fixed_routing_state()
    before = _routing_rows()

    response = TestClient(create_app(enable_startup_tasks=False)).get(
        "/api/v2/ui/settings/inventory?live_observations=false"
    )

    assert response.status_code == 200
    assert _routing_rows() == before


def test_ui_readmodels_share_subject_health_from_projection(monkeypatch, tmp_path: Path, isolated_host_observations, mesh_ingress) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_ui_clients()

    monkeypatch.setattr(
        "fwrouter_api.services.state_projection.build_runtime_enforcement_state",
        lambda **_: {
            "supported_modes": {"direct": True, "selective": True, "vpn": True},
            "traffic_enforcement_guaranteed": True,
            "enforcement_level": "global_selective_enforced",
            "active_mode_matches_intent": True,
        },
    )

    clients = {item["subject_id"]: item for item in list_ui_clients()}
    inventory = {item["subject_id"]: item for item in list_ui_settings_inventory(include_inactive=True)}

    assert clients["lan:aa-bb"]["health"]["state"] == inventory["lan:aa-bb"]["health"]["state"]
    assert clients["connection-a:node-1"]["health"]["state"] == inventory["connection-a:node-1"]["health"]["state"]
    assert inventory["connection-a:node-1"]["health"]["state"] in {
        "healthy",
        "warning",
        "degraded",
        "failed",
        "inactive",
        "disabled",
        "unknown",
    }


def test_ui_display_settings_roundtrip(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    defaults = get_ui_display_settings()
    assert defaults["show_internal_vless"] is False
    assert defaults["system_visibility"]["lan"] is True
    assert defaults["system_visibility"]["external_network_source"] is True
    assert defaults["hidden_subject_ids"] == []
    assert defaults["subject_traffic_preferences"] == {}

    with _verified_client_list_write_for_service_test():
        saved = save_ui_display_settings(
            {
                "system_visibility": {
                    "lan": False,
                    "external_network_source": True,
                    "vless_client": True,
                },
                "show_inactive": True,
                "show_internal_vless": True,
                "hidden_subject_ids": ["lan:aa-bb", "docker:web-1"],
                "subject_traffic_preferences": {
                    "lan:aa-bb": ["direct_rx_bytes", "vpn_tx_bytes"],
                    "xray:human-1": ["vpn_rx_bytes", "vpn_tx_bytes"],
                },
            },
            client_list_expected_etag=read_client_list_settings()["etag"],
        )

    assert saved["system_visibility"]["lan"] is False
    assert saved["hidden_subject_ids"] == ["lan:aa-bb", "docker:web-1"]
    assert saved["subject_traffic_preferences"]["lan:aa-bb"] == ["direct_rx_bytes", "vpn_tx_bytes"]
    assert get_ui_display_settings()["show_internal_vless"] is True
    assert get_ui_display_settings()["hidden_subject_ids"] == ["lan:aa-bb", "docker:web-1"]
    assert get_ui_display_settings()["subject_traffic_preferences"]["xray:human-1"] == ["vpn_rx_bytes", "vpn_tx_bytes"]


def test_ui_display_settings_identical_save_skips_write_invalidation_and_prewarm(
    monkeypatch,
    tmp_path: Path,
) -> None:
    from fwrouter_api.db import connection as db_connection

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    payload = {
        "system_visibility": {"lan": False},
        "show_inactive": True,
        "hidden_subject_ids": ["lan:one"],
    }
    invalidations: list[str] = []
    prewarms: list[dict[str, object]] = []
    monkeypatch.setattr(
        "fwrouter_api.services.live_probe_cache.clear_live_probe_cache_matching",
        lambda _predicate: invalidations.append("clear workspace"),
    )
    monkeypatch.setattr(
        "fwrouter_api.services.runtime_prewarm.prime_runtime_read_models_async",
        lambda **kwargs: prewarms.append(kwargs),
    )
    expected_etag = read_client_list_settings()["etag"]
    with _verified_client_list_write_for_service_test():
        save_ui_display_settings(payload, client_list_expected_etag=expected_etag)
    expected_etag = read_client_list_settings()["etag"]

    with db_session() as connection:
        before = connection.execute(
            "SELECT value_json, updated_at FROM settings WHERE key = 'ui.admin_client_display.v1'"
        ).fetchone()
    assert before is not None
    invalidations.clear()
    prewarms.clear()

    sql_kinds: list[str] = []
    original_connect = db_connection.connect

    def traced_connect():
        connection = original_connect()
        connection.set_trace_callback(
            lambda statement: sql_kinds.append(
                statement.lstrip().split(None, 1)[0].split("(", 1)[0].upper()
            )
        )
        return connection

    monkeypatch.setattr(db_connection, "connect", traced_connect)
    monkeypatch.setattr("fwrouter_api.services.ui_client_list_settings.connect", traced_connect)
    sql_kinds.clear()

    with _verified_client_list_write_for_service_test():
        save_ui_display_settings(payload, client_list_expected_etag=expected_etag)
    operation_sql = list(sql_kinds)

    with db_session() as connection:
        after = connection.execute(
            "SELECT value_json, updated_at FROM settings WHERE key = 'ui.admin_client_display.v1'"
        ).fetchone()
    assert after is not None
    assert tuple(after) == tuple(before)
    assert operation_sql.count("SELECT") >= 1
    assert not any(kind in {"INSERT", "UPDATE", "DELETE", "REPLACE"} for kind in operation_sql)
    assert operation_sql[-1] == "COMMIT"
    assert invalidations == []
    assert prewarms == []


def test_ui_display_settings_changed_save_invalidates_only_presentation_read_model(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    invalidations: list[str] = []
    prewarms: list[dict[str, object]] = []
    monkeypatch.setattr(
        "fwrouter_api.services.live_probe_cache.clear_live_probe_cache_matching",
        lambda _predicate: invalidations.append("clear workspace"),
    )
    monkeypatch.setattr(
        "fwrouter_api.services.runtime_prewarm.prime_runtime_read_models_async",
        lambda **kwargs: prewarms.append(kwargs),
    )

    with _verified_client_list_write_for_service_test():
        saved = save_ui_display_settings(
            {"show_inactive": True}, client_list_expected_etag=read_client_list_settings()["etag"],
        )

    assert saved["show_inactive"] is True
    assert invalidations == ["clear workspace"]
    assert prewarms == []


def test_ui_display_settings_noop_detection_keeps_json_scalar_types_canonical(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    invalidations: list[str] = []
    prewarms: list[dict[str, object]] = []
    monkeypatch.setattr(
        "fwrouter_api.services.live_probe_cache.clear_live_probe_cache_matching",
        lambda _predicate: invalidations.append("clear workspace"),
    )
    monkeypatch.setattr(
        "fwrouter_api.services.runtime_prewarm.prime_runtime_read_models_async",
        lambda **kwargs: prewarms.append(kwargs),
    )
    payload = {"show_inactive": True}
    legacy_row = {"show_inactive": 1, "show_internal_vless": False}
    with db_session() as connection:
        connection.execute(
            "INSERT INTO settings(key,value_json) VALUES('ui.admin_client_display.v1',?)",
            (json.dumps(legacy_row),),
        )
    legacy_etag = read_client_list_settings()["etag"]
    assert read_client_list_settings()["provenance"] == "legacy_coercion"
    with _verified_client_list_write_for_service_test():
        save_ui_display_settings(payload, client_list_expected_etag=legacy_etag)

    with db_session() as connection:
        adopted_row = connection.execute(
            "SELECT value_json FROM settings WHERE key='ui.admin_client_display.v1'"
        ).fetchone()
    assert adopted_row is not None
    assert type(json.loads(adopted_row["value_json"])["show_inactive"]) is bool
    invalidations.clear()
    prewarms.clear()

    current_etag = read_client_list_settings()["etag"]
    with _verified_client_list_write_for_service_test():
        save_ui_display_settings(payload, client_list_expected_etag=current_etag)

    with db_session() as connection:
        row = connection.execute(
            "SELECT value_json FROM settings WHERE key = 'ui.admin_client_display.v1'"
        ).fetchone()
    assert row is not None
    canonical = json.loads(row["value_json"])
    assert canonical["show_inactive"] is True
    assert type(canonical["show_inactive"]) is bool
    assert invalidations == []
    assert prewarms == []


def test_ui_display_settings_system_visibility_and_custom_external(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    upsert_external_connection_record(
        {
            "connection_id": "custom-monitor",
            "system_id": "custom-monitor",
            "label": "Custom Monitor",
            "description": "External display-only system.",
        }
    )

    saved = save_ui_display_settings(
        {
            "system_visibility": {
                "lan": True,
                "external_network_source": False,
                "vless_client": True,
                "custom-monitor": True,
            },
        }
    )

    assert saved["system_visibility"]["external_network_source"] is False
    assert len(saved["custom_external_systems"]) == 1
    custom = saved["custom_external_systems"][0]
    assert custom["connection_id"] == "custom-monitor"
    assert custom["system_id"] == "custom-monitor"
    assert custom["label"] == "Custom Monitor"
    assert custom["connection_type"] == "external_management"
    assert custom["collector_config"]["trigger"] == "external_system_pushes_on_change"

    workspace = get_ui_settings_workspace()
    systems = {item["system_id"]: item for item in workspace["display_systems"]}

    assert systems["lan"]["kind"] == "core"
    assert "external_network_source" not in systems
    assert systems["custom-monitor"]["kind"] == "external"
    assert systems["custom-monitor"]["manageable_actions"] == []
    assert systems["custom-monitor"]["external_system_id"] == "custom-monitor"
    assert systems["custom-monitor"]["requested_by"] == "external_client:custom-monitor"
    assert systems["custom-monitor"]["collector"] == "external_connection:custom-monitor"
    assert systems["custom-monitor"]["integration_mode"] == "api_push"
    assert systems["custom-monitor"]["refresh_mode"] == "on_change"


def test_external_connection_preview_normalizes_refresh_contract(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    interval = preview_custom_external_connection(
        {
            "connection_id": "connection-a",
            "system_id": "connection-a",
            "label": "Connection A",
            "connection_type": "external_network_source",
            "location": "host",
            "runtime_type": "provider-a",
            "integration_mode": "http_poll",
            "refresh_mode": "interval",
            "collector_config": {
                "url": "http://127.0.0.1:8080/status",
                "interval_seconds": 120,
                "timeout_seconds": 7,
            },
        }
    )["external_connection"]
    assert interval["connection_id"] == "connection-a"
    assert interval["system_id"] == "connection-a"
    assert interval["refresh_mode"] == "interval"
    assert interval["collector_config"]["trigger"] == "poll_interval"
    assert interval["collector_config"]["interval_seconds"] == 120
    assert interval["api_guide"]["collection"]["refresh_mode"] == "interval"

    manual = preview_custom_external_connection(
        {
            "connection_id": "connection-b",
            "system_id": "connection-b",
            "label": "Connection B",
            "connection_type": "external_network_source",
            "location": "host",
            "runtime_type": "provider-b",
            "integration_mode": "http_poll",
            "refresh_mode": "manual",
            "collector_config": {
                "url": "http://127.0.0.1:8080/status",
            },
        }
    )["external_connection"]
    assert manual["refresh_mode"] == "manual"
    assert manual["collector_config"]["trigger"] == "manual_refresh"


def test_external_connection_upsert_and_patch_are_validated(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    result = upsert_custom_external_connection(
        "connection-a",
        {
            "connection_id": "connection-a",
            "system_id": "connection-a",
            "label": "Connection A",
            "connection_type": "external_network_source",
            "location": "host",
            "runtime_type": "provider-a",
            "integration_mode": "file_read",
            "refresh_mode": "interval",
            "collector_config": {
                "path": "/var/lib/fwrouter-v2/external-collectors/connection-a.json",
                "interval_seconds": 300,
            },
        },
    )
    stored = result["external_connection"]
    assert stored["connection_id"] == "connection-a"
    assert stored["system_id"] == "connection-a"
    assert stored["integration_mode"] == "file_read"
    assert stored["collector_config"]["path"].endswith("connection-a.json")
    assert result["display_settings"]["system_visibility"]["connection-a"] is True

    patched = upsert_custom_external_connection(
        "connection-a",
        {"label": "Connection A API", "address": "provider-a.local"},
        partial=True,
    )["external_connection"]
    assert patched["label"] == "Connection A API"
    assert patched["connection_type"] == "external_network_source"

    try:
        upsert_custom_external_connection(
            "connection-a",
            {"connection_type": "external_management"},
            partial=True,
        )
    except ExternalConnectionValidationError as exc:
        assert exc.field_errors["connection_type"] == "immutable"
    else:  # pragma: no cover - defensive
        raise AssertionError("connection_type patch must be rejected")

    try:
        preview_custom_external_connection(
            {
                "connection_id": "connection-b",
                "system_id": "connection-b",
                "label": "Broken poll",
                "connection_type": "external_network_source",
                "integration_mode": "http_poll",
                "refresh_mode": "interval",
                "collector_config": {"interval_seconds": 300},
            }
        )
    except ExternalConnectionValidationError as exc:
        assert exc.field_errors["collector_config.url"] == "required"
    else:  # pragma: no cover - defensive
        raise AssertionError("http_poll without url must be rejected")


def test_ui_display_settings_drops_unknown_builtin_visibility_keys(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    upsert_external_connection_record(
        {
            "connection_id": "custom-monitor",
            "system_id": "custom-monitor",
            "label": "Custom Monitor",
        }
    )

    saved = save_ui_display_settings(
        {
            "system_visibility": {
                "lan": True,
                "mesh": True,
                "xray": False,
                "mihomo": True,
                "custom-monitor": False,
                "external-management-sample-controller": True,
            },
        }
    )

    assert "mesh" not in saved["system_visibility"]
    assert "xray" not in saved["system_visibility"]
    assert "mihomo" not in saved["system_visibility"]
    assert saved["system_visibility"]["custom-monitor"] is False
    assert saved["system_visibility"]["external-management-sample-controller"] is True


def test_external_vpn_connection_exposes_identity_replacement_and_readiness(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    upsert_external_connection_record(
        {
            "connection_id": "connection-a",
            "system_id": "connection-a",
            "label": "Connection A",
            "connection_type": "external_vpn_module",
            "runtime_type": "provider-a",
            "replacement_target": "mihomo",
            "location": "host",
            "endpoints": {
                "tcp_redir_port": "16080",
                "udp_tproxy_port": "16081",
            },
            "capabilities": {
                "supports_transparent_proxy": True,
            },
        }
    )

    workspace = get_ui_settings_workspace()
    systems = {item["system_id"]: item for item in workspace["display_systems"]}
    system = systems["connection-a"]

    assert system["external_system_id"] == "connection-a"
    assert system["requested_by"] == "external_client:connection-a"
    assert system["collector"] == "external_connection:connection-a"
    assert system["replacement_target"] == "mihomo"
    assert system["readiness"]["state"] in {"ready", "active"}
    assert system["readiness"]["details"]["replacement_target"] == "mihomo"
    assert system["readiness"]["details"]["tcp_redir_port_present"] is True
    assert system["readiness"]["details"]["udp_tproxy_port_present"] is True
    assert system["readiness"]["details"]["runtime_adapter_role"] == "vpn_dataplane"
    assert system["api_guide"]["identity"]["external_system_id"] == "connection-a"
    assert system["api_guide"]["replacement_target"] == "mihomo"
    assert system["api_guide"]["collection"]["integration_mode"] == "api_push"
    assert system["api_guide"]["collection"]["refresh_mode"] == "on_change"
    assert system["api_guide"]["traffic_accounting"]["path"] == "/traffic/collect"


def test_external_connection_collector_file_read_manual_refresh(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    import fwrouter_api.services.external_collectors as collectors

    collector_root = (tmp_path / "external-collectors").resolve()
    collector_root.mkdir()
    payload_path = collector_root / "status.json"
    payload_path.write_text(
        """
        {
          "status": "ok",
          "clients": [{"id": "client-1", "label": "Client 1", "address": "100.64.0.10"}],
          "traffic_samples": []
        }
        """,
        encoding="utf-8",
    )
    monkeypatch.setattr(collectors, "ALLOWED_FILE_ROOT", collector_root)

    upsert_external_connection_record(
        {
            "connection_id": "connection-a",
            "system_id": "connection-a",
            "label": "Connection A",
            "connection_type": "external_network_source",
            "runtime_type": "provider-a",
            "integration_mode": "file_read",
            "refresh_mode": "manual",
            "collector_config": {
                "path": str(payload_path),
                "timeout_seconds": 3,
            },
            "endpoints": {
                "client_cidr": "100.64.0.0/10",
            },
            "capabilities": {
                "supports_client_inventory": True,
            },
        }
    )

    client = TestClient(create_app(enable_startup_tasks=False))
    response = client.post("/api/v2/ui/external-connections/connection-a/collect", json={"dry_run": True})
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    collector = body["data"]["collector"]
    assert collector["integration_mode"] == "file_read"
    assert collector["refresh_mode"] == "manual"
    assert collector["payload_summary"]["status"] == "ok"
    assert collector["payload_summary"]["clients_count"] == 1


def test_external_connection_interval_collector_only_runs_when_due(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    import fwrouter_api.services.external_collectors as collectors

    collector_root = (tmp_path / "external-collectors").resolve()
    collector_root.mkdir()
    payload_path = collector_root / "status.json"
    payload_path.write_text('{"status": "ok", "traffic_samples": []}', encoding="utf-8")
    monkeypatch.setattr(collectors, "ALLOWED_FILE_ROOT", collector_root)
    collectors._LAST_RUN_AT.clear()

    upsert_external_connection_record(
        {
            "connection_id": "connection-a",
            "system_id": "connection-a",
            "label": "Connection A",
            "connection_type": "external_network_source",
            "runtime_type": "provider-a",
            "integration_mode": "file_read",
            "refresh_mode": "interval",
            "collector_config": {
                "path": str(payload_path),
                "interval_seconds": 300,
            },
            "endpoints": {
                "client_cidr": "100.64.0.0/10",
            },
            "capabilities": {
                "supports_client_inventory": True,
            },
        }
    )
    upsert_external_connection_record(
        {
            "connection_id": "connection-b",
            "system_id": "connection-b",
            "label": "Connection B",
            "connection_type": "external_network_source",
            "runtime_type": "provider-a",
            "integration_mode": "api_push",
            "refresh_mode": "on_change",
        }
    )

    first = collectors.run_due_external_collectors_once(now=1000.0)
    second = collectors.run_due_external_collectors_once(now=1100.0)
    third = collectors.run_due_external_collectors_once(now=1301.0)

    assert [item["connection_id"] for item in first] == ["connection-a"]
    assert second == []
    assert [item["connection_id"] for item in third] == ["connection-a"]


def test_two_interval_external_collectors_isolate_failure_and_retry(monkeypatch, tmp_path: Path) -> None:
    from fwrouter_api.services import external_collectors, external_connections_registry

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    collector_root = (tmp_path / "external-collectors").resolve()
    collector_root.mkdir()
    monkeypatch.setattr(external_collectors, "ALLOWED_FILE_ROOT", collector_root)
    monkeypatch.setattr(external_collectors, "_LAST_RUN_AT", {})

    def unexpected_io(*_args, **_kwargs):
        raise AssertionError("This test permits only local file collection without accounting.")

    for name in ("_read_http_json", "_read_local_accounting_json", "_run_command_json", "record_traffic_samples"):
        monkeypatch.setattr(external_collectors, name, unexpected_io)

    a, b = "collector-a", "collector-b"
    shared_system_id = "shared-source"
    path_a, path_b = collector_root / "a.json", collector_root / "b.json"

    def write_status(path: Path, phase: str) -> None:
        path.write_text(
            json.dumps({"status": "ok", "details": {"phase": phase}, "traffic_samples": []}),
            encoding="utf-8",
        )

    path_a.write_text("{", encoding="utf-8")
    write_status(path_b, "b-first")

    for connection_id, path, interval in ((a, path_a, 60), (b, path_b, 90)):
        upsert_external_connection_record({
            "connection_id": connection_id,
            "system_id": shared_system_id,
            "label": "Shared source",
            "connection_type": "external_network_source",
            "runtime_type": "provider-a",
            "enabled": True,
            "integration_mode": "file_read",
            "refresh_mode": "interval",
            "collector_config": {"path": str(path), "interval_seconds": interval, "apply_traffic": False},
        })

    # Hold creation time equal so the registry's connection_id tie-breaker puts A before B.
    with db_session() as connection:
        connection.execute(
            "UPDATE external_connections SET created_at = '2026-01-01 00:00:00' WHERE connection_id IN (?, ?)",
            (a, b),
        )
    enabled = list_external_connections(enabled_only=True)
    assert [(item["connection_id"], item["system_id"], item["runtime_type"]) for item in enabled] == [
        (a, shared_system_id, "provider-a"), (b, shared_system_id, "provider-a"),
    ]
    assert [item["last_seen_at"] for item in enabled] == [None, None]

    heartbeat_calls = []
    mark_seen = external_connections_registry.mark_external_connection_seen

    def track_heartbeat(connection_id):
        mark_seen(connection_id)
        heartbeat_calls.append(connection_id)

    monkeypatch.setattr(external_connections_registry, "mark_external_connection_seen", track_heartbeat)

    def collect(now, expected_ids, expected_attempts):
        results = run_due_external_collectors_once(now=now)
        assert [item["connection_id"] for item in results] == expected_ids
        assert all(item["system_id"] == shared_system_id for item in results)
        assert [external_connection_collector_last_run(key) for key in (a, b)] == expected_attempts
        return results

    def assert_success(result, phase):
        assert result["ok"] is True and result["dry_run"] is False
        assert result["payload_summary"]["status"] == "ok"
        assert result["payload_summary"]["details"] == {"phase": phase}
        assert result["payload_summary"]["traffic_samples_count"] == 0
        assert result["traffic_result"] is None

    failed_a, first_b = collect(1000.0, [a, b], [1000.0, 1000.0])
    assert failed_a["ok"] is False
    assert failed_a["error_code"] == "EXTERNAL_COLLECTOR_FAILED"
    assert_success(first_b, "b-first")
    assert heartbeat_calls == [b]
    assert get_external_connection(a)["last_seen_at"] is None
    assert get_external_connection(b)["last_seen_at"] is not None

    write_status(path_a, "a-retry")
    collect(1059.0, [], [1000.0, 1000.0])
    assert heartbeat_calls == [b]
    assert get_external_connection(a)["last_seen_at"] is None

    (retried_a,) = collect(1060.0, [a], [1060.0, 1000.0])
    assert_success(retried_a, "a-retry")
    assert heartbeat_calls == [b, a]
    assert get_external_connection(a)["last_seen_at"] is not None

    write_status(path_b, "b-next")
    (next_b,) = collect(1090.0, [b], [1060.0, 1090.0])
    assert_success(next_b, "b-next")
    assert heartbeat_calls == [b, a, b]


def test_external_vpn_xray_replacement_contract_endpoint(monkeypatch, tmp_path: Path) -> None:
    from fwrouter_api.services import external_vpn, modules, runtime_adapters

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    monkeypatch.setattr(modules, "MANAGED_INSTALL_MARKERS", {})
    probe_calls = []

    def forbid_probe(kind):
        def probe(*_args, **_kwargs):
            probe_calls.append(kind)
            raise AssertionError(f"Unexpected readiness probe: {kind}")

        return probe

    monkeypatch.setattr(external_vpn, "_http_healthcheck_ready", forbid_probe("http"))
    monkeypatch.setattr(external_vpn, "_tcp_port_ready", forbid_probe("tcp"))

    upsert_external_connection_record(
        {
            "connection_id": "connection-a",
            "system_id": "connection-a",
            "label": "Connection A",
            "connection_type": "external_vpn_module",
            "runtime_type": "provider-a",
            "replacement_target": "xray",
            "location": "ip",
            "address": "127.0.0.1:18080",
            "endpoints": {
                "controller_url": "http://127.0.0.1:18080/api",
                "subscription_base_url": "http://127.0.0.1:18080/sub",
                "traffic_stats_url": "http://127.0.0.1:18080/stats",
            },
            "capabilities": {
                "supports_client_api": True,
                "supports_subscription_api": True,
                "supports_traffic_stats": True,
            },
        }
    )

    contract = external_connection_contract("connection-a")
    assert contract is not None
    assert contract["readiness"]["details"]["replacement_target"] == "xray"
    assert contract["readiness"]["details"]["replacement_support"] == "explicit_client_runtime_contract"
    assert contract["readiness"]["details"]["runtime_adapter_role"] == "explicit_client_runtime"
    assert contract["api_guide"]["replacement_target"] == "xray"
    assert contract["api_guide"]["explicit_client_runtime"]["supported"] == "external_explicit_client_runtime_contract"
    assert "subscription_base_url" in contract["api_guide"]["available_elements"]["endpoints"]
    assert "supports_client_api" in contract["api_guide"]["available_elements"]["capabilities"]

    client = TestClient(create_app(enable_startup_tasks=False))
    contract_path = "/api/v2/ui/external-connections/connection-a/contract"
    response = client.get(contract_path)
    assert response.status_code == 200
    payload = response.json()
    assert payload["ok"] is True
    assert payload["data"]["contract"]["replacement_target"] == "xray"
    assert payload["data"]["external_connection"]["external_system_id"] == "connection-a"
    readiness = payload["data"]["external_connection"]["readiness"]
    assert readiness["state"] == "active"
    assert readiness["details"]["active_as_runtime_adapter"] is True
    assert readiness["details"]["active_adapter"]["connection_id"] == "connection-a"
    assert readiness["missing_fields"] == []

    draft_id = "preview-only-xray"
    healthcheck = {"healthcheck_url": "http://explicit-client.invalid/health"}
    capabilities = {"supports_client_api": True}
    stored_before = get_external_connection("connection-a")
    etag_before = read_client_list_settings()["etag"]
    assert get_external_connection(draft_id) is None
    active_lookups = []

    def forbid_active_lookup(target):
        active_lookups.append(target)
        raise AssertionError("A preview must not inspect the active runtime.")

    def preview(target, endpoints, declared_capabilities, *, connection_id=draft_id):
        with monkeypatch.context() as draft_patch:
            draft_patch.setattr(runtime_adapters, "active_runtime_adapter_for_replacement_target", forbid_active_lookup)
            response = client.post("/api/v2/ui/external-connections/preview", json={
                "connection_id": connection_id,
                "label": "Preview only",
                "connection_type": "external_vpn_module",
                "runtime_type": "provider-a",
                "location": "host",
                "replacement_target": target,
                "endpoints": endpoints,
                "capabilities": declared_capabilities,
            })
        assert response.status_code == 200
        payload = response.json()
        assert payload["ok"] is True
        data = payload["data"]
        assert data["external_connection"]["connection_id"] == connection_id
        assert get_external_connection(connection_id) == (None if connection_id == draft_id else stored_before)
        assert data["external_connection"]["readiness"] == data["validation"]["readiness"]
        details = data["validation"]["readiness"]["details"]
        assert details["active_as_runtime_adapter"] is False
        assert details["runtime_adapter_role"] is None
        assert "active_adapter" not in details
        return data["validation"]

    configured = preview("  XrAy  ", healthcheck, capabilities)
    assert configured["ok"] is True
    assert configured["readiness"]["state"] == "ready"
    assert configured["readiness"]["details"]["replacement_target"] == "xray"
    assert configured["readiness"]["details"]["active_as_runtime_adapter"] is False
    assert configured["readiness"]["missing_fields"] == []

    for target, endpoints, declared_capabilities, missing in (
        ("xray", {}, capabilities, ["controller_or_healthcheck_url"]),
        ("xray", healthcheck, {}, ["capabilities"]),
        ("mihomo", healthcheck, capabilities, ["proxy_or_transparent_endpoint", "tcp_redir_port", "udp_tproxy_port"]),
    ):
        incomplete = preview(target, endpoints, declared_capabilities)
        assert incomplete["ok"] is False
        assert incomplete["readiness"]["state"] == "incomplete"
        assert incomplete["readiness"]["details"]["active_as_runtime_adapter"] is False
        assert incomplete["readiness"]["missing_fields"] == missing

    unknown = client.post("/api/v2/ui/external-connections/preview", json={
        "connection_id": draft_id, "label": "Unknown runtime",
        "connection_type": "external_vpn_module", "replacement_target": "unknown",
        "endpoints": healthcheck, "capabilities": capabilities,
    }).json()
    assert unknown["ok"] is False
    assert unknown["error"]["fields"]["replacement_target"] == "unsupported"
    assert get_external_connection(draft_id) is None

    incomplete_same_id = preview("xray", {}, {}, connection_id="connection-a")
    assert incomplete_same_id["ok"] is False
    assert incomplete_same_id["readiness"]["state"] == "incomplete"
    assert incomplete_same_id["readiness"]["missing_fields"] == ["controller_or_healthcheck_url", "capabilities"]

    ready_same_id = preview("xray", healthcheck, capabilities, connection_id="connection-a")
    assert ready_same_id["ok"] is True
    assert ready_same_id["readiness"]["state"] == "ready"
    assert ready_same_id["readiness"]["missing_fields"] == []

    assert active_lookups == []
    assert probe_calls == []
    assert get_external_connection("connection-a") == stored_before
    assert read_client_list_settings()["etag"] == etag_before
    response_after = client.get(contract_path)
    assert response_after.status_code == 200
    after = response_after.json()
    assert after["ok"] is True
    assert after["data"] == payload["data"]
    assert probe_calls == []


def test_external_management_contract_endpoint_requires_registered_connection_id(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    write_operational_log(
        event_type="external_action",
        message="External client action.",
        details={
            "management_attribution": {
                "source_type": "external_client",
                "client_name": "sample-controller",
                "channel": "local_api",
                "action": "set_global_mode",
            }
        },
    )

    response = TestClient(create_app(enable_startup_tasks=False)).get(
        "/api/v2/ui/external-connections/external-management-sample-controller/contract"
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["ok"] is False
    assert payload["error"]["code"] == "EXTERNAL_CONNECTION_NOT_FOUND"
    assert get_external_connection("external-management-sample-controller") is None


def test_list_ui_clients_includes_traffic_and_filters_internal_xray(monkeypatch, tmp_path: Path, isolated_host_observations, mesh_ingress) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_ui_clients()
    with db_session() as connection:
        connection.execute("UPDATE subjects SET applied_mode = 'direct' WHERE subject_id = 'connection-a:node-1'")

    clients = list_ui_clients()
    by_subject = {item["subject_id"]: item for item in clients}

    assert by_subject["lan:aa-bb"]["applied_mode"] == "GLOBAL"
    assert by_subject["lan:aa-bb"]["recorded_applied_mode"] is None
    assert by_subject["connection-a:node-1"]["applied_mode"] == by_subject["connection-a:node-1"]["recorded_applied_mode"] == "DIRECT"
    assert by_subject["lan:aa-bb"]["traffic_total_bytes"] == 3000
    assert by_subject["connection-a:node-1"]["traffic_total_bytes"] == 9000
    assert by_subject["lan:aa-bb"]["traffic_month"]["direct_rx_bytes"] == 1000
    assert by_subject["lan:aa-bb"]["traffic_month"]["direct_tx_bytes"] == 2000
    assert by_subject["connection-a:node-1"]["traffic_panel_metrics"][0]["key"] == "vpn_rx_bytes"
    assert "xray:human-1" not in by_subject
    assert "xray:internal-1" not in by_subject
    assert by_subject["lan:aa-bb"]["effective_mode"] == "DIRECT"
    assert by_subject["lan:aa-bb"]["mode_source"] == "GLOBAL"

    filtered = filter_ui_clients(clients)
    filtered_ids = {item["subject_id"] for item in filtered}

    assert "xray:human-1" not in filtered_ids
    assert "xray:internal-1" not in filtered_ids

    visible = filter_ui_clients(
        clients,
        display_settings={
            "system_visibility": {
                "lan": True,
                "external_network_source": True,
                "vless_client": True,
            },
            "show_inactive": True,
            "show_internal_vless": False,
        },
    )
    visible_ids = {item["subject_id"] for item in visible}

    assert "xray:human-1" not in visible_ids
    assert "xray:internal-1" not in visible_ids

    hidden = filter_ui_clients(
        clients,
        display_settings={
            "system_visibility": {
                "lan": True,
                "external_network_source": True,
                "vless_client": True,
            },
            "show_inactive": True,
            "show_internal_vless": True,
            "hidden_subject_ids": ["lan:aa-bb"],
        },
    )
    hidden_ids = {item["subject_id"] for item in hidden}

    assert "lan:aa-bb" not in hidden_ids
    assert "connection-a:node-1" in hidden_ids
    assert "xray:internal-1" not in hidden_ids


def test_system_visibility_filters_ui_clients_and_inventory(monkeypatch, tmp_path: Path, isolated_host_observations, mesh_ingress) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_ui_clients()

    with _verified_client_list_write_for_service_test():
        settings = save_ui_display_settings(
            {
            "system_visibility": {
                "lan": True,
                "external_network_source": False,
                "vless_client": True,
                "docker": True,
                "host": True,
            },
            "show_inactive": True,
            },
            client_list_expected_etag=read_client_list_settings()["etag"],
        )

    filtered_ids = {item["subject_id"] for item in filter_ui_clients(list_ui_clients(), display_settings=settings)}
    inventory_ids = {item["subject_id"] for item in list_ui_settings_inventory(role="all", query="", limit=50)}

    assert "lan:aa-bb" in filtered_ids
    assert "connection-a:node-1" not in filtered_ids
    assert "lan:aa-bb" in inventory_ids
    assert "connection-a:node-1" not in inventory_ids


def test_ui_settings_workspace_exposes_active_apply_job_and_logs(monkeypatch, tmp_path: Path, mesh_ingress) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_ui_clients()

    job = create_job(
        "apply_mutation",
        lock_key="apply",
        requested_by="pytest",
        input_data={"intent": "set_global_mode"},
    )
    mark_job_running(job["job_id"])

    write_operational_log(
        event_type="routing_changed",
        message="Routing updated.",
        details={"source": "pytest"},
    )
    write_technical_log(
        component="pytest",
        event_type="job_debug",
        message="Debug event.",
        details={"job_id": job["job_id"]},
    )

    clear_live_probe_cache()
    workspace = get_ui_settings_workspace()

    assert workspace["router"]["active_job"]["job_id"] == job["job_id"]
    assert workspace["logs"]["operational_count"] >= 1
    assert workspace["logs"]["technical_count"] >= 1
    assert "clients" not in workspace
    assert "system_subjects" not in workspace


def test_external_management_selector_log_is_ui_visible() -> None:
    event = {
        "event_id": "event-1",
        "created_at": "2026-07-18 10:00:00",
        "level": "info",
        "event_type": "vpn_auto_server_switched",
        "subject_id": None,
        "message": "VPN-auto server was switched.",
        "details": {
            "requested_by": "external_client",
            "active_before": "srv-old",
            "active_after": "srv-new",
            "selected_server_name": "Norway",
            "selected_ping": {"last_ping_ms": 42},
        },
    }

    summarized = _summarize_log_event(event)

    assert summarized["ui_visible"] is True
    assert summarized["category"] == "server"
    assert summarized["message"] == "Auto VPN-сервер выбран"
    assert summarized["details"]["Инициатор"] == "external_client"
    assert summarized["details"]["Сервер"] == "Norway"
    assert summarized["details"]["Ping"] == "42 ms"


def test_watchdog_selector_log_is_categorized_as_watchdog() -> None:
    event = {
        "event_id": "event-1",
        "created_at": "2026-08-22 10:00:00",
        "level": "info",
        "event_type": "vpn_auto_server_switched",
        "subject_id": None,
        "message": "VPN-auto server was switched.",
        "details": {
            "requested_by": "fwrouter_watchdog",
            "reason": "watchdog_failover:scheduler_watchdog_check",
            "active_before": "srv-old",
            "active_after": "srv-new",
            "selected_server_name": "Norway",
            "selected_ping": {"last_ping_ms": 42},
        },
    }

    summarized = _summarize_log_event(event)

    assert summarized["ui_visible"] is True
    assert summarized["category"] == "watchdog"
    assert summarized["message"] == "Auto VPN-сервер выбран"
    assert summarized["details"]["Инициатор"] == "fwrouter_watchdog"
    assert summarized["details"]["Сервер"] == "Norway"


def test_selector_control_reason_and_subscription_identity_are_localized_ru_en() -> None:
    selector_event = {
        "event_id": "event-control",
        "created_at": "2026-09-29 10:00:00",
        "level": "info",
        "event_type": "vpn_auto_server_switched",
        "message": "VPN-auto server was switched.",
        "details": {
            "reason_code": "api_controlled_switch",
            "origin": "api",
            "selected_server_name": "Norway",
        },
    }
    disabled_event = {
        "event_id": "event-disabled",
        "created_at": "2026-09-29 10:01:00",
        "level": "info",
        "event_type": "subscription.identity_disabled",
        "message": "Subscription profile disabled.",
        "details": {"mode": "disabled", "reason_code": "xray_subscription_group_disabled"},
    }
    enabled_event = {
        **disabled_event,
        "event_id": "event-enabled",
        "event_type": "subscription.identity_enabled",
        "message": "Subscription profile enabled.",
        "details": {"mode": "vpn", "reason_code": "xray_subscription_group_vpn"},
    }

    ru_selector = _summarize_log_event(selector_event, locale="ru")
    en_selector = _summarize_log_event(selector_event, locale="en")
    ru_disabled = _summarize_log_event(disabled_event, locale="ru")
    en_disabled = _summarize_log_event(disabled_event, locale="en")
    ru_enabled = _summarize_log_event(enabled_event, locale="ru")
    en_enabled = _summarize_log_event(enabled_event, locale="en")

    assert ru_selector["details"]["Причина"] == "Сервер выбран управляющим запросом"
    assert en_selector["details"]["Reason"] == "The server was selected by a control request"
    assert ru_disabled["message"] == "Профиль подписки отключен"
    assert en_disabled["message"] == "Subscription profile disabled"
    assert ru_disabled["details"]["Причина"] == "Профиль отключен без удаления клиента"
    assert en_disabled["details"]["Reason"] == "The profile was disabled without deleting the client"
    assert ru_enabled["message"] == "Профиль подписки включен"
    assert en_enabled["message"] == "Subscription profile enabled"
    assert ru_enabled["details"]["Причина"] == "Профиль и его текущие клиенты переведены в VPN"
    assert en_enabled["details"]["Reason"] == "The profile and its current clients were set to VPN"


def test_rules_validation_log_uses_operator_friendly_reason() -> None:
    event = {
        "event_id": "event-1",
        "created_at": "2026-08-20 09:27:59",
        "level": "error",
        "event_type": "mutation_apply_manual_rules_failed",
        "subject_id": None,
        "message": "Manual rules validation failed.",
        "details": {
            "code": "RULES_VALIDATION_FAILED",
            "message": "Manual rules validation failed.",
        },
    }

    summarized = _summarize_log_event(event)

    assert summarized["ui_visible"] is True
    assert summarized["message"] == "Не удалось применить правила маршрутизации"
    assert summarized["details"]["Код"] == "RULES_VALIDATION_FAILED"
    assert summarized["details"]["Причина"] == (
        "В правилах маршрутизации есть некорректная строка или неподдерживаемый формат."
    )


def test_known_runtime_log_events_are_localized_in_ru_and_en() -> None:
    events = [
        {
            "event_id": "event-1",
            "created_at": "2026-09-03 04:25:48",
            "level": "info",
            "event_type": "xray_binding_materialized",
            "subject_id": None,
            "message": "Xray runtime binding metadata materialized.",
            "details": {},
        },
        {
            "event_id": "event-2",
            "created_at": "2026-09-03 04:13:10",
            "level": "info",
            "event_type": "mihomo_reconciled",
            "subject_id": None,
            "message": "Mihomo runtime reconciled.",
            "details": {},
        },
        {
            "event_id": "event-3",
            "created_at": "2026-09-03 04:13:10",
            "level": "info",
            "event_type": "subscription_refresh_applied",
            "subject_id": None,
            "message": "Subscription refresh downloaded new data and reconciled Mihomo runtime.",
            "details": {},
        },
        {
            "event_id": "event-4",
            "created_at": "2026-09-03 04:13:11",
            "level": "info",
            "event_type": "mihomo_reconcile_skipped",
            "subject_id": None,
            "message": "Mihomo reconcile skipped because active config already matches candidate.",
            "details": {},
        },
    ]

    ru_events = [_summarize_log_event(event, locale="ru") for event in events]
    en_events = [_summarize_log_event(event, locale="en") for event in events]

    assert [event["message"] for event in ru_events] == [
        "Привязки внешних клиентов обновлены",
        "Mihomo runtime синхронизирован",
        "Подписка обновлена и применена",
        "Mihomo runtime уже актуален",
    ]
    assert [event["message"] for event in en_events] == [
        "External client bindings updated",
        "Mihomo runtime reconciled",
        "Subscription refreshed and applied",
        "Mihomo runtime already current",
    ]
    assert ru_events[0]["details"]["Причина"].startswith("Backend синхронизировал")
    assert en_events[0]["details"]["Reason"].startswith("The backend synchronized")
    assert ru_events[1]["category"] == "server"
    assert ru_events[2]["category"] == "settings"


def test_system_inventory_uses_recorded_traffic_without_inventing_zeroes(monkeypatch, tmp_path: Path) -> None:
    from fwrouter_api.services import ui_state_common

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    monkeypatch.setattr(ui_state_common, "_month_key", lambda: "2026-03")
    with db_session() as connection:
        connection.execute("""
            INSERT INTO subjects (subject_id, subject_type, subject_role, implementation_kind, stable_key, desired_mode, is_active)
            VALUES ('docker:web', 'docker', 'docker_runtime', 'docker', 'web', 'vpn', 1),
                   ('docker:idle', 'docker', 'docker_runtime', 'docker', 'idle', 'direct', 1),
                   ('docker:direct-only', 'docker', 'docker_runtime', 'docker', 'direct-only', 'direct', 1),
                   ('host:past', 'host', 'host_runtime', 'host', 'past', 'direct', 1),
                   ('fwrouter:none', 'fwrouter', 'router_core', 'fwrouter', 'none', 'direct', 1)
        """)
        connection.execute("INSERT INTO subject_docker (subject_id) VALUES ('docker:web'), ('docker:idle')")
        connection.execute("INSERT INTO subject_docker (subject_id) VALUES ('docker:direct-only')")
        connection.execute("INSERT INTO subject_host (subject_id) VALUES ('host:past')")
        connection.execute("""
            INSERT INTO traffic_monthly (subject_id, period_month, direct_rx_bytes, direct_tx_bytes,
                                         vpn_rx_bytes, vpn_tx_bytes, blocked_rx_bytes, blocked_tx_bytes)
            VALUES ('docker:web', '2026-03', 1, 2, 3, 4, 5, 6),
                   ('docker:web', '2026-02', 10, 0, 0, 0, 0, 0),
                   ('docker:idle', '2026-03', 0, 0, 0, 0, 0, 0),
                   ('host:past', '2026-02', 0, 0, 8, 0, 0, 0)
        """)
        connection.execute("""
            INSERT INTO traffic_monthly (subject_id, period_month, direct_rx_bytes)
            VALUES ('docker:direct-only', '2026-03', 42)
        """)

    settings = {**get_ui_display_settings(), "system_visibility": {"docker": True, "host": True}}
    rows = {item["subject_id"]: item for role in ("docker_runtime", "host_runtime", "router_core")
            for item in list_ui_settings_inventory(role=role, display_settings=settings, live_observations=False)}
    web, idle = rows["docker:web"], rows["docker:idle"]
    assert idle["desired_mode"] == "DIRECT" and "mode_support_state" not in idle
    assert web["recorded_applied_mode"] is None and web["apply_state"] == "clean"
    assert web["supported_admin_modes"] == idle["supported_admin_modes"] == ["direct", "disabled", "vpn"]
    assert rows["host:past"]["supported_admin_modes"] == ["direct", "disabled", "vpn"]
    assert rows["fwrouter:none"]["supported_admin_modes"] == ["direct"]
    assert (web["traffic_month_bytes"], web["traffic_total_bytes"]) == (21, 31)
    assert [metric["bytes"] for metric in web["traffic_panel_metrics"]] == [3, 4]
    assert idle["traffic_month_bytes"] == idle["traffic_total_bytes"] == 0
    assert [
        (metric["key"], metric["available"], metric["bytes"])
        for metric in idle["traffic_panel_metrics"]
    ] == [("vpn_rx_bytes", True, 0), ("vpn_tx_bytes", True, 0)]
    assert idle["traffic_month"]["vpn_rx_bytes"] == idle["traffic_month"]["vpn_tx_bytes"] == 0
    direct_only = rows["docker:direct-only"]
    assert direct_only["traffic_month_bytes"] == direct_only["traffic_total_bytes"] == 42
    assert direct_only["traffic_month"]["direct_rx_bytes"] == 42
    assert all(direct_only["traffic_month"][key] is None for key in ("direct_tx_bytes", "vpn_rx_bytes", "vpn_tx_bytes"))
    assert [
        (metric["key"], metric["available"], metric["bytes"])
        for metric in direct_only["traffic_panel_metrics"]
    ] == [("vpn_rx_bytes", False, None), ("vpn_tx_bytes", False, None)]
    assert ui_state_common._traffic_maps()[2]["docker:direct-only"]["vpn_rx_bytes"] == 0
    past = rows["host:past"]
    assert past["traffic_total_bytes"] == past["traffic_month"]["vpn_rx_total_bytes"] == 8
    assert rows["fwrouter:none"]["traffic_total_bytes"] is None
    for item in (past, rows["fwrouter:none"]):
        assert item["traffic_month_bytes"] is None
        assert all(item["traffic_month"][key] is None for key in ui_state_common.TRAFFIC_METRIC_KEYS)
        assert [
            (metric["key"], metric["available"], metric["bytes"])
            for metric in item["traffic_panel_metrics"]
        ] == [("vpn_rx_bytes", False, None), ("vpn_tx_bytes", False, None)]
    assert ui_state_common._traffic_maps()[2]["host:past"]["vpn_rx_bytes"] == 0


def test_system_inventory_preserves_partial_external_directions_only_while_available(monkeypatch) -> None:
    from fwrouter_api.services import ui_state_common

    monkeypatch.setattr(ui_state_common, "get_external_traffic_accounting_owner", lambda: {"connection_id": "fixture"})
    monkeypatch.setattr(ui_state_common, "_month_key", lambda: "2026-03")
    row = {"subject_id": "docker:web", "period_month": "2026-03", "vpn_rx_bytes": 0, "vpn_tx_bytes": 7}
    for state, expected in (("available", [0, 7]), ("stale", [None, None])):
        snapshot = {"source_state": state, "traffic_monthly": [row]}
        monkeypatch.setattr(ui_state_common, "get_external_traffic_monthly", lambda data=snapshot: data)
        item = {"inventory_role": "docker_runtime", "subject_id": row["subject_id"]}
        ui_state_common._populate_traffic(item, {}, *ui_state_common._load_traffic_maps())
        assert item["traffic_month_bytes"] is None and item["traffic_total_bytes"] is None
        assert [metric["bytes"] for metric in item["traffic_panel_metrics"]] == expected
        assert item["traffic_state"] == item["traffic_month"]["traffic_state"] == state
        if state == "available":
            assert [item["traffic_month"][key] for key in ("vpn_rx_bytes", "vpn_tx_bytes")] == expected


def test_ui_settings_inventory_is_loaded_separately(monkeypatch, tmp_path: Path, isolated_host_observations, mesh_ingress) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_ui_clients()
    from fwrouter_api.services import external_source_observations as observations

    def fake_read(provider, *, connection_id, collector_config):
        assert (provider, connection_id, collector_config) == ("mesh", "connection-a", {"script_id": "mesh_status"})
        return observations.external_source_observations_from_payload(
            provider,
            {"Peer": [{"ID": "node-1", "Online": True, "Addresses": ["192.0.2.20"]}]},
            connection_id=connection_id,
        )

    monkeypatch.setattr(observations, "cached_external_source_observations", fake_read)
    # A provider contract alone does not authorize an instance probe.
    original_scoped = next(
        item for item in list_ui_settings_inventory(role="external_network_source", query="", limit=50)
        if item["subject_id"] == "connection-a:node-1"
    )
    assert original_scoped["live_observation"] is None and original_scoped["live_state"] == "unknown"
    assert original_scoped["online"] is True and original_scoped["hostname"] == "macbook"
    _bind_mesh_connections(monkeypatch, "connection-a")

    all_items = list_ui_settings_inventory(role="all", query="", limit=50)
    docker_items = list_ui_settings_inventory(role="docker_runtime", query="", limit=50)
    lan_items = list_ui_settings_inventory(role="lan_client", query="desk", limit=50)
    vless_hidden_items = list_ui_settings_inventory(role="vless_client", query="", limit=50)
    external_network_items = list_ui_settings_inventory(role="external_network_source", query="", limit=50)
    vless_items = list_ui_settings_inventory(role="vless_client", query="", limit=50)

    assert any(item["subject_id"] == "lan:aa-bb" for item in all_items)
    assert all(item["subject_id"] != "xray:human-1" for item in vless_hidden_items)
    assert [item["subject_id"] for item in external_network_items] == ["connection-a:node-1"]
    assert external_network_items[0]["inventory_role"] == "external_network_source"
    assert external_network_items[0]["kind"] == "external_network_source"
    assert external_network_items[0]["implementation_kind"] == "mesh"
    assert external_network_items[0]["implementation_label"] == "Mesh"
    assert external_network_items[0]["display_system_id"] == "external-network-mesh"
    assert external_network_items[0]["live_state"] == "online"
    assert all(item["inventory_role"] == "vless_client" for item in vless_items)
    assert all(item["kind"] == "vless_client" for item in vless_items)
    assert all(item["implementation_kind"] == "xray" for item in vless_items)
    assert docker_items == []
    assert len(lan_items) == 1
    assert lan_items[0]["subject_id"] == "lan:aa-bb"

    # The direct inventory reads above may warm independent UI caches. The
    # workspace count assertion verifies a fresh summary for this fixture.
    clear_live_probe_cache()
    workspace = get_ui_settings_workspace()
    assert workspace["counts"]["external_network_source"] == 1
    assert workspace["counts"]["vless_client"] == 0



def test_ui_inventory_scopes_live_and_cached_observations_by_connection(
    monkeypatch, tmp_path: Path, mesh_ingress, isolated_host_observations,
) -> None:
    from fwrouter_api.services import external_source_observations as observations

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    scopes = ("connection-a", "connection-b")
    _bind_mesh_connections(monkeypatch, *scopes)
    with db_session() as connection:
        connection.executemany(
            """
            INSERT INTO subjects (
                subject_id, subject_type, subject_role, implementation_kind, stable_key, display_name,
                desired_mode, applied_mode, apply_state, runtime_state, is_active, metadata_json
            ) VALUES (?, 'external_network_client', 'external_network_source', 'mesh', ?, '',
                      'direct', 'direct', 'clean', 'active', 1, json(?))
            """,
            [
                (f"{scope}:shared-peer", f"{scope}:shared-peer", json.dumps({
                    "provider": "mesh",
                    "connection_id": scope,
                    "detail": {"provider_ip": "192.0.2.21", "online": False},
                })) for scope in scopes
            ],
        )

    sample = observations.external_source_observations_from_payload(
        "mesh",
        {"Peer": [{"ID": "shared-peer", "Online": True, "HostName": "first-peer", "Addresses": ["192.0.2.22"]}]},
        connection_id="connection-a",
    )
    calls = []

    def fake_read(provider, *, connection_id, collector_config):
        assert provider == "mesh" and collector_config == {"script_id": "mesh_status"}
        calls.append(connection_id)
        # Even a misplaced response must not be used by a different connection.
        key = observations.external_source_observation_cache_key(provider, connection_id, collector_config)
        return get_live_probe_cache(key, ttl_seconds=3600.0, loader=lambda: sample)

    monkeypatch.setattr(observations, "cached_external_source_observations", fake_read)
    clear_live_probe_cache()
    for live in (True, False):
        rows = {
            item["subject_id"]: item for item in list_ui_settings_inventory(
                role="external_network_source", live_observations=live,
            )
        }
        assert set(calls) == set(scopes)
        if live:
            live_calls = list(calls)
        else:
            assert calls == live_calls
        matched = rows["connection-a:shared-peer"]
        assert matched["live_state"] == "online" and matched["online"] is True
        assert matched["hostname"] == "first-peer" and matched["ip_address"] == "192.0.2.22"
        item = rows["connection-b:shared-peer"]
        assert item["live_observation"] is None and item["live_state"] == "unknown"
        assert item["online"] is False
        assert item["ip_address"] == "192.0.2.21"
        assert item["hostname"] is None and item["display_name"] == "192.0.2.21"
        assert item["committed_desired_mode"] == "DIRECT" and item["runtime_state"] == "active"


def test_ui_settings_inventory_external_client_exposes_subscription_url(monkeypatch, tmp_path: Path, isolated_host_observations) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    with db_session() as connection:
        connection.execute(
            """
            INSERT INTO subjects (
                subject_id, subject_type, subject_role, implementation_kind, stable_key, display_name, alias,
                desired_mode, runtime_state, is_active, last_seen_at, metadata_json
            ) VALUES (?, 'explicit_external_client', 'vless_client', 'xray', ?, 'Misha', 'Misha', 'enabled', 'running', 1, '2026-06-01T08:00:00Z', json(?))
            """,
            (
                "xray:uuid-misha",
                "xray:uuid-misha",
                json.dumps(
                    {
                        "provider": "xray",
                        "detail": {
                            "client_id": "uuid-misha",
                            "client_uuid": "uuid-misha",
                            "email": "misha",
                            "enabled": True,
                            "subscription_path": "/api/v2/xray/clients/uuid-misha/subscription",
                        },
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                ),
            ),
        )
    with _verified_client_list_write_for_service_test():
        save_ui_display_settings(
            {
                "system_visibility": {"vless_client": True},
                "show_inactive": True,
                "show_internal_vless": True,
            },
            client_list_expected_etag=read_client_list_settings()["etag"],
        )

    items = list_ui_settings_inventory(role="vless_client", query="Misha", limit=50, include_inactive=True)
    human = next(item for item in items if item["subject_id"] == "xray:uuid-misha")

    assert human["subscription_url"] == "/s/misha"
    assert human["connection_uri"] is None
    assert human["email"] == "misha"


def test_ui_settings_inventory_can_skip_blocking_live_observations(monkeypatch, tmp_path: Path, mesh_ingress) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_ui_clients()
    _bind_mesh_connections(monkeypatch, "connection-a")

    def fail_live_probe(provider: str, **kwargs) -> dict[str, object]:
        raise AssertionError(f"unexpected live provider acquisition for {provider}")

    monkeypatch.setattr(
        "fwrouter_api.services.ui_state_inventory._subject_health_by_subject_for_ui",
        lambda *, blocking=True: (_ for _ in ()).throw(AssertionError("health projection should be nonblocking"))
        if blocking
        else {},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.external_source_observations.cached_external_source_observations",
        fail_live_probe,
    )

    items = list_ui_settings_inventory(
        role="external_network_source",
        query="",
        limit=50,
        live_observations=False,
    )

    assert [item["subject_id"] for item in items] == ["connection-a:node-1"]
    assert items[0]["live_state"] in {"unknown", "offline"}
    assert items[0]["health"]["state"] == "unknown"
    assert items[0]["health"]["reason"] == "HEALTH_EVIDENCE_NOT_LOADED"


def test_ui_next_inventory_keeps_policy_separate_from_last_apply(monkeypatch, tmp_path: Path) -> None:
    from fwrouter_api.routes import ui_next

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    with db_session() as connection:
        connection.execute("""
            INSERT INTO subjects (subject_id, subject_type, subject_role, implementation_kind, stable_key,
                                  desired_mode, applied_mode, apply_state, is_active)
            VALUES ('lan:new', 'lan', 'lan_client', 'lan', 'new', 'vpn', NULL, 'pending', 1),
                   ('lan:old', 'lan', 'lan_client', 'lan', 'old', 'direct', 'vpn', 'failed', 1)
        """)
        connection.execute("INSERT INTO subject_lan (subject_id) VALUES ('lan:new'), ('lan:old')")

    client = TestClient(create_app(enable_startup_tasks=False))
    response = client.get("/api/v2/ui-next/api/inventory")
    assert response.status_code == 200
    items = {item["id"]: item for item in response.json()["data"]["items"]}
    for subject_id, policy, last_apply, state in (
        ("lan:new", "VPN", None, "pending"), ("lan:old", "DIRECT", "VPN", "failed"),
    ):
        key = ui_next._opaque_id("client", subject_id)
        detail = client.get(f"/api/v2/ui-next/api/client/{key}")
        assert detail.status_code == 200
        for row in (items[key], detail.json()["data"]):
            assert row["desiredMode"] == row["egress"] == policy
            assert row["applyState"] == state
            assert row.get("appliedMode") == last_apply
            assert "observedEgress" not in row


def test_settings_inventory_projects_ingress_policy_across_emergency(monkeypatch, tmp_path: Path, mesh_ingress) -> None:
    from unittest.mock import Mock

    from _test_support import database_table_snapshot
    from fwrouter_api.services import external_source_observations, provider_recovery, subject_policy

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_ui_clients()
    _bind_mesh_connections(monkeypatch, "connection-a")
    _seed_expired_fixed_routing_state()
    with db_session() as connection:
        connection.execute(
            """UPDATE routing_global_state SET desired_mode='selective',
               fixed_server_until=datetime('now', '-1 hour') WHERE id=1"""
        )
        connection.execute("UPDATE subjects SET applied_mode='direct' WHERE subject_id='lan:aa-bb'")
        connection.execute(
            """INSERT INTO subject_user_overrides (subject_id, override_mode, override_until)
               VALUES ('lan:aa-bb', 'vpn', datetime('now', '+1 hour'))"""
        )
        connection.execute(
            """UPDATE subjects SET desired_mode='selective', applied_mode='vpn', apply_state='pending'
               WHERE subject_id='connection-a:node-1'"""
        )
        for desired in ("global", "direct", "disabled"):
            subject_id = f"lan:{desired}"
            connection.execute(
                """INSERT INTO subjects (subject_id, subject_type, subject_role, implementation_kind,
                                          stable_key, desired_mode, applied_mode, is_active)
                   VALUES (?, 'lan', 'lan_client', 'lan', ?, ?, ?, 1)""",
                (subject_id, subject_id, desired, desired),
            )
            connection.execute("INSERT INTO subject_lan (subject_id) VALUES (?)", (subject_id,))

    emergency = Mock(return_value=None)
    forbidden = Mock(side_effect=AssertionError("unexpected per-subject read or runtime work"))
    monkeypatch.setattr(provider_recovery, "emergency_override", emergency)
    monkeypatch.setattr(subject_policy, "_load_active_user_override", forbidden)
    monkeypatch.setattr(subject_policy, "_effective_binding", forbidden)
    monkeypatch.setattr(external_source_observations, "cached_external_source_observations", forbidden)
    client = TestClient(create_app(enable_startup_tasks=False))

    def inventory():
        emergency.reset_mock()
        before = database_table_snapshot()
        response = client.get("/api/v2/ui/settings/inventory?live_observations=false")
        assert response.status_code == 200
        payload = response.json()
        assert payload["ok"] is True
        assert database_table_snapshot() == before
        emergency.assert_called_once_with()
        forbidden.assert_not_called()
        rows = {item["subject_id"]: item for item in payload["data"]["items"]}
        lan, external = rows["lan:aa-bb"], rows["connection-a:node-1"]
        assert lan["committed_desired_mode"] == lan["desired_mode"] == "GLOBAL"
        assert lan["applied_mode"] == "DIRECT"
        assert external["committed_desired_mode"] == external["desired_mode"] == "SELECTIVE"
        assert external["applied_mode"] == "VPN" and external["apply_state"] == "pending"
        assert external["health"]["state"] == "unknown"
        return {
            key: (row["effective_mode"], row["mode_source"])
            for key, row in rows.items()
            if row["inventory_role"] in {"lan_client", "external_network_source"}
        }

    normal = {
        "lan:aa-bb": ("VPN", "USER_OVERRIDE"),
        "connection-a:node-1": ("SELECTIVE", "ADMIN_LOCKED"),
        "lan:global": ("SELECTIVE", "GLOBAL"),
        "lan:direct": ("DIRECT", "ADMIN_LOCKED"),
        "lan:disabled": ("DISABLED", "ADMIN_LOCKED"),
    }
    assert inventory() == normal
    emergency.return_value = {"provider_managed": True, "emergency_direct": True}
    assert inventory() == {
        **normal,
        "lan:aa-bb": ("DIRECT", "EMERGENCY_DIRECT"),
        "connection-a:node-1": ("DIRECT", "EMERGENCY_DIRECT"),
        "lan:global": ("DIRECT", "EMERGENCY_DIRECT"),
    }
    emergency.return_value = None
    assert inventory() == normal


def test_ui_settings_inventory_cache_miss_preserves_disabled_and_inactive_intent(monkeypatch, tmp_path: Path, mesh_ingress) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_ui_clients()
    _bind_mesh_connections(monkeypatch, "connection-a")
    with db_session() as connection:
        connection.execute(
            "UPDATE subjects SET desired_mode = 'disabled' WHERE subject_id = 'connection-a:node-1'"
        )
        connection.execute(
            "UPDATE subjects SET is_active = 0, runtime_state = 'inactive' WHERE subject_id = 'lan:aa-bb'"
        )

    monkeypatch.setattr(
        "fwrouter_api.services.ui_state_inventory._subject_health_by_subject_for_ui",
        lambda *, blocking=True: {},
    )
    monkeypatch.setattr(
        "fwrouter_api.services.external_source_observations.cached_external_source_observations",
        lambda provider, **kwargs: {},
    )

    items = list_ui_settings_inventory(
        role="all",
        query="",
        limit=50,
        include_inactive=True,
        live_observations=False,
    )
    by_subject = {str(item.get("subject_id")): item for item in items if item.get("subject_id")}

    assert by_subject["connection-a:node-1"]["health"] == {"state": "disabled"}
    assert by_subject["lan:aa-bb"]["health"] == {"state": "inactive"}


def test_client_group_health_aggregation_distinguishes_empty_inactive_pending_and_active() -> None:
    from fwrouter_api.services.ui_state_common import _aggregate_subject_health

    assert _aggregate_subject_health([]) == {"state": "unknown"}
    assert _aggregate_subject_health(["disabled", "disabled"]) == {"state": "disabled"}
    assert _aggregate_subject_health(["inactive", "disabled"]) == {"state": "inactive"}
    assert _aggregate_subject_health(["healthy", "disabled"]) == {"state": "healthy"}
    assert _aggregate_subject_health(["unknown", "healthy"]) == {"state": "unknown"}
    assert _aggregate_subject_health(
        [
            {"state": "unknown", "reason": "HEALTH_EVIDENCE_NOT_LOADED"},
            "healthy",
        ]
    ) == {"state": "unknown", "reason": "HEALTH_EVIDENCE_NOT_LOADED"}
    assert _aggregate_subject_health(
        ["unknown", {"state": "unknown", "reason": "HEALTH_EVIDENCE_NOT_LOADED"}]
    ) == {"state": "unknown", "reason": "HEALTH_EVIDENCE_NOT_LOADED"}
    assert _aggregate_subject_health(
        [{"state": "unknown", "reason": "HEALTH_EVIDENCE_NOT_LOADED"}]
    ) == {"state": "unknown", "reason": "HEALTH_EVIDENCE_NOT_LOADED"}


def test_discovered_external_network_source_does_not_create_connection_instance(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    with db_session() as connection:
        connection.execute(
            """
            INSERT INTO subjects (
                subject_id, subject_type, subject_role, implementation_kind, stable_key,
                display_name, alias, desired_mode, runtime_state, is_active, last_seen_at
            )
            VALUES (
                'external-node:1', 'host', 'external_network_source',
                'provider-a', 'provider-a:node-1', 'Provider A node',
                'Provider A node', 'global', 'active', 1, '2026-06-01T09:00:00Z'
            )
            """
        )

    workspace = get_ui_settings_workspace()
    systems = {item["system_id"]: item for item in workspace["display_systems"]}
    assert "external-network-host" not in systems
    assert external_connection_contract("connection-a") is None

    created = upsert_custom_external_connection(
        "connection-a",
        {
            "connection_id": "connection-a",
            "system_id": "connection-a",
            "label": "Provider A",
            "connection_type": "external_network_source",
            "runtime_type": "provider-a",
            "integration_mode": "command_probe",
            "refresh_mode": "interval",
            "address": "provider-a0",
            "collector_config": {
                "script_id": "provider_a_status",
                "interval_seconds": 3600,
            },
        },
        partial=False,
    )["external_connection"]
    assert created["connection_id"] == "connection-a"
    assert created["system_id"] == "connection-a"
    assert created["label"] == "Provider A"
    assert created["custom"] is True
    assert created["connection_type"] == "external_network_source"
    assert created["runtime_type"] == "provider-a"
    assert created["collector_config"]["script_id"] == "provider_a_status"

    contract = external_connection_contract("connection-a")
    assert contract is not None
    assert contract["label"] == "Provider A"
    assert contract["custom"] is True


def test_external_connection_identity_is_not_derived_from_label(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    try:
        preview_custom_external_connection(
            {
                "label": "Connection A",
                "connection_type": "external_network_source",
                "runtime_type": "provider-a",
            }
        )
    except ExternalConnectionValidationError as exc:
        assert exc.code == "INVALID_EXTERNAL_CONNECTION"
        assert exc.field_errors["connection_id"] == "required"
    else:  # pragma: no cover - defensive
        raise AssertionError("external connection identity must not be derived from label")


def test_external_connection_create_generates_backend_connection_id(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    client = TestClient(create_app(enable_startup_tasks=False))
    response = client.post(
        "/api/v2/ui/external-connections",
        json={
            "system_id": "display-system",
            "label": "Connection A",
            "connection_type": "external_network_source",
            "runtime_type": "provider-a",
        },
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["ok"] is True
    created = payload["data"]["external_connection"]
    assert created["connection_id"].startswith("external-network-")
    assert created["connection_id"] != "display-system"
    assert created["system_id"] == "display-system"
    assert get_external_connection(created["connection_id"]) is not None
    assert get_external_connection("display-system") is None


def test_external_connection_record_requires_connection_id(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    try:
        upsert_external_connection_record(
            {
                "system_id": "legacy-system",
                "label": "Legacy System",
                "connection_type": "external_network_source",
                "runtime_type": "provider-a",
            }
        )
    except ExternalConnectionValidationError as exc:
        assert exc.code == "INVALID_EXTERNAL_CONNECTION_ID"
        assert exc.field_errors["connection_id"] == "required"
    else:  # pragma: no cover - defensive
        raise AssertionError("external connection record upsert must require connection_id")

    assert get_external_connection("legacy-system") is None


def test_external_connection_migration_does_not_create_implicit_instances(monkeypatch, tmp_path: Path, mesh_ingress) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    with db_session() as connection:
        connection.execute(
            """
            INSERT OR REPLACE INTO settings (key, value_json)
            VALUES ('ui.admin_client_display.v1', ?)
            """,
            (
                json.dumps(
                    {
                        "custom_external_systems": [
                            {
                                "label": "Connection A",
                                "connection_type": "external_network_source",
                                "runtime_type": "provider-a",
                            }
                        ]
                    },
                    sort_keys=True,
                ),
            ),
        )
        connection.execute(
            """
            INSERT INTO subjects (
                subject_id, subject_type, subject_role, implementation_kind, stable_key,
                display_name, desired_mode, runtime_state, is_active
            ) VALUES (
                'connection-a:node-1', 'external_network_client', 'external_network_source', 'mesh',
                'connection-a:node-1', 'Mesh node', 'global', 'active', 1
            )
            """
        )

    initialize_database()

    assert list_external_connections() == []
    assert get_external_connection("connection-a") is None
    assert get_external_connection("external-network-mesh") is None


def test_two_external_network_connections_same_provider_are_independent(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    first = upsert_custom_external_connection(
        "connection-a",
        {
            "connection_id": "connection-a",
            "system_id": "connection-a",
            "label": "Connection A",
            "connection_type": "external_network_source",
            "runtime_type": "provider-a",
            "integration_mode": "file_read",
            "refresh_mode": "manual",
            "collector_config": {"path": "/var/lib/fwrouter-v2/external-collectors/connection-a.json"},
        },
    )["external_connection"]
    second = upsert_custom_external_connection(
        "connection-b",
        {
            "connection_id": "connection-b",
            "system_id": "connection-b",
            "label": "Connection B",
            "connection_type": "external_network_source",
            "runtime_type": "provider-a",
            "integration_mode": "file_read",
            "refresh_mode": "manual",
            "collector_config": {"path": "/var/lib/fwrouter-v2/external-collectors/connection-b.json"},
        },
    )["external_connection"]

    assert first["connection_id"] != second["connection_id"]
    assert first["runtime_type"] == second["runtime_type"] == "provider-a"
    assert get_external_connection_generated_state(first["connection_id"]) is not None
    assert get_external_connection_generated_state(second["connection_id"]) is not None

    patched = upsert_custom_external_connection(
        first["connection_id"],
        {"label": "Connection A Updated", "address": "provider-a-home"},
        partial=True,
    )["external_connection"]

    assert patched["label"] == "Connection A Updated"
    assert get_external_connection(second["connection_id"])["label"] == "Connection B"
    assert get_external_connection(second["connection_id"])["collector_config"]["path"].endswith("connection-b.json")

    delete_custom_external_connection(first["connection_id"])

    assert get_external_connection(first["connection_id"]) is None
    assert get_external_connection_generated_state(first["connection_id"]) is None
    assert get_external_connection(second["connection_id"]) is not None
    assert get_external_connection_generated_state(second["connection_id"]) is not None


def test_external_management_connections_do_not_collapse_on_secondary_fields(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    first = upsert_custom_external_connection(
        "connection-a",
        {
            "connection_id": "connection-a",
            "system_id": "shared-system",
            "label": "Shared Label",
            "connection_type": "external_management",
            "runtime_type": "provider-a",
        },
    )["external_connection"]
    second = upsert_custom_external_connection(
        "connection-b",
        {
            "connection_id": "connection-b",
            "system_id": "shared-system",
            "label": "Shared Label",
            "connection_type": "external_management",
            "runtime_type": "provider-a",
        },
    )["external_connection"]

    assert first["connection_id"] == "connection-a"
    assert second["connection_id"] == "connection-b"
    assert len([item for item in list_external_connections() if item["system_id"] == "shared-system"]) == 2

    patched = upsert_custom_external_connection(
        "connection-a",
        {"label": "Renamed Label"},
        partial=True,
    )["external_connection"]

    assert patched["connection_id"] == "connection-a"
    assert patched["label"] == "Renamed Label"
    assert get_external_connection("connection-b")["label"] == "Shared Label"

    delete_custom_external_connection("connection-a")

    assert get_external_connection("connection-a") is None
    assert get_external_connection("connection-b") is not None


def test_external_connection_label_rename_keeps_connection_identity(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    created = create_custom_external_connection(
        {
            "system_id": "display-system",
            "label": "Connection A",
            "connection_type": "external_management",
            "runtime_type": "provider-a",
        }
    )["external_connection"]
    renamed = upsert_custom_external_connection(
        created["connection_id"],
        {"label": "Connection Renamed"},
        partial=True,
    )["external_connection"]

    assert renamed["connection_id"] == created["connection_id"]
    assert renamed["system_id"] == "display-system"
    assert renamed["label"] == "Connection Renamed"
    assert get_external_connection(created["connection_id"])["label"] == "Connection Renamed"
    assert get_external_connection("connection-renamed") is None


def test_external_network_connections_do_not_collapse_on_provider_label_or_system_id(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    for connection_id in ("connection-a", "connection-b"):
        upsert_external_connection_record(
            {
                "connection_id": connection_id,
                "system_id": "shared-system",
                "label": "Shared Label",
                "connection_type": "external_network_source",
                "runtime_type": "provider-a",
                "integration_mode": "file_read",
                "refresh_mode": "manual",
                "collector_config": {
                    "path": f"/var/lib/fwrouter-v2/external-collectors/{connection_id}.json"
                },
            }
        )

    connections = list_external_connections()
    shared = [item for item in connections if item["system_id"] == "shared-system"]
    assert [item["connection_id"] for item in shared] == ["connection-a", "connection-b"]
    assert {item["runtime_type"] for item in shared} == {"provider-a"}
    assert {item["label"] for item in shared} == {"Shared Label"}

    upsert_custom_external_connection("connection-b", {"label": "Connection B"}, partial=True)
    delete_custom_external_connection("connection-a")

    assert get_external_connection("connection-a") is None
    assert get_external_connection("connection-b")["label"] == "Connection B"


def test_external_connection_visibility_uses_connection_id_with_duplicate_system_id(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    for connection_id in ("connection-a", "connection-b"):
        upsert_external_connection_record(
            {
                "connection_id": connection_id,
                "system_id": "shared-system",
                "label": f"Connection {connection_id[-1].upper()}",
                "connection_type": "external_network_source",
                "runtime_type": "provider-a",
            }
        )

    settings = save_ui_display_settings(
        {
            "system_visibility": {
                "connection-a": False,
                "connection-b": True,
                "shared-system": False,
            }
        }
    )
    systems = {
        item["connection_id"]: item
        for item in get_ui_settings_workspace()["display_systems"]
        if item.get("custom")
    }

    assert settings["system_visibility"]["connection-a"] is False
    assert settings["system_visibility"]["connection-b"] is True
    assert systems["connection-a"]["visible"] is False
    assert systems["connection-b"]["visible"] is True


def test_external_connection_operations_reject_duplicate_system_id_identity(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    for connection_id in ("connection-a", "connection-b"):
        upsert_external_connection_record(
            {
                "connection_id": connection_id,
                "system_id": "shared-system",
                "label": f"Connection {connection_id[-1].upper()}",
                "connection_type": "external_network_source",
                "runtime_type": "provider-a",
                "integration_mode": "file_read",
                "refresh_mode": "manual",
                "collector_config": {
                    "path": f"/var/lib/fwrouter-v2/external-collectors/{connection_id}.json"
                },
            }
        )

    assert get_external_connection("shared-system") is None
    assert external_connection_contract("shared-system") is None

    client = TestClient(create_app(enable_startup_tasks=False))
    contract_response = client.get("/api/v2/ui/external-connections/shared-system/contract")
    collect_response = client.post(
        "/api/v2/ui/external-connections/shared-system/collect",
        json={"dry_run": True},
    )
    delete_response = client.delete("/api/v2/ui/external-connections/shared-system")

    assert contract_response.json()["ok"] is False
    assert contract_response.json()["error"]["code"] == "EXTERNAL_CONNECTION_NOT_FOUND"
    assert collect_response.json()["ok"] is False
    assert collect_response.json()["error"]["code"] == "EXTERNAL_CONNECTION_NOT_FOUND"
    assert delete_response.json()["ok"] is False
    assert delete_response.json()["error"]["code"] == "EXTERNAL_CONNECTION_NOT_FOUND"

    mark_external_connection_seen("shared-system", details={"event": "ignored"})
    try:
        upsert_external_connection_generated_state("shared-system", {"artifact": "wrong"})
    except ExternalConnectionValidationError as exc:
        assert exc.code == "EXTERNAL_CONNECTION_NOT_FOUND"
    else:  # pragma: no cover - defensive
        raise AssertionError("generated-state update must require connection_id")

    assert get_external_connection("connection-a")["last_seen_at"] is None
    assert get_external_connection("connection-b")["last_seen_at"] is None
    assert get_external_connection_generated_state("connection-a") is not None
    assert get_external_connection_generated_state("connection-b") is not None


def test_current_schema_allows_duplicate_external_system_id_without_migration(
    monkeypatch, tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    first = initialize_database()
    assert first["ok"] is True

    original = {
        "connection_id": "connection-a",
        "system_id": "shared-system",
        "label": "Connection A",
        "connection_type": "external_management",
        "runtime_type": "provider-a",
    }
    duplicate = {
        "connection_id": "connection-b",
        "system_id": "shared-system",
        "label": "Connection B",
        "connection_type": "external_management",
        "runtime_type": "provider-a",
    }
    upsert_external_connection_record(original)
    upsert_external_connection_generated_state(
        "connection-a", {"artifact": "preserved-generated-state"},
    )

    second = initialize_database()
    assert second["ok"] is True
    upsert_external_connection_record(duplicate)

    shared = [item for item in list_external_connections() if item["system_id"] == "shared-system"]
    assert [item["connection_id"] for item in shared] == ["connection-a", "connection-b"]
    assert get_external_connection_generated_state("connection-a")["artifact"] == (
        "preserved-generated-state"
    )
    with db_session() as connection:
        version = connection.execute(
            "SELECT value FROM schema_meta WHERE key='schema_version'",
        ).fetchone()["value"]
        table_sql = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='external_connections'",
        ).fetchone()["sql"].lower()
    assert version == "27"
    assert "system_id text not null unique" not in table_sql


def test_external_connection_cannot_be_patched_by_compat_system_id(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    upsert_external_connection_record(
        {
            "connection_id": "connection-a",
            "system_id": "compat-connection-a",
            "label": "Connection A",
            "connection_type": "external_network_source",
            "runtime_type": "provider-a",
        }
    )

    try:
        upsert_custom_external_connection(
            "compat-connection-a",
            {"label": "Connection A Updated"},
            partial=True,
        )
    except ExternalConnectionValidationError as exc:
        assert exc.code == "EXTERNAL_CONNECTION_NOT_FOUND"
        assert exc.field_errors["connection_id"] == "not_found"
    else:  # pragma: no cover - defensive
        raise AssertionError("external connection update must require connection_id")

    assert get_external_connection("connection-a")["label"] == "Connection A"
    assert get_external_connection("compat-connection-a") is None


def test_external_connections_survive_settings_save_restart_logs_and_cache_cleanup(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    records = [
        {
            "connection_id": "connection-management",
            "system_id": "connection-management",
            "label": "Connection Management",
            "connection_type": "external_management",
            "integration_mode": "api_push",
            "refresh_mode": "on_change",
        },
        {
            "connection_id": "connection-network",
            "system_id": "connection-network",
            "label": "Connection Network",
            "connection_type": "external_network_source",
            "runtime_type": "provider-a",
            "integration_mode": "file_read",
            "refresh_mode": "manual",
            "collector_config": {"path": "/var/lib/fwrouter-v2/external-collectors/connection-network.json"},
        },
        {
            "connection_id": "connection-vpn",
            "system_id": "connection-vpn",
            "label": "Connection VPN",
            "connection_type": "external_vpn_module",
            "runtime_type": "provider-b",
            "replacement_target": "mihomo",
            "integration_mode": "api_push",
            "refresh_mode": "on_change",
            "endpoints": {
                "tcp_redir_port": "16080",
                "udp_tproxy_port": "16081",
            },
        },
    ]
    for record in records:
        upsert_external_connection_record(record)

    write_operational_log(
        event_type="external_action",
        message="External client action.",
        details={
            "management_attribution": {
                "source_type": "external_client",
                "client_name": "log-only-client",
                "action": "switch",
            }
        },
    )
    workspace = get_ui_settings_workspace()
    systems = {item["system_id"]: item for item in workspace["display_systems"]}
    assert "external-management-log-only-client" in systems
    assert get_external_connection("external-management-log-only-client") is None

    saved = save_ui_display_settings(
        {
            "system_visibility": {
                "connection-management": True,
                "connection-network": True,
                "connection-vpn": True,
                "external-management-log-only-client": True,
            },
            "custom_external_systems": [
                {
                    "connection_id": "connection-from-settings",
                    "system_id": "connection-from-settings",
                    "label": "Connection From Settings",
                    "connection_type": "external_management",
                }
            ],
        }
    )

    assert {item["connection_id"] for item in saved["custom_external_systems"]} == {
        "connection-management",
        "connection-network",
        "connection-vpn",
    }
    assert get_external_connection("connection-from-settings") is None
    with db_session() as connection:
        raw = connection.execute(
            "SELECT value_json FROM settings WHERE key = 'ui.admin_client_display.v1'"
        ).fetchone()
        stored_settings = json.loads(raw["value_json"])
        connection.execute("DELETE FROM operational_logs")
    assert "custom_external_systems" not in stored_settings

    clear_live_probe_cache()
    initialize_database()
    for record in records:
        restored = get_external_connection(record["connection_id"])
        assert restored is not None
        assert restored["label"] == record["label"]
        assert restored["connection_id"] == record["connection_id"]
        assert get_external_connection_generated_state(record["connection_id"]) is not None
    assert get_external_connection("external-management-log-only-client") is None
    assert get_external_connection("connection-from-settings") is None


def test_external_connection_generated_state_is_updated_and_cleaned(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    upsert_external_connection_record(
        {
            "connection_id": "connection-a",
            "system_id": "connection-a",
            "label": "Connection A",
            "connection_type": "external_network_source",
            "runtime_type": "provider-a",
        }
    )
    generated = upsert_external_connection_generated_state(
        "connection-a",
        {"artifact": "collector-contract", "version": 1},
    )
    assert generated["artifact"] == "collector-contract"
    assert generated["connection_id"] == "connection-a"

    delete_custom_external_connection("connection-a")

    assert get_external_connection("connection-a") is None
    assert get_external_connection_generated_state("connection-a") is None


def test_external_connection_delete_cleans_only_own_runtime_artifacts(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    clear_live_probe_cache()

    for connection_id in ("connection-a", "connection-b"):
        upsert_external_connection_record(
            {
                "connection_id": connection_id,
                "system_id": connection_id,
                "label": connection_id,
                "connection_type": "external_network_source",
                "runtime_type": "provider-a",
                "integration_mode": "http_poll",
                "refresh_mode": "interval",
                "collector_config": {
                    "url": "",
                    "interval_seconds": 60,
                },
            }
        )

    run_due_external_collectors_once(now=100.0)
    assert external_connection_collector_last_run("connection-a") == 100.0
    assert external_connection_collector_last_run("connection-b") == 100.0

    cache_calls: list[str] = []

    def _load_a() -> str:
        cache_calls.append("connection-a")
        return "cached-a"

    def _load_b() -> str:
        cache_calls.append("connection-b")
        return "cached-b"

    assert get_live_probe_cache(
        "external_ingress.runtime.provider-a.connection-a",
        ttl_seconds=30,
        loader=_load_a,
    ) == "cached-a"
    assert get_live_probe_cache(
        "external_ingress.runtime.provider-a.connection-b",
        ttl_seconds=30,
        loader=_load_b,
    ) == "cached-b"

    delete_custom_external_connection("connection-a")

    assert get_external_connection("connection-a") is None
    assert get_external_connection_generated_state("connection-a") is None
    assert external_connection_collector_last_run("connection-a") is None
    assert external_connection_collector_last_run("connection-b") == 100.0
    assert get_external_connection("connection-b") is not None
    assert get_external_connection_generated_state("connection-b") is not None
    assert get_live_probe_cache(
        "external_ingress.runtime.provider-a.connection-b",
        ttl_seconds=30,
        loader=_load_b,
    ) == "cached-b"
    assert cache_calls == ["connection-a", "connection-b"]


def test_external_connection_generated_state_regeneration_is_idempotent(monkeypatch, tmp_path: Path) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    payload = {
        "connection_id": "connection-a",
        "system_id": "connection-a",
        "label": "Connection A",
        "connection_type": "external_network_source",
        "runtime_type": "provider-a",
        "integration_mode": "file_read",
        "refresh_mode": "manual",
        "collector_config": {"path": "/var/lib/fwrouter-v2/external-collectors/connection-a.json"},
    }
    upsert_external_connection_record(payload)
    initial = get_external_connection_generated_state("connection-a")
    upsert_external_connection_record(payload)
    regenerated = get_external_connection_generated_state("connection-a")

    assert initial is not None
    assert regenerated is not None
    assert {
        key: value
        for key, value in initial.items()
        if key != "updated_at"
    } == {
        key: value
        for key, value in regenerated.items()
        if key != "updated_at"
    }

    upsert_external_connection_record({**payload, "refresh_mode": "interval"})
    updated = get_external_connection_generated_state("connection-a")

    assert updated["connection_id"] == "connection-a"
    assert updated["refresh_mode"] == "interval"
    initialize_database()
    assert get_external_connection_generated_state("connection-a")["refresh_mode"] == "interval"


def test_xray_subscription_profiles_are_grouped_by_client(monkeypatch, tmp_path: Path, isolated_host_observations) -> None:
    from fwrouter_api.services.subject_groups import subscription_group_id
    from fwrouter_api.services.subscription_profiles import _subscription_email

    group_id = subscription_group_id("nina")
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    current_month = _month_key()

    with db_session() as connection:
        connection.execute(
            """
            INSERT INTO subjects (
                subject_id, subject_type, subject_role, implementation_kind, stable_key, display_name, alias,
                desired_mode, runtime_state, is_active, last_seen_at
            ) VALUES
                ('xray:sub-nina-de', 'explicit_external_client', 'vless_client', 'xray', 'xray:sub-nina-de', 'Nina / Nina / Germany', NULL, 'enabled', 'running', 0, '2026-06-01T08:00:00Z'),
                ('xray:sub-nina-nl', 'explicit_external_client', 'vless_client', 'xray', 'xray:sub-nina-nl', 'Nina / Nina / Netherlands', NULL, 'vpn', 'running', 0, '2026-06-01T09:00:00Z'),
                ('xray:sub-alex-de', 'explicit_external_client', 'vless_client', 'xray', 'xray:sub-alex-de', 'Alex / Alex / Germany', NULL, 'enabled', 'running', 0, NULL)
            """
        )
        connection.executemany(
            "UPDATE subjects SET metadata_json = json(?) WHERE subject_id = ?",
            [
                (json.dumps({"provider": "xray", "detail": {"client_id": "nina-de", "client_uuid": "nina-de", "email": _subscription_email("nina", "de"), "enabled": True}}, ensure_ascii=False, sort_keys=True), "xray:sub-nina-de"),
                (json.dumps({"provider": "xray", "detail": {"client_id": "nina-nl", "client_uuid": "nina-nl", "email": _subscription_email("nina", "nl"), "enabled": True}}, ensure_ascii=False, sort_keys=True), "xray:sub-nina-nl"),
                (json.dumps({"provider": "xray", "detail": {"client_id": "alex-de", "client_uuid": "alex-de", "email": _subscription_email("alex", "de"), "enabled": True}}, ensure_ascii=False, sort_keys=True), "xray:sub-alex-de"),
            ],
        )
        connection.execute(
            """
            INSERT INTO subscription_accounts (account_id, slug, display_name, enabled)
            VALUES (2, 'nina', 'Nina', 1)
            """
        )
        connection.execute(
            """
            INSERT INTO subscription_clients (
                client_id, account_id, token, app_type, enabled, display_name, last_seen_at, last_user_agent
            )
            VALUES (2, 2, 'nina', 'auto', 1, 'Nina', CURRENT_TIMESTAMP, 'TestAgent')
            """
        )
        connection.execute(
            """
            INSERT INTO traffic_monthly (
                subject_id, period_month, direct_rx_bytes, direct_tx_bytes, vpn_rx_bytes, vpn_tx_bytes
            ) VALUES
                ('xray:sub-nina-de', ?, 0, 0, 100, 200),
                ('xray:sub-nina-nl', ?, 0, 0, 300, 400)
            """,
            (current_month, current_month),
        )

    clients = list_ui_clients()
    vless_clients = [
        item
        for item in clients
        if item["kind"] == "vless_client" and item["implementation_kind"] == "xray"
    ]
    active_xray_clients = [item for item in vless_clients if item["is_active"]]

    assert len(active_xray_clients) == 1
    grouped = active_xray_clients[0]
    assert grouped["subject_id"] == group_id
    assert grouped["subject_ids"] == ["xray:sub-nina-nl", "xray:sub-nina-de"]
    assert grouped["member_count"] == 2
    assert grouped["display_name"] == "Nina"
    assert grouped["is_internal"] is False
    assert grouped["is_active"] is True
    assert grouped["can_delete"] is True
    assert grouped["activity_reason"] == "profile_seen_24h"
    assert grouped["traffic_month"]["vpn_rx_bytes"] == 400
    assert grouped["traffic_month"]["vpn_tx_bytes"] == 600
    assert grouped["traffic_month_bytes"] == 1000
    assert grouped["applied_mode"] == "VPN" and grouped["recorded_applied_mode"] is None
    assert grouped["apply_state"] == "clean"
    client = TestClient(create_app(enable_startup_tasks=False))
    for state, expected in (("pending", "pending"), ("applying", "pending"), ("failed", "failed")):
        with db_session() as connection:
            connection.execute("UPDATE subjects SET apply_state = ? WHERE subject_id = 'xray:sub-nina-nl'", (state,))
        response = client.get("/api/v2/ui/clients")
        assert response.status_code == 200 and response.json()["ok"]
        item = next(row for row in response.json()["data"]["clients"] if row["subject_id"] == grouped["subject_id"])
        assert item["apply_state"] == expected
        assert item["applied_mode"] == "VPN" and item["recorded_applied_mode"] is None
    with db_session() as connection:
        connection.execute("UPDATE subjects SET apply_state = 'clean' WHERE subject_id = 'xray:sub-nina-nl'")

    panel_ids = {item["subject_id"] for item in filter_ui_clients(clients)}
    assert group_id in panel_ids

    inventory = list_ui_settings_inventory(role="vless_client", query="", limit=50)
    assert [item["subject_id"] for item in inventory] == [group_id]
    assert inventory[0]["delete_ref"] == "subscription-account:2"
    assert inventory[0]["desired_mode"] == "VPN"
    assert inventory[0]["desired_mode_mixed"] is False
    assert inventory[0]["mode_support_state"] == "supported"

    from fwrouter_api.services.ui_state_inventory import read_ui_settings_inventory_snapshot

    # Limit 2 examines four raw rows. Three rows below the raw cap group to
    # one public profile. An additional excluded row can hide truncation.
    def bounded_inventory():
        return read_ui_settings_inventory_snapshot(
            role="vless_client", limit=2, live_observations=False,
        )

    initial = bounded_inventory()
    assert initial.complete and len(initial.items) == 1
    with db_session() as connection:
        connection.execute("""
            INSERT INTO subjects (subject_id, subject_type, subject_role, implementation_kind,
                                  stable_key, desired_mode, last_seen_at, metadata_json)
            VALUES ('xray:excluded-service', 'explicit_external_client', 'vless_client', 'xray',
                    'xray:excluded-service', 'enabled', '2099-01-01T00:00:00Z',
                    '{"detail":{"email":"vpn-auto-fixture@example.test"}}')
        """)
    bounded = bounded_inventory()
    assert not bounded.complete and bounded.items == initial.items
    # An unrelated role that does not read Xray keeps its own scope.
    unrelated = read_ui_settings_inventory_snapshot(role="lan_client", limit=2, live_observations=False)
    assert unrelated.complete and unrelated.items == []

    # A missing direction from one subscription member must not hide a known
    # zero in another direction, raise int(None), or synthesize a group total.
    maps = ({"xray:sub-nina-de": 42}, {}, {
        "_traffic_source_meta": {"traffic_external": True, "traffic_state": "available"},
        "xray:sub-nina-de": {"vpn_rx_bytes": None, "vpn_tx_bytes": 0},
        "xray:sub-nina-nl": {"vpn_rx_bytes": 5, "vpn_tx_bytes": 0},
    })
    monkeypatch.setattr("fwrouter_api.services.ui_state_clients._traffic_maps", lambda: maps)
    monkeypatch.setattr("fwrouter_api.services.ui_state_inventory._traffic_maps", lambda: maps)
    for result in (list_ui_clients(), list_ui_settings_inventory(role="vless_client")):
        group = next(row for row in result if row["subject_id"] == group_id)
        assert group["traffic_month"]["vpn_rx_bytes"] is None
        assert group["traffic_month"]["vpn_tx_bytes"] == 0
        assert group["traffic_total_bytes"] is None and group["traffic_month_bytes"] is None


def test_disabled_xray_subscription_profile_remains_visible_with_separate_runtime_state(
    monkeypatch,
    tmp_path: Path,
    isolated_host_observations,
) -> None:
    from fwrouter_api.services.subscription_profiles import _subscription_email

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    profile_email = _subscription_email("codex-smoke", "server-de")

    with db_session() as connection:
        connection.execute(
            """
            INSERT INTO subjects (
                subject_id, subject_type, subject_role, implementation_kind, stable_key, display_name,
                desired_mode, runtime_state, is_active, last_seen_at
            ) VALUES (
                'xray:sub-codex-de', 'explicit_external_client', 'vless_client', 'xray', 'xray:sub-codex-de',
                'Codex Smoke / Codex Smoke / Germany', 'enabled', 'running', 1, '2026-06-01T08:00:00Z'
            ), (
                'xray:codex-smoke', 'explicit_external_client', 'vless_client', 'xray', 'xray:codex-smoke',
                'Codex Smoke', 'enabled', 'running', 0, '2026-06-01T08:00:00Z'
            )
            """
        )
        connection.executemany(
            "UPDATE subjects SET metadata_json = json(?) WHERE subject_id = ?",
            [
                (
                    json.dumps(
                        {
                            "provider": "xray",
                            "detail": {
                                "client_id": "codex-de",
                                "client_uuid": "codex-de",
                                "email": profile_email,
                                "enabled": True,
                            },
                        },
                        ensure_ascii=False,
                        sort_keys=True,
                    ),
                    "xray:sub-codex-de",
                ),
                (
                    json.dumps(
                        {
                            "provider": "xray",
                            "detail": {
                                "client_id": "codex-smoke",
                                "client_uuid": "codex-smoke",
                                "email": "codex-smoke",
                                "enabled": True,
                            },
                        },
                        ensure_ascii=False,
                        sort_keys=True,
                    ),
                    "xray:codex-smoke",
                ),
            ],
        )
        connection.execute(
            """
            INSERT INTO subscription_accounts (account_id, slug, display_name, enabled)
            VALUES (3, 'codex-smoke', 'Codex Smoke', 0)
            """
        )
        connection.execute(
            """
            INSERT INTO subscription_clients (
                client_id, account_id, token, app_type, enabled, display_name, last_seen_at, last_user_agent
            )
            VALUES (3, 3, 'codex-smoke', 'auto', 0, 'Codex Smoke', CURRENT_TIMESTAMP, 'TestAgent')
            """
        )

    clients = [
        item
        for item in list_ui_clients()
        if item["kind"] == "vless_client" and item.get("aggregate_kind") == "xray_subscription"
    ]
    inventory = list_ui_settings_inventory(
        role="vless_client",
        query="",
        limit=50,
        include_inactive=True,
    )

    assert len(clients) == 1
    assert clients[0]["subject_id"].startswith("xray-subscription:sub-")
    assert clients[0]["subscription_client"]["enabled"] is False
    matching = [item for item in inventory if item["subject_id"] == clients[0]["subject_id"]]
    assert len(matching) == 1
    assert matching[0]["enabled"] is False
    assert matching[0]["subscription_enabled"] is False
    assert matching[0]["subscription_url"] is None
    assert matching[0]["delete_ref"] == "subscription-account:3"
    assert "runtime_enabled" not in matching[0]
    assert matching[0]["runtime_present"] is True
    inventory_item = next(item for item in inventory if item["subject_id"] == clients[0]["subject_id"])
    assert inventory_item["desired_mode"] == "DISABLED"
    assert inventory_item["apply_state"] == "pending"
    assert inventory_item["applied_mode"] == "VPN"
    assert inventory_item["recorded_applied_mode"] is None

    # Even all members of this limited projection reporting VPN cannot prove
    # a group-wide apply. Preserve the legacy field independently.
    with db_session() as connection:
        connection.execute("UPDATE subjects SET applied_mode='vpn' WHERE subject_id='xray:sub-codex-de'")
    recorded_group = next(
        item for item in list_ui_settings_inventory(role="vless_client", include_inactive=True, live_observations=False)
        if item["subject_id"] == inventory_item["subject_id"]
    )
    assert recorded_group["subject_ids"] == ["xray:sub-codex-de"]
    assert recorded_group["applied_mode"] == "VPN"
    assert recorded_group["recorded_applied_mode"] is None


def test_opaque_xray_subscription_profile_nodes_are_hidden(monkeypatch, tmp_path: Path, isolated_host_observations) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    with db_session() as connection:
        connection.execute(
            """
            INSERT INTO subjects (
                subject_id, subject_type, subject_role, implementation_kind, stable_key, display_name, alias,
                desired_mode, runtime_state, is_active
            ) VALUES
                ('xray:sub-opaque-server', 'explicit_external_client', 'vless_client', 'xray', 'xray:sub-opaque-server', 'sub-token-server', NULL, 'enabled', 'active', 1)
            """
        )
        connection.execute(
            """
            UPDATE subjects
            SET metadata_json = json(?)
            WHERE subject_id = 'xray:sub-opaque-server'
            """,
            (
                json.dumps(
                    {"provider": "xray", "detail": {"client_id": "opaque", "client_uuid": "opaque", "email": "sub-token-server@fwrouter.local", "enabled": True}},
                    ensure_ascii=False,
                    sort_keys=True,
                ),
            ),
        )

    clients = list_ui_clients()
    inventory = list_ui_settings_inventory(role="vless_client", query="", limit=50)

    assert all("sub-token-server" not in str(item) for item in clients)
    assert all("sub-token-server" not in str(item) for item in inventory)


def test_xray_subscription_group_mode_route_expands_subject_ids(monkeypatch, tmp_path: Path) -> None:
    from fwrouter_api.services.subject_groups import subscription_group_id
    from fwrouter_api.services.subscription_profiles import _subscription_email

    group_id = subscription_group_id("nina")
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    with db_session() as connection:
        connection.execute(
            """
            INSERT INTO subjects (
                subject_id, subject_type, subject_role, implementation_kind, stable_key, display_name, alias,
                desired_mode, runtime_state, is_active
            ) VALUES
                ('xray:sub-nina-de', 'explicit_external_client', 'vless_client', 'xray', 'xray:sub-nina-de', 'Nina / Nina / Germany', NULL, 'enabled', 'running', 1),
                ('xray:sub-nina-nl', 'explicit_external_client', 'vless_client', 'xray', 'xray:sub-nina-nl', 'Nina / Nina / Netherlands', NULL, 'enabled', 'running', 1)
            """
        )
        connection.executemany(
            "UPDATE subjects SET metadata_json = json(?) WHERE subject_id = ?",
            [
                (json.dumps({"provider": "xray", "detail": {"client_id": "nina-de", "client_uuid": "nina-de", "email": _subscription_email("nina", "de"), "enabled": True}}, ensure_ascii=False, sort_keys=True), "xray:sub-nina-de"),
                (json.dumps({"provider": "xray", "detail": {"client_id": "nina-nl", "client_uuid": "nina-nl", "email": _subscription_email("nina", "nl"), "enabled": True}}, ensure_ascii=False, sort_keys=True), "xray:sub-nina-nl"),
            ],
        )

    captured: dict[str, object] = {}

    def fake_submit_apply_mutation(**kwargs):
        captured.update(kwargs)
        return {"job_id": "job-1", "status": "queued", "result_json": None}

    monkeypatch.setattr("fwrouter_api.routes.subjects.submit_apply_mutation", fake_submit_apply_mutation)

    response = set_subject_mode_endpoint(
        group_id,
        SetSubjectModeRequest(mode="vpn", actor_scope="admin", requested_by="pytest", run_now=False),
    )

    assert response.ok is True
    assert captured["intent"] == "set_subject_admin_mode"
    payload = captured["payload"]
    assert payload["subject_id"] == group_id
    assert set(payload["subject_ids"]) == {"xray:sub-nina-nl", "xray:sub-nina-de"}
    assert payload["mode"] == "vpn"


def test_subscription_display_name_different_from_token_stays_in_inventory(monkeypatch, tmp_path: Path, isolated_host_observations) -> None:
    from fwrouter_api.services.subscription_profiles import _subscription_email

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    token = "link-nikita"
    email = _subscription_email(token, "server-one")
    with db_session() as connection:
        connection.execute(
            "INSERT INTO subscription_accounts (account_id, slug, display_name, enabled) VALUES (71, 'nikita', 'Nikita', 1)"
        )
        connection.execute(
            "INSERT INTO subscription_clients (client_id, account_id, token, app_type, enabled, display_name) VALUES (71, 71, ?, 'auto', 1, 'NikitaPlus')",
            (token,),
        )
        connection.execute(
            """INSERT INTO subjects (subject_id, subject_type, subject_role, implementation_kind,
                stable_key, display_name, alias, desired_mode, runtime_state, is_active, metadata_json)
                VALUES ('xray:nikita', 'explicit_external_client', 'vless_client', 'xray',
                'xray:nikita', 'Nikita / NikitaPlus / Server One', 'Nikita / NikitaPlus / Server One',
                'enabled', 'running', 1, ?)""",
            (json.dumps({"provider": "xray", "detail": {"client_id": "nikita", "client_uuid": "nikita", "email": email, "enabled": True}}),),
        )

    clear_live_probe_cache()
    items = list_ui_settings_inventory(role="vless_client", query="", limit=50)
    matching = [item for item in items if item["display_name"] == "NikitaPlus"]
    assert len(matching) == 1, [(item["subject_id"], item["display_name"]) for item in items]
    assert matching[0]["subject_id"].startswith("xray-subscription:sub-")
    assert token not in matching[0]["subject_id"]
    assert matching[0]["subscription_url"] == f"/s/{token}"
    assert matching[0]["subscription_enabled"] is True
    assert "runtime_enabled" not in matching[0]
    from fwrouter_api.services.subject_groups import resolve_xray_subscription_group_subject_ids
    assert resolve_xray_subscription_group_subject_ids(matching[0]["subject_id"]) == ["xray:nikita"]
    assert resolve_xray_subscription_group_subject_ids("xray-subscription:nikitaplus") == []

    second_token = "other-link"
    with db_session() as connection:
        connection.execute(
            "INSERT INTO subscription_clients (client_id, account_id, token, app_type, enabled, display_name) VALUES (72, 71, ?, 'auto', 1, 'NikitaPlus')",
            (second_token,),
        )
        connection.execute(
            """INSERT INTO subjects (subject_id, subject_type, subject_role, implementation_kind,
                stable_key, display_name, alias, desired_mode, runtime_state, is_active, metadata_json)
                VALUES ('xray:nikita-other', 'explicit_external_client', 'vless_client', 'xray',
                'xray:nikita-other', 'Nikita / NikitaPlus / Other', 'Nikita / NikitaPlus / Other',
                'enabled', 'running', 1, ?)""",
            (json.dumps({"provider": "xray", "detail": {"client_id": "nikita-other", "client_uuid": "nikita-other", "email": _subscription_email(second_token, "server-two"), "enabled": True}}),),
        )
    clear_live_probe_cache()
    matching = [item for item in list_ui_settings_inventory(role="vless_client", limit=50) if item["display_name"] == "NikitaPlus"]
    assert len(matching) == 2
    assert len({item["subject_id"] for item in matching}) == 2
    assert {item["subscription_url"] for item in matching} == {f"/s/{token}", f"/s/{second_token}"}
    assert resolve_xray_subscription_group_subject_ids("xray-subscription:nikitaplus") == []
    for item in matching:
        expected = "xray:nikita" if item["subscription_url"] == f"/s/{token}" else "xray:nikita-other"
        assert resolve_xray_subscription_group_subject_ids(item["subject_id"]) == [expected]


def test_list_ui_clients_reuses_cached_traffic_and_effective_state(monkeypatch, tmp_path: Path, isolated_host_observations, mesh_ingress) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_ui_clients()
    traffic_calls: list[int] = []
    effective_calls: list[int] = []

    original_effective = "fwrouter_api.services.ui_state_common.list_subjects_with_effective_state"

    def _traffic_maps():
        traffic_calls.append(1)
        return (
            {"lan:aa-bb": 3000},
            {"lan:aa-bb": 3000},
            {"lan:aa-bb": {"direct_rx_bytes": 1000, "direct_tx_bytes": 2000, "vpn_rx_bytes": 0, "vpn_tx_bytes": 0}},
        )

    def _effective(*, include_deleted=False, limit=1000):
        effective_calls.append(1)
        return [
            {"subject_id": "lan:aa-bb", "effective_state": {"effective_mode": "direct", "mode_source": "global"}},
        ]

    monkeypatch.setattr("fwrouter_api.services.ui_state_common._load_traffic_maps", _traffic_maps)
    monkeypatch.setattr(original_effective, _effective)

    first = list_ui_clients()
    second = list_ui_clients()

    assert first
    assert second
    assert len(traffic_calls) == 1
    assert len(effective_calls) == 1


def test_external_connection_patch_checks_instance_under_write_lock(monkeypatch, tmp_path):
    import pytest
    from fwrouter_api.services import external_connections_registry as registry
    from fwrouter_api.services import ui_display_settings_external as ui

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    config = {
        "connection_id": "shared-a", "label": "Initial", "connection_type": "external_network_source",
        "runtime_type": "provider-a",
    }
    registry.upsert_external_connection_record(config)
    assert ui.external_connection_contract("shared.a") is None
    with pytest.raises(ExternalConnectionValidationError):
        ui.delete_custom_external_connection("shared.a")
    normalize = ui._normalize_external_connection_input

    def concurrent_write(*args, **kwargs):
        item = normalize(*args, **kwargs)
        if remove:
            assert registry.delete_external_connection_record("shared-a")
        else:
            registry.upsert_external_connection_record({**config, "label": "New label"})
        return item

    monkeypatch.setattr(ui, "_normalize_external_connection_input", concurrent_write)
    for remove in (False, True):
        with pytest.raises(ExternalConnectionValidationError) as error:
            ui.upsert_custom_external_connection("shared-a", {"address": "new.invalid"}, partial=True)
        assert error.value.code == "EXTERNAL_CONNECTION_CHANGED"
        saved = registry.get_external_connection("shared-a")
        if remove:
            assert saved is None
        else:
            assert saved["label"] == "New label" and not saved["address"]
