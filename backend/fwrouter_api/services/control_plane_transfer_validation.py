from __future__ import annotations

import json
import re
from typing import Any

from fwrouter_api.services.control_plane_transfer_common import (
    CONTROL_PLANE_SNAPSHOT_VERSION,
    TRAFFIC_FIELDS,
    _detail_table_for_subject_type,
    _state_from_snapshot,
    subscription_memberships_for_import,
)
from fwrouter_api.services.subscription import normalize_subscription_registry


def _validate_references(state: dict[str, Any], errors: list[dict[str, Any]]) -> None:
    """Validate identities before computing a plan or publishing imported rules."""
    def invalid(section: str) -> None:
        errors.append({"code": f"SNAPSHOT_{section.upper()}_INVALID",
                       "message": f"Invalid or duplicate identity or reference in {section}."})

    def indexed(section: str, key: str, parents: set[str] | None = None) -> set[str]:
        rows = state.get(section, [])
        ids: set[str] = set()
        if not isinstance(rows, list):
            invalid(section)
            return ids
        for row in rows:
            value = row.get(key) if isinstance(row, dict) else None
            if (not isinstance(value, str) or not value.strip() or value in ids
                    or (parents is not None and value not in parents)):
                invalid(section)
                break
            ids.add(value)
        return ids

    subjects = indexed("subjects", "subject_id")
    servers = indexed("servers", "server_id")
    indexed("settings", "key")
    indexed("modules", "module_name")
    indexed("subject_user_overrides", "subject_id", subjects)
    indexed("subject_server_overrides", "subject_id", subjects)
    for section in ("server_preferences", "server_ping_state", "server_custom_https_proxy"):
        indexed(section, "server_id", servers)
    if errors:
        return

    # These fields are persisted verbatim. Missing keys used to pass the plan
    # and fail only after the new rules files had already been prepared.
    required = {
        "subjects": ("subject_type", "stable_key", "desired_mode", "runtime_state", "first_seen_at", "created_at"),
        "servers": ("server_name", "inventory_state", "first_seen_at", "last_seen_at"),
        "modules": ("desired_state",),
        "server_custom_https_proxy": ("host",),
    }
    for section, fields in required.items():
        for row in state.get(section, []):
            if any(not isinstance(row.get(key), str) or not row[key].strip() for key in fields):
                invalid(section)
                return
    for row in state.get("server_custom_https_proxy", []):
        if type(row.get("port")) is not int or not 1 <= row["port"] <= 65535:
            invalid("server_custom_https_proxy")
            return

    for server in state["servers"]:
        raw = server.get("raw_json")
        if raw is not None:
            try:
                if not isinstance(raw, str) or not isinstance(json.loads(raw), dict):
                    raise ValueError
            except (ValueError, RecursionError):
                invalid("server_payload")
                break

    active = set()
    for subject in state["subjects"]:
        detail = subject.get("detail")
        kind = str(subject.get("subject_type") or "").strip().lower()
        if _detail_table_for_subject_type(kind) and detail is not None:
            if not isinstance(detail, dict) or detail.get("subject_id", subject["subject_id"]) != subject["subject_id"]:
                invalid("subject_detail")
                break
        if kind != subject["subject_type"] or any(
            flag in subject and (type(subject[flag]) not in (int, bool) or subject[flag] not in (0, 1))
            for flag in ("is_deleted", "is_active")
        ):
            invalid("subjects")
            break
        if not subject.get("is_deleted"):
            key = subject["stable_key"]
            if (kind, key) in active:
                invalid("subject_stable_key")
                break
            active.add((kind, key))
    for override in state.get("subject_server_overrides", []):
        target = override.get("selected_server_id")
        # The global router's historic override is explicitly discarded on import.
        if (override["subject_id"] != "fwrouter:global" and target is not None
                and (not isinstance(target, str) or target not in servers)):
            invalid("subject_server_overrides")
            break
    routing = state.get("routing_global_state")
    if routing is not None and (not isinstance(routing, dict) or any(
        routing.get(key) is not None and (not isinstance(routing[key], str) or routing[key] not in servers)
        for key in ("desired_fixed_server_id", "applied_fixed_server_id", "active_auto_server_id")
    )):
        invalid("routing_global_state")

    months = state.get("traffic_monthly", [])
    if not isinstance(months, list):
        invalid("traffic_monthly")
        return
    seen = set()
    for row in months:
        if (not isinstance(row, dict) or not isinstance(row.get("subject_id"), str)
                or row["subject_id"] not in subjects or not isinstance(row.get("period_month"), str)
                or not re.fullmatch(r"[0-9]{4}-(?:0[1-9]|1[0-2])", row["period_month"])
                or (row["subject_id"], row["period_month"]) in seen
                or any(type(row.get(k)) is not int or not 0 <= row[k] < 2**63 for k in TRAFFIC_FIELDS)
                or not isinstance(row.get("updated_at"), str)):
            invalid("traffic_monthly")
            break
        seen.add((row["subject_id"], row["period_month"]))


