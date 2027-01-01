from __future__ import annotations

from typing import Any

from fwrouter_api.adapters.xray_common import xray_writer_guarded

from fwrouter_api.core.config import get_settings
from fwrouter_api.db.connection import readonly_db_snapshot
from fwrouter_api.services.artifacts import atomic_write_json
from fwrouter_api.services.control_plane_transfer_common import (
    CONTROL_PLANE_SNAPSHOT_VERSION,
    CONTROL_PLANE_TABLES,
    _detail_table_for_subject_type,
    _fetch_one,
    _fetch_rows,
    _json_loads_or_none,
    _snapshot_file_path,
    _utc_now_iso,
)
from fwrouter_api.services.rules import get_manual_rules_texts, list_rules_metadata
from fwrouter_api.services.subscription import _source_id, _subscription_sources, get_subscription_state
from fwrouter_api.services.subject_taxonomy import EXTERNAL_NETWORK_CLIENT_SUBJECT_TYPE
from fwrouter_api.services.subjects import SUBJECT_PAGE_LIMIT, list_subjects_page


def _export_subjects() -> list[dict[str, Any]]:
    exported: list[dict[str, Any]] = []
    cursor = ""  # None selects UI ordering, which is not a stable paging key.
    while True:
        page, complete = list_subjects_page(
            include_deleted=True, include_detail=True, limit=SUBJECT_PAGE_LIMIT, after_subject_id=cursor,
        )
        exported.extend(page)
        if complete:
            count = _fetch_one("SELECT COUNT(*) AS total FROM subjects")
            if count is None or count["total"] != len(exported):
                raise ValueError("SNAPSHOT_SUBJECT_INVENTORY_INCOMPLETE")
            return exported
        cursor = page[-1]["subject_id"]


def _redact_subscription_state(
    state: dict[str, Any],
    *,
    include_secrets: bool,
) -> tuple[dict[str, Any], list[str]]:
    warnings: list[str] = []
    redacted = dict(state)
    redacted["url_redacted"] = False
    if not include_secrets:
        # Metadata and provider errors can contain arbitrary copies of source URLs
        # and last-good server credentials. Never serialize them into a public snapshot.
        if redacted.get("url") or _subscription_sources(redacted.get("metadata")):
            redacted["url_redacted"] = True
            warnings.append("subscription_url_redacted")
        redacted.update(url=None, metadata=None, error_message=None)
        redacted.pop("vpn_auto_exclusive", None)
    return redacted, warnings


def _redact_custom_https_proxy_rows(
    rows: list[dict[str, Any]],
    *,
    include_secrets: bool,
) -> tuple[list[dict[str, Any]], list[str]]:
    warnings: list[str] = []
    exported: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        if include_secrets:
            item["credentials_redacted"] = False
        else:
            if item.get("username") or item.get("password") or item.get("path"):
                warnings.append("custom_server_credentials_redacted")
            item["username"] = None
            item["password"] = None
            item["path"] = None
            item["credentials_redacted"] = True
        exported.append(item)
    deduped_warnings = sorted(set(warnings))
    return exported, deduped_warnings


def _export_settings_rows() -> list[dict[str, Any]]:
    rows = _fetch_rows(
        """
        SELECT key, value_json, updated_at
        FROM settings
        WHERE key NOT IN ('core.intent_revision', 'subscriptions.native_generation.v1')
          AND key NOT GLOB 'maintenance.import.receipt.*'
          AND key NOT GLOB 'xray.profile_owner.v1.*'
        ORDER BY key
        """
    )
    exported: list[dict[str, Any]] = []
    for row in rows:
        value = _json_loads_or_none(row["value_json"])
        if row["key"] == "ui.admin_client_display.v1" and isinstance(value, dict):
            value = dict(value)
            value.pop("_show_inactive_contract", None)
        exported.append({"key": row["key"], "value": value, "updated_at": row["updated_at"]})
    return exported


