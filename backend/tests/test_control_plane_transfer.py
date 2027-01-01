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