def validate_control_plane_snapshot(snapshot: dict[str, Any]) -> dict[str, Any]:
    state = _state_from_snapshot(snapshot)
    warnings: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []

    if snapshot.get("snapshot_version") != CONTROL_PLANE_SNAPSHOT_VERSION:
        errors.append(
            {
                "code": "SNAPSHOT_VERSION_UNSUPPORTED",
                "message": "Snapshot version is not supported by this backend.",
            }
        )

    options = snapshot.get("export_options")
    if isinstance(options, dict) and options.get("include_secrets") is False:
        warnings.append({
            "code": "SNAPSHOT_PRIVATE_INVENTORY_REDACTED",
            "message": "Import replaces local state. A public snapshot cannot restore private clients, "
                       "server configurations, provider metadata or private settings.",
        })

    subjects = state.get("subjects")
    if not isinstance(subjects, list):
        errors.append(
            {
                "code": "SNAPSHOT_SUBJECTS_INVALID",
                "message": "Snapshot subjects section must be a list.",
            }
        )
        subjects = []

    subjects_by_id = {
        str(subject.get("subject_id") or ""): subject
        for subject in subjects
        if isinstance(subject, dict) and str(subject.get("subject_id") or "").strip()
    }

    subject_server_overrides = state.get("subject_server_overrides")
    if subject_server_overrides is not None and not isinstance(subject_server_overrides, list):
        errors.append(
            {
                "code": "SNAPSHOT_SUBJECT_SERVER_OVERRIDES_INVALID",
                "message": "Snapshot subject server overrides section must be a list.",
            }
        )
        subject_server_overrides = []
    elif not isinstance(subject_server_overrides, list):
        subject_server_overrides = []
    for override in subject_server_overrides:
        if not isinstance(override, dict):
            errors.append(
                {
                    "code": "SNAPSHOT_SUBJECT_SERVER_OVERRIDE_INVALID",
                    "message": "Snapshot subject server override entries must be objects.",
                }
            )
            continue
        kind = str(override.get("selected_target_kind") or "server")
        if kind not in {"server", "vpn_auto"}:
            errors.append(
                {
                    "code": "SNAPSHOT_SUBJECT_SERVER_OVERRIDE_KIND_INVALID",
                    "message": "Snapshot subject server override target kind is unsupported.",
                }
            )
            continue
        if kind != "vpn_auto":
            continue
        subject = subjects_by_id.get(str(override.get("subject_id") or ""))
        from fwrouter_api.services.subject_taxonomy import (
            explicit_external_client_subject_allows_virtual_vpn_auto,
        )

        if (
            override.get("selected_server_id") is not None
            or subject is None
            or not explicit_external_client_subject_allows_virtual_vpn_auto(
                str(subject.get("subject_type") or ""),
                str(subject.get("implementation_kind") or ""),
            )
        ):
            errors.append(
                {
                    "code": "SNAPSHOT_SUBJECT_SERVER_OVERRIDE_VPN_AUTO_INVALID",
                    "message": "Virtual VPN-auto overrides require a compatible Xray subject and no server foreign key.",
                }
            )

    servers = state.get("servers")
    if not isinstance(servers, list):
        errors.append(
            {
                "code": "SNAPSHOT_SERVERS_INVALID",
                "message": "Snapshot servers section must be a list.",
            }
        )
        servers = []

    if not errors:
        _validate_references(state, errors)

    subscription_state = state.get("subscription_state")
    if subscription_state is not None:
        try:
            if not isinstance(subscription_state, dict):
                raise ValueError("SUBSCRIPTION_STATE_INVALID")
            normalize_subscription_registry(subscription_state)
        except ValueError:
            errors.append({
                "code": "SNAPSHOT_SUBSCRIPTION_STATE_INVALID",
                "message": "Subscription state or source registry is malformed.",
            })
    if isinstance(subscription_state, dict) and bool(subscription_state.get("url_redacted")):
        warnings.append(
            {
                "code": "SNAPSHOT_SUBSCRIPTION_URL_REDACTED",
                "message": "Subscription URL is redacted; import will not restore it.",
            }
        )

    if not errors:
        try:
            subscription_memberships_for_import(state)
        except ValueError:
            errors.append({
                "code": "SNAPSHOT_SUBSCRIPTION_MEMBERSHIPS_INVALID",
                "message": "Subscription memberships must uniquely link saved sources and active servers.",
            })

    custom_https_proxy_rows = state.get("server_custom_https_proxy")
    if custom_https_proxy_rows is not None and not isinstance(custom_https_proxy_rows, list):
        errors.append(
            {
                "code": "SNAPSHOT_CUSTOM_SERVERS_INVALID",
                "message": "Snapshot custom HTTPS proxy section must be a list.",
            }
        )
        custom_https_proxy_rows = []
    elif not isinstance(custom_https_proxy_rows, list):
        custom_https_proxy_rows = []

    redacted_custom_servers = sum(
        1
        for row in custom_https_proxy_rows
        if isinstance(row, dict) and bool(row.get("credentials_redacted"))
    )
    if redacted_custom_servers:
        warnings.append(
            {
                "code": "SNAPSHOT_CUSTOM_SERVER_CREDENTIALS_REDACTED",
                "message": "Some custom HTTPS proxy credentials are redacted; import will not restore them.",
                "count": redacted_custom_servers,
            }
        )

    unresolved_details = 0
    for subject in subjects:
        if not isinstance(subject, dict):
            continue
        subject_type = str(subject.get("subject_type") or "")
        if _detail_table_for_subject_type(subject_type) and not isinstance(subject.get("detail"), dict):
            unresolved_details += 1
    if unresolved_details:
        warnings.append(
            {
                "code": "SNAPSHOT_SUBJECT_DETAILS_PARTIAL",
                "message": "Some subject detail rows are missing in the snapshot.",
                "count": unresolved_details,
            }
        )

    routing = state.get("routing_global_state")
    if isinstance(routing, dict) and str(routing.get("desired_mode") or "") == "vpn" and not servers:
        warnings.append(
            {
                "code": "SNAPSHOT_VPN_WITHOUT_SERVERS",
                "message": "Routing desired_mode is vpn, but no server inventory rows are present.",
            }
        )

    rules = state.get("rules")
    if not isinstance(rules, dict):
        errors.append(
            {
                "code": "SNAPSHOT_RULES_INVALID",
                "message": "Snapshot rules section must be an object.",
            }
        )
    else:
        metadata = rules.get("metadata_rows", [])
        seen_rules = set()
        if not isinstance(metadata, list):
            metadata = [None]
        for row in metadata:
            if (not isinstance(row, dict) or not isinstance(row.get("ruleset_id"), str)
                    or not row["ruleset_id"] or row["ruleset_id"] in seen_rules
                    or not isinstance(row.get("ruleset_type"), str)):
                errors.append({"code": "SNAPSHOT_RULES_METADATA_INVALID", "message": "Invalid rules metadata."})
                break
            seen_rules.add(row["ruleset_id"])
        content = rules.get("content")
        if not isinstance(content, dict):
            errors.append(
                {
                    "code": "SNAPSHOT_RULES_CONTENT_INVALID",
                    "message": "Snapshot rules content section must be an object.",
                }
            )

    return {
        "ok": not errors,
        "snapshot_version": snapshot.get("snapshot_version"),
        "errors": errors,
        "warnings": warnings,
        "summary": {
            "subjects_count": len(subjects),
            "servers_count": len(servers),
            "modules_count": len(state["modules"]) if isinstance(state.get("modules"), list) else 0,
            "settings_count": len(state["settings"]) if isinstance(state.get("settings"), list) else 0,
        },
        "defaults": {
            "normalize_runtime_state": True,
        },
    }