def _export_rules_bundle() -> dict[str, Any]:
    texts = get_manual_rules_texts()
    return {
        "state": texts["state"],
        "metadata_rows": list_rules_metadata(),
        "content": {
            "manual_draft_text": texts["draft_text"],
            "manual_active_text": texts["active_text"],
            "static_direct_text": texts["static_direct_text"],
            "big_direct_text": texts["big_direct_text"],
            "big_vpn_text": texts["big_vpn_text"],
            "effective_json": texts["effective"],
            "effective_text": texts["effective_text"],
            "metadata_json": texts["metadata"],
        },
    }


def _redact_inventory(state: dict[str, Any]) -> None:
    # Provider payloads and diagnostics are opaque. Filtering known credential
    # keys would still expose material embedded in URLs, errors or nested JSON.
    for server in state["servers"]:
        server["raw_json"] = None
    for ping in state["server_ping_state"]:
        ping.update(metadata_json=None, manual_metadata_json=None,
                    error_message=None, manual_error_message=None)
    for module in state["modules"]:
        module.update(status_text=None, error_message=None)
    if state["routing_global_state"]:
        state["routing_global_state"]["error_message"] = None

    public_subjects = []
    for subject in state["subjects"]:
        # Native identifiers can themselves contain the login credential.
        subject_type = subject["subject_type"]
        if _detail_table_for_subject_type(subject_type):
            if subject.get("detail"):
                subject["detail"].pop("source", None)
        elif subject_type == EXTERNAL_NETWORK_CLIENT_SUBJECT_TYPE:
            subject["detail"] = None
        else:
            continue
        subject["metadata"] = None
        public_subjects.append(subject)
    state["subjects"] = public_subjects
    public_ids = {row["subject_id"] for row in public_subjects}
    for key in ("subject_user_overrides", "subject_server_overrides"):
        state[key] = [row for row in state[key] if row["subject_id"] in public_ids]
    for override in state["subject_server_overrides"]:
        override["error_message"] = None

    # Adapter settings are extensible and UI preference keys can be subject IDs.
    settings = []
    for row in state["settings"]:
        value = row["value"]
        if row["key"] == "ui.admin_client_display.v1" and isinstance(value, dict):
            row["value"] = {key: value[key] for key in ("show_inactive", "show_internal_vless")
                            if isinstance(value.get(key), bool)}
            settings.append(row)
    state["settings"] = settings

    rules = state["rules"]
    rules["state"] = {key: value for key, value in rules["state"].items() if not key.endswith("_path")}
    rules["state"]["error_message"] = None
    rules["content"]["metadata_json"] = {}
    for row in rules["metadata_rows"]:
        row.update(source_url=None, active_path=None, last_error_message=None, metadata_json=None)


@xray_writer_guarded
def export_control_plane_snapshot(*, include_secrets: bool = False, write_file: bool = True) -> dict[str, Any]:
    with readonly_db_snapshot():
        snapshot = _export_control_plane_snapshot(include_secrets=include_secrets)
    path = _snapshot_file_path() if write_file else None
    if path is not None:
        atomic_write_json(path, snapshot)
    return {"snapshot": snapshot, "file_path": str(path) if path else None}


