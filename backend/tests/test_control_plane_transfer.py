from __future__ import annotations
from _test_support import (
    configure_test_state_dir as _configure_env,
    maintenance_import_test_client as _maintenance_client,
)
from fwrouter_api.db.connection import initialize_database


import json
from pathlib import Path

from fastapi.testclient import TestClient

import fwrouter_api.adapters.subscription as subscription_adapter_module
from fwrouter_api.adapters.subscription import (
    SubscriptionRefreshResult,
    SubscriptionRefreshStatus,
    SubscriptionServer,
)
from fwrouter_api.db.connection import db_session
from fwrouter_api.main import create_app
from fwrouter_api.services.rules import get_manual_rules_texts, save_manual_draft
from fwrouter_api.services.subscription import (
    _source_id,
    get_subscription_state,
    refresh_subscription_inventory,
    save_subscription_url,
)
from fwrouter_api.services.control_plane_transfer import export_control_plane_snapshot




def _client() -> TestClient:
    return TestClient(create_app(enable_startup_tasks=False))


def _seed_server(server_id: str) -> None:
    with db_session() as connection:
        connection.execute(
            """
            INSERT INTO servers (
                server_id,
                server_name,
                provider_name,
                inventory_state,
                raw_json
            )
            VALUES (?, ?, 'provider', 'active', '{}')
            """,
            (server_id, server_id),
        )
        connection.execute(
            """
            INSERT INTO server_preferences (
                server_id,
                vpn_auto,
                global_list
            )
            VALUES (?, 1, 1)
            """,
            (server_id,),
        )
        connection.execute(
            "INSERT OR IGNORE INTO server_ping_state (server_id, status) VALUES (?, 'success')",
            (server_id,),
        )


def _seed_subject(subject_id: str, *, desired_mode: str = "vpn") -> None:
    with db_session() as connection:
        connection.execute(
            """
            INSERT INTO subjects (
                subject_id,
                subject_type,
                stable_key,
                display_name,
                desired_mode,
                applied_mode,
                runtime_state,
                is_active
            )
            VALUES (?, 'lan', ?, ?, ?, ?, 'active', 1)
            """,
            (subject_id, subject_id, subject_id, desired_mode, desired_mode),
        )
        connection.execute(
            """
            INSERT INTO subject_lan (
                subject_id,
                mac_address,
                ip_address,
                hostname,
                dhcp_hostname
            )
            VALUES (?, 'aa:bb:cc:dd:ee:ff', '192.168.77.9', ?, 'pytest')
            """,
            (subject_id, subject_id),
        )