def _export_control_plane_snapshot(*, include_secrets: bool) -> dict[str, Any]:
    subscription_state, redaction_warnings = _redact_subscription_state(
        get_subscription_state(),
        include_secrets=include_secrets,
    )
    memberships = []
    if include_secrets:
        refs = {_source_id(source["url"]) for source in _subscription_sources(subscription_state.get("metadata"))}
        memberships = [
            row for row in _fetch_rows(
                """SELECT m.source_id, m.server_id, m.entry_identity_hash, m.parser_format, m.display_name,
                          m.first_seen_at, m.last_seen_at, m.updated_at
                   FROM subscription_server_memberships m JOIN servers s ON s.server_id = m.server_id
                   WHERE m.is_active = 1 AND s.inventory_state = 'active'
                   ORDER BY m.source_id, m.server_id"""
            ) if row["source_id"] in refs
        ]
    custom_https_proxy_rows, custom_server_redaction_warnings = _redact_custom_https_proxy_rows(
        _fetch_rows(
            """
            SELECT
                server_id,
                proxy_type,
                host,
                port,
                username,
                password,
                tls,
                sni,
                skip_cert_verify,
                path,
                updated_at
            FROM server_custom_https_proxy
            ORDER BY server_id
            """
        ),
        include_secrets=include_secrets,
    )

    snapshot = {
        "snapshot_version": CONTROL_PLANE_SNAPSHOT_VERSION,
        "exported_at": _utc_now_iso(),
        "app_version": get_settings().app_version,
        "export_options": {
            "include_secrets": include_secrets,
        },
        "tables": list(CONTROL_PLANE_TABLES),
        "state": {
            "settings": _export_settings_rows(),
            "modules": _fetch_rows(
                """
                SELECT
                    module_name,
                    desired_state,
                    lifecycle_mode,
                    runtime_state,
                    apply_state,
                    status_text,
                    error_code,
                    error_message,
                    updated_at
                FROM modules
                ORDER BY module_name
                """
            ),
            "routing_global_state": _fetch_one(
                """
                SELECT
                    id,
                    desired_mode,
                    applied_mode,
                    selective_default,
                    server_mode,
                    desired_fixed_server_id,
                    applied_fixed_server_id,
                    fixed_server_until,
                    active_auto_server_id,
                    apply_state,
                    error_code,
                    error_message,
                    updated_at
                FROM routing_global_state
                WHERE id = 1
                """
            ),
            "subjects": _export_subjects(),
            "subject_user_overrides": _fetch_rows(
                """
                SELECT
                    subject_id,
                    override_mode,
                    override_until,
                    created_by,
                    updated_at
                FROM subject_user_overrides
                ORDER BY subject_id
                """
            ),
            "subject_server_overrides": _fetch_rows(
                """
                SELECT
                    subject_id,
                    selected_server_id,
                    selected_target_kind,
                    selected_until,
                    apply_state,
                    error_code,
                    error_message,
                    updated_at
                FROM subject_server_overrides
                ORDER BY subject_id
                """
            ),
            "servers": _fetch_rows(
                """
                SELECT
                    server_id,
                    server_name,
                    provider_name,
                    country_code,
                    region,
                    raw_json,
                    inventory_state,
                    first_seen_at,
                    last_seen_at,
                    missing_since,
                    updated_at
                FROM servers
                ORDER BY server_name, server_id
                """
            ),
            "server_custom_https_proxy": custom_https_proxy_rows,
            "server_preferences": _fetch_rows(
                """
                SELECT
                    server_id,
                    vpn_auto,
                    vpn_auto_priority,
                    vpn_auto_priority_origin,
                    global_list,
                    remembered_until,
                    manually_deleted_at,
                    updated_at
                FROM server_preferences
                ORDER BY server_id
                """
            ),
            "server_ping_state": _fetch_rows(
                """
                SELECT
                    server_id,
                    status,
                    last_ping_ms,
                    checked_at,
                    checked_by,
                    error_code,
                    error_message,
                    metadata_json,
                    manual_status,
                    manual_ping_ms,
                    manual_checked_at,
                    manual_checked_by,
                    manual_error_code,
                    manual_error_message,
                    manual_metadata_json
                FROM server_ping_state
                ORDER BY server_id
                """
            ),
            "subscription_state": subscription_state,
            "subscription_server_memberships": memberships,
            "rules": _export_rules_bundle(),
        },
        "warnings": redaction_warnings + custom_server_redaction_warnings + [
            "inventory_rows_are_cached_snapshot_only",
            "runtime_apply_required_after_import",
        ],
    }

    if not include_secrets:
        _redact_inventory(snapshot["state"])
        snapshot["warnings"].append("private_inventory_and_settings_redacted")
    else:
        snapshot["state"]["traffic_monthly"] = _fetch_rows(
            """SELECT subject_id, period_month, direct_rx_bytes, direct_tx_bytes, vpn_rx_bytes,
                      vpn_tx_bytes, blocked_rx_bytes, blocked_tx_bytes, updated_at
               FROM traffic_monthly ORDER BY subject_id, period_month"""
        )
        snapshot["tables"].append("traffic_monthly")
    return snapshot