def _seed_routing() -> None:
    with db_session() as connection:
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
                active_auto_server_id,
                apply_state
            )
            VALUES (1, 'vpn', 'vpn', 'direct', 'fixed', 'server-1', 'server-1', 'server-1', 'clean')
            ON CONFLICT(id) DO UPDATE SET
                desired_mode = 'vpn',
                applied_mode = 'vpn',
                selective_default = 'direct',
                server_mode = 'fixed',
                desired_fixed_server_id = 'server-1',
                applied_fixed_server_id = 'server-1',
                active_auto_server_id = 'server-1',
                apply_state = 'clean'
            """
        )


class _FakeSubscriptionAdapter:
    def __init__(self, results: dict[str, SubscriptionRefreshResult]) -> None:
        self.results = results
        self.calls: list[str] = []

    def refresh(self, url: str) -> SubscriptionRefreshResult:
        self.calls.append(url)
        return self.results[url]


def _success_refresh_result(*names: str) -> SubscriptionRefreshResult:
    return SubscriptionRefreshResult(
        status=SubscriptionRefreshStatus.SUCCESS,
        servers=[
            SubscriptionServer(
                server_id=name,
                server_name=name,
                provider_name="subscription",
                raw={"name": name, "type": "vless"},
            )
            for name in names
        ],
        message="refresh ok",
        metadata={"servers_count": len(names)},
    )


def test_control_plane_export_redacts_subscription_url_by_default(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    save_subscription_url("https://secret.example/subscription", metadata={"source": "pytest"})

    with _client() as client:
        response = client.get("/api/v2/transfer/control-plane/export")

    assert response.status_code == 200
    payload = response.json()["data"]
    snapshot = payload["snapshot"]
    assert snapshot["state"]["subscription_state"]["url"] is None
    assert snapshot["state"]["subscription_state"]["url_redacted"] is True
    assert "https://secret.example/subscription" not in json.dumps(snapshot["state"]["subscription_state"])
    assert snapshot["state"]["subscription_state"]["metadata"] is None
    assert "subscription_url_redacted" in snapshot["warnings"]
    assert payload["file_path"] is not None

    with _client() as client:
        files_response = client.get("/api/v2/transfer/control-plane/files")

    assert files_response.status_code == 200
    files_payload = files_response.json()["data"]
    assert files_payload["snapshots"]
    assert files_payload["snapshots"][0]["file_path"] == payload["file_path"]


def test_public_snapshot_omits_provider_payloads_and_credential_references(monkeypatch, tmp_path):
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_server("server-1")
    _seed_subject("lan-public")
    client = "xray:private-marker-client"
    with db_session() as connection:
        connection.execute("UPDATE servers SET raw_json = ? WHERE server_id = 'server-1'",
                           (json.dumps({"proxy": {"password": "private-marker-server"}}),))
        connection.execute("UPDATE server_ping_state SET manual_metadata_json = ? WHERE server_id = 'server-1'",
                           (json.dumps({"result": "private-marker-ping"}),))
        connection.execute("UPDATE subject_lan SET source_json = ? WHERE subject_id = 'lan-public'",
                           (json.dumps({"raw": "private-marker-source"}),))
        connection.execute("UPDATE subjects SET metadata_json = ? WHERE subject_id = 'lan-public'",
                           (json.dumps({"detail": {"opaque": "private-marker-metadata"}}),))
        connection.execute(
            """INSERT INTO subjects (subject_id, subject_type, subject_role, implementation_kind,
                   stable_key, desired_mode, metadata_json)
               VALUES (?, 'explicit_external_client', 'vless_client', 'xray', ?, 'enabled', ?)""",
            (client, client, json.dumps({"detail": {"client_uuid": "private-marker-uuid"}})),
        )
        connection.execute("INSERT INTO subject_user_overrides (subject_id) VALUES (?)", (client,))
        connection.execute("INSERT INTO subject_server_overrides (subject_id, selected_server_id) VALUES (?, 'server-1')",
                           (client,))
        connection.execute("INSERT OR REPLACE INTO settings (key, value_json) VALUES ('ui.admin_client_display.v1', ?)",
                           (json.dumps({"show_inactive": True, "hidden_subject_ids": [client]}),))

    public = export_control_plane_snapshot(include_secrets=False, write_file=True)
    full = export_control_plane_snapshot(include_secrets=True, write_file=True)
    assert public["file_path"] != full["file_path"]
    assert "private-marker" not in json.dumps(public)
    assert "private-marker" not in Path(public["file_path"]).read_text()
    from fwrouter_api.services.control_plane_transfer import plan_control_plane_import

    refused = plan_control_plane_import(public["snapshot"])
    assert not refused["ok"]
    assert refused["validation"]["errors"][0]["code"] == "IMPORT_PRIVATE_INVENTORY_REQUIRES_FULL_SNAPSHOT"
    state = public["snapshot"]["state"]
    assert any(row["subject_id"] == "lan-public" for row in state["subjects"])
    assert "private_inventory_and_settings_redacted" in public["snapshot"]["warnings"]
    private_text = Path(full["file_path"]).read_text()
    for field in ("client", "server", "ping", "source", "metadata", "uuid"):
        assert f"private-marker-{field}" in private_text


def test_control_plane_snapshot_validates_virtual_override_contract() -> None:
    from fwrouter_api.services.control_plane_transfer_common import CONTROL_PLANE_SNAPSHOT_VERSION
    from fwrouter_api.services.control_plane_transfer_validation import validate_control_plane_snapshot

    snapshot = {
        "snapshot_version": CONTROL_PLANE_SNAPSHOT_VERSION,
        "state": {
            "subjects": [{
                "subject_id": "xray:test-client",
                "subject_type": "explicit_external_client",
                "stable_key": "xray:test-client",
                "desired_mode": "enabled",
                "runtime_state": "active",
                "first_seen_at": "2026-01-01",
                "created_at": "2026-01-01",
                "implementation_kind": "xray",
            }],
            "servers": [],
            "subject_server_overrides": [{
                "subject_id": "xray:test-client",
                "selected_server_id": None,
                "selected_target_kind": "vpn_auto",
            }],
            "rules": {"content": {}},
        },
    }
    assert validate_control_plane_snapshot(snapshot)["ok"] is True

    snapshot["state"]["subjects"][0]["subject_type"] = "lan"
    assert any(
        error["code"] == "SNAPSHOT_SUBJECT_SERVER_OVERRIDE_VPN_AUTO_INVALID"
        for error in validate_control_plane_snapshot(snapshot)["errors"]
    )
    snapshot["state"]["subjects"][0].update(subject_type="explicit_external_client", implementation_kind="xray")
    snapshot["state"]["subject_server_overrides"][0]["selected_server_id"] = "server-1"
    assert any(
        error["code"] == "SNAPSHOT_SUBJECT_SERVER_OVERRIDE_VPN_AUTO_INVALID"
        for error in validate_control_plane_snapshot(snapshot)["errors"]
    )
    snapshot["state"]["subject_server_overrides"][0].update(
        selected_server_id=None, selected_target_kind="unknown"
    )
    assert any(
        error["code"] == "SNAPSHOT_SUBJECT_SERVER_OVERRIDE_KIND_INVALID"
        for error in validate_control_plane_snapshot(snapshot)["errors"]
    )


def test_control_plane_plan_and_import_from_file(
    monkeypatch,
    tmp_path: Path,
    isolated_host_observations,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_server("server-1")
    _seed_subject("lan-transfer")
    _seed_routing()
    save_manual_draft("DIRECT plan.example\n")

    with _maintenance_client(monkeypatch, tmp_path) as client:
        export_response = client.get(
            "/api/v2/transfer/control-plane/export",
            params={"include_secrets": "false", "write_file": "true"},
        )
        export_payload = export_response.json()["data"]
        snapshot_path = export_payload["file_path"]

        plan_response = client.post(
            "/api/v2/transfer/control-plane/plan",
            json={"file_path": snapshot_path, "normalize_runtime_state": True},
        )

        validate_response = client.post(
            "/api/v2/transfer/control-plane/validate",
            json={"file_path": snapshot_path},
        )

        with db_session() as connection:
            connection.execute("DELETE FROM subject_lan")
            connection.execute("DELETE FROM subjects")

        import_response = client.post(
            "/api/v2/transfer/control-plane/import",
            json={"file_path": snapshot_path, "normalize_runtime_state": True},
        )

    assert plan_response.status_code == 200
    plan_payload = plan_response.json()["data"]
    assert plan_payload["source"]["kind"] == "file"
    assert plan_payload["plan"]["ok"] is True
    assert plan_payload["plan"]["post_import_expectations"]["routing_apply_required"] is True
    assert plan_payload["plan"]["scoped_egress"]["readiness"]["state"] in {"ready", "degraded", "blocked"}

    assert validate_response.status_code == 200
    assert validate_response.json()["data"]["source"]["kind"] == "file"
    assert validate_response.json()["ok"] is True

    assert import_response.status_code == 200
    assert import_response.json()["data"]["source"]["kind"] == "file"
    with db_session() as connection:
        restored_subject = connection.execute(
            "SELECT subject_id, desired_mode, applied_mode FROM subjects WHERE subject_id = ?",
            ("lan-transfer",),
        ).fetchone()
    assert restored_subject is not None
    assert restored_subject["desired_mode"] == "vpn"
    assert restored_subject["applied_mode"] is None


def test_control_plane_snapshot_file_path_must_stay_in_transfer_dir(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    outside_file = tmp_path / "outside-snapshot.json"
    outside_file.write_text("{}", encoding="utf-8")

    with _client() as client:
        response = client.post(
            "/api/v2/transfer/control-plane/plan",
            json={"file_path": str(outside_file), "normalize_runtime_state": True},
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["ok"] is False
    assert payload["error"]["code"] == "CONTROL_PLANE_SNAPSHOT_FILE_PATH_INVALID"


def test_partial_rules_publication_fails_honestly_without_claiming_database_import(
    monkeypatch, tmp_path: Path,
) -> None:
    from fwrouter_api.services import control_plane_import_files as transfer_files

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    rules_files = get_manual_rules_texts()
    rules_files["draft_path"].parent.mkdir(parents=True, exist_ok=True)
    rules_files["active_path"].parent.mkdir(parents=True, exist_ok=True)
    rules_files["draft_path"].write_text("old draft\n", encoding="utf-8")
    rules_files["active_path"].write_text("old active\n", encoding="utf-8")
    with db_session() as connection:
        connection.execute(
            "INSERT INTO settings (key, value_json) VALUES ('pytest.partial_import', ?)",
            (json.dumps("old"),),
        )
    snapshot = export_control_plane_snapshot(include_secrets=False, write_file=False)["snapshot"]
    snapshot["state"]["settings"] = [
        *[row for row in snapshot["state"].get("settings", []) if row.get("key") != "pytest.partial_import"],
        {"key": "pytest.partial_import", "value": "new", "updated_at": None},
    ]
    snapshot["state"]["rules"]["content"].update({
        "manual_draft_text": "new draft\n",
        "manual_active_text": "new active\n",
    })
    original_write = transfer_files.os.fsync
    writes = 0

    def fail_second_rules_write(descriptor: int) -> None:
        nonlocal writes
        writes += 1
        if writes == 2:
            raise OSError("synthetic partial rules publication")
        original_write(descriptor)

    monkeypatch.setattr(transfer_files.os, "fsync", fail_second_rules_write)
    with _maintenance_client(
        monkeypatch, tmp_path, raise_server_exceptions=False,
    ) as client:
        response = client.post(
            "/api/v2/transfer/control-plane/import",
            json={"snapshot": snapshot, "normalize_runtime_state": True},
        )

    assert response.status_code == 500
    assert rules_files["draft_path"].read_text(encoding="utf-8") == "old draft\n"
    assert rules_files["active_path"].read_text(encoding="utf-8") == "old active\n"
    with db_session() as connection:
        value = connection.execute(
            "SELECT value_json FROM settings WHERE key='pytest.partial_import'"
        ).fetchone()["value_json"]
    assert value == '"old"'


def test_control_plane_import_restores_snapshot_with_runtime_normalization(
    monkeypatch,
    tmp_path: Path,
    isolated_host_observations,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_server("server-1")
    _seed_subject("lan-transfer")
    _seed_routing()
    save_subscription_url("https://secret.example/subscription", metadata={"source": "pytest"})
    save_manual_draft("DIRECT import.example\n")
    with db_session() as connection:
        raw = {"name": "group", "_fwrouter_topology": {"kind": "logical_profile", "endpoints": [
            {"identity": "member-a", "runtime": {"type": "socks5", "server": "one.example"}},
            {"identity": "member-b", "runtime": {"type": "socks5", "server": "two.example"}},
        ]}}
        connection.execute("UPDATE servers SET raw_json=? WHERE server_id='server-1'", (json.dumps(raw),))
        url = "https://secret.example/subscription"
        connection.execute(
            """INSERT INTO subscription_server_memberships (source_id, server_id, source_url, entry_identity_hash)
               VALUES (?, 'server-1', ?, ?)""",
            (_source_id(url), url, "a" * 64),
        )
        connection.execute("INSERT INTO settings (key, value_json) VALUES ('xray.profile_owner.v1.1', '1')")
        connection.execute("INSERT INTO settings (key, value_json) VALUES ('routing.auto_selection_revision', '7')")
        connection.execute("INSERT INTO settings (key, value_json) VALUES ('routing.auto_selection_provenance', ?)",
                           (json.dumps({"decision_id": "local-fence", "selected_server_id": "server-1"}),))
        connection.execute(
            """
            INSERT INTO subject_server_overrides (
                subject_id,
                selected_server_id,
                selected_until,
                apply_state
            )
            VALUES (?, 'server-1', datetime('now', '+24 hours'), 'clean')
            """,
            ("lan-transfer",),
        )
        connection.execute(
            """
            INSERT INTO settings (key, value_json)
            VALUES ('pytest.transfer.flag', '{"enabled": true}')
            ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json
            """
        )

    with _maintenance_client(monkeypatch, tmp_path) as client:
        export_response = client.get(
            "/api/v2/transfer/control-plane/export",
            params={"include_secrets": "true", "write_file": "false"},
        )
        snapshot = export_response.json()["data"]["snapshot"]
        assert all(
            setting.get("key") != "core.intent_revision"
            for setting in snapshot["state"].get("settings", [])
        ), "local Core intent fence must never be exported"
        assert not any(row["key"].startswith("xray.profile_owner.v1.") for row in snapshot["state"]["settings"])
        snapshot["state"]["settings"].append({"key": "xray.profile_owner.v1.1", "value": 2})
        snapshot["state"].setdefault("settings", []).append(
            {"key": "core.intent_revision", "value": 999999999, "updated_at": "foreign"}
        )
        with db_session() as connection:
            local_core_revision_before_import = int(connection.execute(
                "SELECT value_json FROM settings WHERE key='core.intent_revision'",
            ).fetchone()[0])
        for setting in snapshot["state"].get("settings", []):
            if setting.get("key") == "routing.auto_selection_revision":
                setting["value"] = 1
            elif setting.get("key") == "routing.auto_selection_provenance":
                setting["value"] = {"decision_id": "imported-old", "selected_server_id": "server-1"}

        with db_session() as connection:
            connection.execute("DELETE FROM subject_server_overrides")
            connection.execute("DELETE FROM subject_lan")
            connection.execute("DELETE FROM subjects")
            connection.execute("UPDATE modules SET desired_state = 'disabled', runtime_state = 'stopped'")
            connection.execute(
                """
                UPDATE routing_global_state
                SET desired_mode = 'direct',
                    applied_mode = 'direct',
                    apply_state = 'clean'
                WHERE id = 1
                """
            )

        validate_response = client.post(
            "/api/v2/transfer/control-plane/validate",
            json={"snapshot": snapshot},
        )
        assert validate_response.status_code == 200
        assert validate_response.json()["ok"] is True

        import_response = client.post(
            "/api/v2/transfer/control-plane/import",
            json={"snapshot": snapshot, "normalize_runtime_state": True},
        )

    assert import_response.status_code == 200
    imported = import_response.json()["data"]["import"]
    assert imported["ok"] is True
    assert imported["normalize_runtime_state"] is True
    assert imported["post_import"]["scoped_egress"]["readiness"]["state"] in {
        "ready",
        "degraded",
        "blocked",
    }

    with db_session() as connection:
        assert connection.execute("SELECT value_json FROM settings WHERE key='xray.profile_owner.v1.1'").fetchone()[0] == "1"
        subject_row = connection.execute(
            "SELECT desired_mode, applied_mode, apply_state FROM subjects WHERE subject_id = ?",
            ("lan-transfer",),
        ).fetchone()
        routing_row = connection.execute(
            "SELECT desired_mode, applied_mode, apply_state FROM routing_global_state WHERE id = 1"
        ).fetchone()
        setting_row = connection.execute(
            "SELECT value_json FROM settings WHERE key = 'pytest.transfer.flag'"
        ).fetchone()
        membership = connection.execute(
            "SELECT source_id, source_url, entry_identity_hash FROM subscription_server_memberships WHERE server_id='server-1'"
        ).fetchone()
        assert [row[0] for row in connection.execute(
            "SELECT member_id FROM logical_server_members WHERE logical_server_id='server-1' ORDER BY member_order"
        )] == ["member-a", "member-b"]
        assert tuple(membership) == (_source_id(url), url, "a" * 64)
        subscription_row = connection.execute(
            "SELECT url FROM subscription_state WHERE id = 1"
        ).fetchone()
        fence_revision = connection.execute(
            "SELECT value_json FROM settings WHERE key='routing.auto_selection_revision'"
        ).fetchone()
        fence_provenance = connection.execute(
            "SELECT value_json FROM settings WHERE key='routing.auto_selection_provenance'"
        ).fetchone()
        local_core_revision_after_import = int(connection.execute(
            "SELECT value_json FROM settings WHERE key='core.intent_revision'",
        ).fetchone()[0])

    assert subject_row is not None
    assert subject_row["desired_mode"] == "vpn"
    assert subject_row["applied_mode"] is None
    assert subject_row["apply_state"] == "pending"

    assert routing_row is not None
    assert routing_row["desired_mode"] == "vpn"
    assert routing_row["applied_mode"] is None
    assert routing_row["apply_state"] == "pending"

    assert setting_row is not None
    assert json.loads(setting_row["value_json"]) == {"enabled": True}
    assert subscription_row is not None
    assert json.loads(fence_revision["value_json"]) >= 7
    assert json.loads(fence_provenance["value_json"])["decision_id"] == "local-fence"
    assert local_core_revision_after_import > local_core_revision_before_import
    assert local_core_revision_after_import != 999999999
    assert subscription_row["url"] == "https://secret.example/subscription"

    rules_texts = get_manual_rules_texts()
    assert rules_texts["draft_text"] == "DIRECT import.example\n"


def test_control_plane_import_normalizes_fwrouter_subject_and_override(
    monkeypatch,
    tmp_path: Path,
    isolated_host_observations,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()

    snapshot = {
        "snapshot_version": "2026-05-14.control-plane-transfer.v2",
        "meta": {"exported_by": "pytest"},
        "state": {
            "modules": [],
            "routing_global_state": {
                "id": 1,
                "desired_mode": "direct",
                "applied_mode": "direct",
                "selective_default": "direct",
                "server_mode": "auto",
                "desired_fixed_server_id": None,
                "applied_fixed_server_id": None,
                "active_auto_server_id": None,
                "apply_state": "clean",
                "error_code": None,
                "error_message": None,
            },
            "subjects": [
                {
                    "subject_id": "fwrouter:global",
                    "subject_type": "fwrouter",
                    "stable_key": "fwrouter:global",
                    "display_name": "FWRouter global traffic",
                    "desired_mode": "vpn",
                    "applied_mode": "vpn",
                    "apply_state": "clean",
                    "runtime_state": "running",
                    "is_active": 1,
                    "is_deleted": 0,
                    "first_seen_at": "2026-06-29 00:00:00",
                    "last_seen_at": "2026-06-29 00:00:00",
                    "metadata": {},
                    "created_at": "2026-06-29 00:00:00",
                    "updated_at": "2026-06-29 00:00:00",
                    "detail": {
                        "component_name": "global",
                        "source": {},
                        "updated_at": "2026-06-29 00:00:00",
                    },
                }
            ],
            "subject_server_overrides": [
                {
                    "subject_id": "fwrouter:global",
                    "selected_server_id": "server-1",
                    "selected_until": "2099-01-01 00:00:00",
                    "apply_state": "clean",
                    "error_code": None,
                    "error_message": None,
                }
            ],
            "settings": [],
            "subscription_state": {"id": 1, "url": None, "status": "not_configured"},
            "rules": {"content": {}, "metadata": {}},
            "rules_state": {},
            "rules_files": {},
            "servers": [],
            "server_preferences": [],
            "server_ping_state": [],
            "known_devices": [],
            "traffic_monthly": [],
            "jobs": [],
            "operational_logs": [],
            "xray_clients": [],
            "xray_client_history": [],
        },
        "warnings": [],
    }

    with _maintenance_client(monkeypatch, tmp_path) as client:
        import_response = client.post(
            "/api/v2/transfer/control-plane/import",
            json={"snapshot": snapshot, "normalize_runtime_state": True},
        )

    assert import_response.status_code == 200
    with db_session() as connection:
        subject_row = connection.execute(
            "SELECT desired_mode, applied_mode, apply_state FROM subjects WHERE subject_id = 'fwrouter:global'"
        ).fetchone()
        override_row = connection.execute(
            "SELECT selected_server_id FROM subject_server_overrides WHERE subject_id = 'fwrouter:global'"
        ).fetchone()

    assert subject_row is not None
    assert subject_row["desired_mode"] == "direct"
    assert subject_row["applied_mode"] is None
    assert subject_row["apply_state"] == "pending"
    assert override_row is None


def test_transfer_redacts_nested_registry_even_without_primary() -> None:
    from fwrouter_api.services.control_plane_transfer_export import _redact_subscription_state
    from fwrouter_api.services.control_plane_transfer_import import _normalized_subscription_state

    source = {"url": "https://one.example/sub", "servers": [{"raw": {"secret": "example-value"}}]}
    state = {"url": None, "metadata": {"subscriptions": {"items": [source]}}, "error_message": source["url"]}
    redacted, warnings = _redact_subscription_state(state, include_secrets=False)
    assert warnings == ["subscription_url_redacted"]
    assert redacted == {"url": None, "metadata": None, "error_message": None, "url_redacted": True}
    private, warnings = _redact_subscription_state(state, include_secrets=True)
    assert warnings == []
    assert private["metadata"]["subscriptions"]["items"] == [source]
    imported = _normalized_subscription_state({**state, "url_redacted": True}, normalize_runtime_state=True)
    assert imported["url"] is None
    assert imported["metadata"] is None


def test_transfer_rejects_malformed_subscription_registry_before_import() -> None:
    from fwrouter_api.services.control_plane_transfer_validation import validate_control_plane_snapshot

    state = {"url": "https://one.example/sub", "metadata": {"subscriptions": {"items": {}}}}
    result = validate_control_plane_snapshot({"state": {"subscription_state": state}})
    assert any(error["code"] == "SNAPSHOT_SUBSCRIPTION_STATE_INVALID" for error in result["errors"])


def test_transfer_rejects_unknown_registry_versions_and_ambiguous_source_flags():
    from fwrouter_api.services.control_plane_transfer_validation import validate_control_plane_snapshot

    item = {"url": "https://one.example/sub"}
    for registry in ({"version": 2, "items": []}, {"items": [dict(item, enabled="false")]},
                     {"items": [item, item]}, {"items": [{"url": " "}]}):
        state = {"metadata": {"subscriptions": registry}}
        result = validate_control_plane_snapshot({"state": {"subscription_state": state}})
        assert any(error["code"] == "SNAPSHOT_SUBSCRIPTION_STATE_INVALID" for error in result["errors"])


def test_membership_import_requires_matching_evidence_for_saved_sources():
    import pytest
    from fwrouter_api.services.subscription import _source_id
    from fwrouter_api.services.control_plane_transfer_common import subscription_memberships_for_import

    url = "https://source.example/sub"
    node = {"server_id": "node", "raw": {"type": "socks5", "server": "one.example"}}
    source = {"url": url, "servers": [node]}
    server = {"server_id": "node", "inventory_state": "active", "raw_json": json.dumps(node["raw"])}
    state = {"servers": [server], "subscription_state": {"metadata": {"subscriptions": {"items": [source]}}}}
    assert subscription_memberships_for_import(state)[0][:3] == (_source_id(url), "node", url)
    server["raw_json"] = '{"server":"another.example"}'
    assert subscription_memberships_for_import(state) == []
    state["subscription_server_memberships"] = [{"source_id": _source_id(url), "server_id": "node"}]
    with pytest.raises(ValueError, match="SNAPSHOT_SUBSCRIPTION_MEMBERSHIPS_INVALID"):
        subscription_memberships_for_import(state)


def test_transfer_import_preserves_explicit_empty_subscription_registry() -> None:
    from fwrouter_api.services.control_plane_transfer_import import _normalized_subscription_state

    metadata = {"subscriptions": {"version": 1, "items": []}}
    state = {"url": "https://one.example/sub", "metadata": metadata, "status": "success"}
    imported = _normalized_subscription_state(state, normalize_runtime_state=True)
    assert imported["url"] is None
    assert imported["status"] == "not_configured"
    assert imported["metadata"] == metadata


def test_control_plane_import_legacy_subscription_state_creates_backend_registry(
    monkeypatch,
    tmp_path: Path,
    isolated_host_observations,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    legacy_url = "https://legacy.example/sub"
    snapshot = {
        "snapshot_version": "2026-05-14.control-plane-transfer.v2",
        "meta": {"exported_by": "pytest"},
        "state": {
            "modules": [],
            "routing_global_state": None,
            "subjects": [],
            "subject_server_overrides": [],
            "settings": [],
            "subscription_state": {
                "id": 1,
                "url": legacy_url,
                "status": "success",
                "last_refresh_at": "2026-01-02 03:04:05",
                "last_success_at": "2026-01-02 03:04:05",
                "metadata": {"batch": {"submitted_count": 1}},
            },
            "rules": {"content": {}, "metadata": {}},
            "rules_state": {},
            "rules_files": {},
            "servers": [],
            "server_preferences": [],
            "server_ping_state": [],
            "known_devices": [],
            "traffic_monthly": [],
            "jobs": [],
            "operational_logs": [],
            "xray_clients": [],
            "xray_client_history": [],
        },
        "warnings": [],
    }

    with _maintenance_client(monkeypatch, tmp_path) as client:
        import_response = client.post(
            "/api/v2/transfer/control-plane/import",
            json={"snapshot": snapshot, "normalize_runtime_state": True},
        )

    assert import_response.status_code == 200
    state = get_subscription_state()
    assert state["url"] == legacy_url
    sources = state["metadata"]["subscriptions"]["items"]
    assert [source["url"] for source in sources] == [legacy_url]
    assert sources[0]["enabled"] is True
    assert sources[0]["status"] == "idle"
    assert sources[0]["last_refresh_at"] == "2026-01-02 03:04:05"
    assert sources[0]["last_success_at"] == "2026-01-02 03:04:05"
    assert sources[0]["servers_count"] == 0

    adapter = _FakeSubscriptionAdapter({
        legacy_url: _success_refresh_result("legacy-alpha"),
    })
    monkeypatch.setattr(subscription_adapter_module, "DEFAULT_SUBSCRIPTION_ADAPTER", adapter)

    refresh = refresh_subscription_inventory()

    assert refresh["ok"] is True
    assert adapter.calls == [legacy_url]
    refreshed_state = get_subscription_state()
    refreshed_sources = refreshed_state["metadata"]["subscriptions"]["items"]
    assert [source["url"] for source in refreshed_sources] == [legacy_url]
    assert refreshed_state["url"] == legacy_url


def test_transfer_preserves_canonical_type_and_runtime_reset() -> None:
    from fwrouter_api.services.control_plane_transfer_import import _normalized_subject_row
    row = {"subject_type": "external_network_client", "subject_role": "external_network_source",
           "implementation_kind": "provider-a", "desired_mode": "vpn", "applied_mode": "vpn",
           "apply_state": "clean"}
    assert _normalized_subject_row(row, normalize_runtime_state=True) == {
        **row, "applied_mode": None, "apply_state": "pending",
    }


def test_transfer_keeps_canonical_provider_identity_and_ignores_url_aliases() -> None:
    from fwrouter_api.services.control_plane_transfer_import import _normalized_subject_row

    for kind in ("external_network_client", "explicit_external_client", "mesh-nodes"):
        row = {"subject_type": kind, "subject_role": "custom", "implementation_kind": "provider-a"}
        assert _normalized_subject_row(row, normalize_runtime_state=False) == row


def test_snapshot_roundtrip_restores_canonical_provider_identities(
    monkeypatch, tmp_path: Path, isolated_host_observations,
) -> None:
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_server("server-1")
    _seed_routing()
    rows = [
        ("transfer:external", "external_network_client", "external_network_source", "provider-a", "global"),
        ("transfer:xray", "explicit_external_client", "vless_client", "xray", "enabled"),
    ]
    with db_session() as connection:
        connection.executemany(
            """INSERT INTO subjects (
                subject_id, subject_type, subject_role, implementation_kind, desired_mode,
                stable_key, display_name, runtime_state, is_active, is_deleted
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'active', 1, 0)""",
            [(*row, row[0], row[0]) for row in rows],
        )
    snapshot = export_control_plane_snapshot(include_secrets=False, write_file=False)["snapshot"]
    with _maintenance_client(monkeypatch, tmp_path) as client:
        response = client.post(
            "/api/v2/transfer/control-plane/import",
            json={"snapshot": snapshot, "normalize_runtime_state": True},
        )
    assert response.status_code == 200


def test_transfer_pages_and_restores_all_clients_and_local_accounting(
    monkeypatch, tmp_path, isolated_host_observations,
):
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_server("server-1")
    _seed_routing()
    ids = [f"lan:{n:05}" for n in range(1007)]
    start = 0
    for end in (500, 501, len(ids)):
        with db_session() as db:
            db.executemany(
                """INSERT INTO subjects(subject_id,subject_type,stable_key,desired_mode,is_deleted,is_active)
                   VALUES (?,'lan',?,'global',?,?)""",
                [(sid, sid, int(n % 3 == 0), int(n % 3 != 0)) for n, sid in enumerate(ids[start:end], start)],
            )
            db.executemany(
                "INSERT INTO subject_lan(subject_id,hostname,source_json) VALUES (?,?,?)",
                [(sid, sid, json.dumps({"client": sid})) for sid in ids[start:end]],
            )
        snapshot = export_control_plane_snapshot(include_secrets=True, write_file=False)["snapshot"]
        clients = snapshot["state"]["subjects"]
        assert [row["subject_id"] for row in clients] == ids[:end]
        assert all(row["detail"]["source"]["client"] == row["subject_id"] for row in clients)
        start = end

    with db_session() as db:
        db.executemany("INSERT INTO subject_user_overrides(subject_id,override_mode) VALUES (?,'vpn')",
                       [(sid,) for sid in ids])
        db.executemany("INSERT INTO subject_server_overrides(subject_id,selected_server_id) VALUES (?,'server-1')",
                       [(sid,) for sid in ids])
        db.executemany("INSERT INTO traffic_monthly(subject_id,period_month,vpn_rx_bytes) VALUES (?,'2026-10',?)",
                       [(ids[0], 991), (ids[-1], 992)])
        db.execute("INSERT INTO traffic_counter_snapshots(counter_key,subject_id,path) VALUES ('local',?,'vpn')",
                   (ids[0],))
    public = export_control_plane_snapshot(include_secrets=False, write_file=False)["snapshot"]
    assert "traffic_monthly" not in public["state"]
    assert all("source" not in row["detail"] for row in public["state"]["subjects"])
    full = export_control_plane_snapshot(include_secrets=True)
    file_path = Path(full["file_path"])
    assert file_path.stat().st_mode & 0o777 == 0o600
    assert file_path.parent.stat().st_mode & 0o777 == 0o700
    with db_session() as db:
        db.execute("DELETE FROM subjects WHERE subject_id!=?", (ids[0],))
        db.execute("UPDATE subjects SET alias='changed'")

    with _maintenance_client(monkeypatch, tmp_path) as client:
        for replay in (False, True):
            reply = client.post("/api/v2/transfer/control-plane/import", json={"file_path": str(file_path)}).json()
            assert reply["ok"] and reply["data"]["import"]["replayed"] is replay
        damaged = full["snapshot"]
        damaged["state"]["traffic_monthly"][0]["vpn_rx_bytes"] += 1
        for action in ("plan", "import"):
            result = client.post(f"/api/v2/transfer/control-plane/{action}", json={"snapshot": damaged}).json()
            assert result["ok"] is False
            assert "IMPORT_TRAFFIC_MONTH_CONFLICT" in json.dumps(result)

    restored = export_control_plane_snapshot(include_secrets=True, write_file=False)["snapshot"]["state"]
    expected = json.loads(file_path.read_bytes())["state"]
    for field in ("traffic_monthly", "subject_user_overrides"):
        assert restored[field] == expected[field]
    assert [(r["subject_id"], r["selected_server_id"]) for r in restored["subject_server_overrides"]] == [
        (sid, "server-1") for sid in ids
    ]
    assert len(restored["subjects"]) == len(ids)
    for left, right in zip(expected["subjects"], restored["subjects"], strict=True):
        for field in ("subject_id", "stable_key", "detail", "is_deleted", "is_active", "alias"):
            assert left[field] == right[field]
    with db_session() as db:
        assert db.execute("SELECT subject_id FROM traffic_counter_snapshots WHERE counter_key='local'").fetchone()[0] == ids[0]
        assert not db.execute("PRAGMA foreign_key_check").fetchall()


def test_transfer_rejects_duplicate_and_unowned_rows_before_plan(monkeypatch, tmp_path):
    from fwrouter_api.services.control_plane_transfer import validate_control_plane_snapshot

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_subject("a")
    _seed_subject("b")
    snapshot = export_control_plane_snapshot(include_secrets=True, write_file=False)["snapshot"]
    for section, row in (
        ("subjects", snapshot["state"]["subjects"][0]),
        ("subject_user_overrides", {"subject_id": "absent"}),
        ("subject_server_overrides", {"subject_id": "a", "selected_server_id": "missing"}),
        ("server_preferences", {"server_id": "missing"}),
    ):
        snapshot["state"][section].append(row)
        assert not validate_control_plane_snapshot(snapshot)["ok"]
        snapshot["state"][section].pop()
    client = snapshot["state"]["subjects"][0]
    for key, bad in (("stable_key", None), ("is_deleted", "false"), ("runtime_state", [])):
        original = client[key]
        client[key] = bad
        assert not validate_control_plane_snapshot(snapshot)["ok"]
        client[key] = original
    snapshot["state"]["subjects"][0]["detail"]["subject_id"] = "b"
    assert not validate_control_plane_snapshot(snapshot)["ok"]


def test_transfer_inventory_and_cleanup_ignore_links_and_foreign_directories(monkeypatch, tmp_path):
    import os
    from fwrouter_api.services.control_plane_transfer import resolve_control_plane_snapshot_source
    from fwrouter_api.services.state_retention import cleanup_state_retention

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    private = Path(export_control_plane_snapshot(include_secrets=True)["file_path"])
    root = private.parent
    link = root / "control-plane-snapshot.link.json"
    link.symlink_to(private)
    folder = root / "control-plane-snapshot.folder.json"
    folder.mkdir()
    for path in (folder, private):
        os.utime(path, (1, 1))
    assert not resolve_control_plane_snapshot_source(file_path=str(link))["ok"]
    private.chmod(0o644)
    assert not resolve_control_plane_snapshot_source(file_path=str(private))["ok"]
    assert cleanup_state_retention(dry_run=True)["control_plane_snapshots"]["deleted_count"] == 0
    assert private.exists()
    assert cleanup_state_retention(dry_run=False)["control_plane_snapshots"]["deleted_count"] == 1
    assert not private.exists() and link.is_symlink() and folder.is_dir()


def test_snapshot_pins_one_inventory_across_concurrent_wal_commit(monkeypatch, tmp_path):
    import sqlite3
    from contextlib import closing
    from fwrouter_api.db.connection import get_db_path
    from fwrouter_api.services import control_plane_transfer_export as exporter

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    _seed_subject("lan:a")
    _seed_subject("lan:b")
    original = exporter.list_subjects_page
    monkeypatch.setattr(exporter, "SUBJECT_PAGE_LIMIT", 1)

    def between_pages(**kwargs):
        page, complete = original(**kwargs)
        if kwargs["after_subject_id"] == "":
            assert not complete
            with closing(sqlite3.connect(get_db_path())) as writer, writer:
                writer.execute("UPDATE subjects SET alias='later' WHERE subject_id='lan:b'")
                writer.execute("INSERT INTO subject_user_overrides(subject_id,override_mode) VALUES ('lan:b','vpn')")
        return page, complete

    monkeypatch.setattr(exporter, "list_subjects_page", between_pages)
    state = export_control_plane_snapshot(include_secrets=True, write_file=False)["snapshot"]["state"]
    assert state["subjects"][-1]["alias"] != "later"
    assert not state["subject_user_overrides"]
    with db_session() as db:
        assert db.execute("SELECT alias FROM subjects WHERE subject_id='lan:b'").fetchone()[0] == "later"


def test_import_never_rebinds_local_external_owner(monkeypatch, tmp_path, isolated_host_observations):
    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    with db_session() as db:
        db.execute("""INSERT INTO subjects(subject_id,subject_type,stable_key,desired_mode,metadata_json)
                      VALUES ('peer','external_network_client','peer','direct',?)""",
                   (json.dumps({"connection_id": "original"}),))
    snapshot = export_control_plane_snapshot(include_secrets=True, write_file=False)["snapshot"]
    with _maintenance_client(monkeypatch, tmp_path) as client:
        for metadata in (None, {"connection_id": "other"}):
            snapshot["state"]["subjects"][0]["metadata"] = metadata
            for action in ("plan", "import"):
                result = client.post(f"/api/v2/transfer/control-plane/{action}", json={"snapshot": snapshot}).json()
                assert result["ok"] is False
                assert "IMPORT_EXTERNAL_OWNER_CONFLICT" in json.dumps(result)
    with db_session() as db:
        assert json.loads(db.execute("SELECT metadata_json FROM subjects WHERE subject_id='peer'").fetchone()[0]) == {
            "connection_id": "original",
        }


def test_unlinked_transfer_restores_only_verified_sources_after_refresh(monkeypatch, tmp_path, isolated_host_observations):
    from fwrouter_api.services.subscription import refresh_subscription_inventory_batch

    _configure_env(monkeypatch, tmp_path)
    initialize_database()
    first, second = "https://one.example/sub", "https://two.example/sub"
    adapter = _FakeSubscriptionAdapter({first: _success_refresh_result("alpha"), second: _success_refresh_result("beta")})
    monkeypatch.setattr(subscription_adapter_module, "DEFAULT_SUBSCRIPTION_ADAPTER", adapter)
    assert refresh_subscription_inventory_batch([first, second])["ok"]
    snapshot = export_control_plane_snapshot(include_secrets=True, write_file=False)["snapshot"]
    snapshot["state"].pop("subscription_server_memberships")
    for item in snapshot["state"]["subscription_state"]["metadata"]["subscriptions"]["items"]:
        item.pop("servers", None)

    def active_edges():
        with db_session() as db:
            return {tuple(row) for row in db.execute(
                "SELECT source_id, server_id FROM subscription_server_memberships WHERE is_active=1"
            )}

    with _maintenance_client(monkeypatch, tmp_path) as client:
        result = client.post("/api/v2/transfer/control-plane/import", json={"snapshot": snapshot}).json()
        assert result["ok"] is True
    assert not active_edges()
    adapter.results[second] = SubscriptionRefreshResult(status=SubscriptionRefreshStatus.FAILED, error_code="OFFLINE")
    refresh_subscription_inventory()
    assert active_edges() == {(_source_id(first), "alpha")}
    adapter.results[second] = _success_refresh_result("beta")
    assert refresh_subscription_inventory()["ok"]
    assert active_edges() == {(_source_id(first), "alpha"), (_source_id(second), "beta")}


def test_cleanup_preserves_interrupted_rebuild_backup_until_release(monkeypatch, tmp_path):
    import os
    from fwrouter_api.core.config import get_settings
    from fwrouter_api.services.state_retention import cleanup_state_retention

    _configure_env(monkeypatch, tmp_path)
    root = get_settings().paths.state_dir
    checkpoint = root / "state" / "controlled-rollout" / "pending.json"
    checkpoint.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    checkpoint.write_text(json.dumps({"status": "pending", "maintenance_operation": {"kind": "database_rebuild"}}))
    checkpoint.chmod(0o600)
    backup = root / "backups" / ("fwrouter.db.rebuild-" + "a" * 32 + ".001.bak")
    backup.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    backup.write_bytes(b"fixture")
    os.utime(backup, (1, 1))
    cleanup_state_retention(dry_run=False)
    assert backup.exists()
    checkpoint.unlink()
    cleanup_state_retention(dry_run=False)
    assert not backup.exists()
