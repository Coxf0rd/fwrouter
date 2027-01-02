from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from typing import Any

from fwrouter_api.adapters.runtimes.base import (
    RUNTIME_ID_EXTERNAL_VPN, RUNTIME_ROLE_EXPLICIT_CLIENT,
    RUNTIME_ROLE_VPN_DATAPLANE, external_selection_cache_key,
)
from fwrouter_api.db.connection import db_session
from fwrouter_api.services.external_vpn import normalize_external_runtime_id
from fwrouter_api.services.live_probe_cache import (
    clear_live_probe_cache_for_connection,
    clear_live_probe_cache_matching,
)
from fwrouter_api.services.ui_display_settings_common import (
    _json_dumps,
    _json_loads,
    _normalize_custom_external_systems,
    _slugify_system_id,
)


def _row_to_connection(row: Any) -> dict[str, Any]:
    payload = _json_loads(row["value_json"]) or {}
    normalized = _normalize_custom_external_systems([
        {**payload, "connection_id": row["connection_id"], "system_id": row["system_id"]}
    ])
    item = normalized[0] if normalized else {}
    item["connection_id"] = str(row["connection_id"])
    item["system_id"] = str(row["system_id"])
    item["label"] = str(row["label"] or item.get("label") or row["system_id"])
    item["connection_type"] = str(
        row["connection_type"] or item.get("connection_type") or "external_management"
    )
    item["runtime_type"] = str(row["runtime_type"] or item.get("runtime_type") or "")
    item["replacement_target"] = str(
        row["replacement_target"] or item.get("replacement_target") or ""
    )
    item["location"] = str(row["location"] or item.get("location") or "manual")
    item["address"] = str(row["address"] or item.get("address") or "")
    item["integration_mode"] = str(
        row["integration_mode"] or item.get("integration_mode") or "api_push"
    )
    item["refresh_mode"] = str(row["refresh_mode"] or item.get("refresh_mode") or "on_change")
    item["enabled"] = bool(row["enabled"])
    item["created_at"] = row["created_at"]
    item["updated_at"] = row["updated_at"]
    item["last_seen_at"] = row["last_seen_at"]
    item["custom"] = True
    return item


def _list_external_connections(connection: Any, *, enabled_only: bool) -> list[dict[str, Any]]:
    where = "WHERE enabled = 1" if enabled_only else ""
    rows = connection.execute(
        f"""
        SELECT *
        FROM external_connections
        {where}
        ORDER BY created_at, connection_id
        """
    ).fetchall()
    return [_row_to_connection(row) for row in rows]


def list_external_connections(*, enabled_only: bool = False) -> list[dict[str, Any]]:
    with db_session() as connection:
        return _list_external_connections(connection, enabled_only=enabled_only)


def list_external_connections_for_target(
    target: str, *, enabled_only: bool = True, connection_type: str = RUNTIME_ID_EXTERNAL_VPN,
) -> list[dict[str, Any]]:
    """An unassigned connection never owns a runtime, even if it exposes transparent ports."""
    normalized_target = str(target or "").strip().lower()
    normalized_type = str(connection_type or "").strip().lower()
    if not normalized_target:
        return []
    return [
        item for item in list_external_connections(enabled_only=enabled_only)
        if isinstance(item, dict)
        and str(item.get("connection_type") or "").strip().lower() == normalized_type
        and str(item.get("replacement_target") or "").strip().lower() == normalized_target
    ]


def _get_external_connection(connection: Any, connection_id: str) -> dict[str, Any] | None:
    row = connection.execute(
        "SELECT * FROM external_connections WHERE connection_id = ?",
        (connection_id,),
    ).fetchone()
    return _row_to_connection(row) if row is not None else None


def get_external_connection(connection_id: str) -> dict[str, Any] | None:
    normalized = _slugify_system_id(connection_id)
    if not normalized:
        return None
    with db_session() as connection:
        return _get_external_connection(connection, normalized)


def ingress_owner_kind(item: dict[str, Any] | None) -> str | None:
    from fwrouter_api.services.subject_taxonomy import external_ingress_contract

    if not item or item.get("connection_type") != "external_network_source":
        return None
    config = item.get("collector_config") or {}
    if config.get("accounting_source") or config.get("dns_events_source"):
        return None
    provider = str(item.get("runtime_type") or "").strip().lower()
    contract = external_ingress_contract(provider)
    return str(contract.get("implementation_kind") or provider) if contract else None


def external_connection_preflight() -> dict[str, Any]:
    """Report identity assignments that need operator review before runtime use."""
    with db_session() as connection:
        connection.execute("BEGIN")
        return inspect_external_connections(connection)


def inspect_external_connections(connection: Any) -> dict[str, Any]:
    """Inspect an existing snapshot without opening or modifying another database."""
    from fwrouter_api.services.runtime_adapters import runtime_role_for_replacement_target
    from fwrouter_api.services.subject_taxonomy import EXTERNAL_NETWORK_CLIENT_SUBJECT_TYPE

    connections = _list_external_connections(connection, enabled_only=False)
    rows = connection.execute(
        """SELECT subject_id, implementation_kind, metadata_json FROM subjects
           WHERE subject_type = ? AND is_deleted = 0 ORDER BY subject_id""",
        (EXTERNAL_NETWORK_CLIENT_SUBJECT_TYPE,),
    ).fetchall()
    owners = {item["connection_id"]: ingress_owner_kind(item) for item in connections}
    issues: list[dict[str, str]] = []
    for item in connections:
        connection_id = str(item.get("connection_id") or "").strip()
        normalized_id = _slugify_system_id(connection_id)
        if not normalized_id or normalized_id != connection_id:
            issues.append({
                "code": "EXTERNAL_CONNECTION_ID_INVALID",
                "connection_id": normalized_id or "",
                "resolution": "repair_connection_id",
            })
        if str(item.get("connection_type") or "").strip().lower() == RUNTIME_ID_EXTERNAL_VPN:
            target = str(item.get("replacement_target") or "").strip().lower()
            role = runtime_role_for_replacement_target(target) if target else None
            if role not in {RUNTIME_ROLE_VPN_DATAPLANE, RUNTIME_ROLE_EXPLICIT_CLIENT}:
                issues.append({
                    "code": "EXTERNAL_VPN_TARGET_REQUIRED" if not target else "EXTERNAL_VPN_TARGET_INVALID",
                    "connection_id": normalized_id or "",
                    "resolution": "assign_replacement_target",
                })

    for row in rows:
        try:
            metadata = _json_loads(row["metadata_json"]) or {}
        except (TypeError, ValueError):
            metadata = {}
        connection_id = str(metadata.get("connection_id") or "").strip()
        normalized_id = _slugify_system_id(connection_id)
        if (not normalized_id or normalized_id != connection_id
                or owners.get(connection_id) != row["implementation_kind"]
                or not row["subject_id"].startswith(connection_id + ":")):
            issues.append({
                "code": "EXTERNAL_CLIENT_CONNECTION_INVALID",
                "subject_id": str(row["subject_id"]),
                "resolution": "assign_registered_connection",
            })
    return {"ok": not issues, "issues": issues}


def _selection_cache_binding(item: dict[str, Any] | None) -> tuple[str, str] | None:
    from fwrouter_api.services.runtime_adapters import runtime_role_for_replacement_target

    if (
        item is None
        or not item.get("enabled")
        or str(item.get("connection_type") or "").strip().lower() != RUNTIME_ID_EXTERNAL_VPN
    ):
        return None
    target = str(item.get("replacement_target") or "").strip().lower()
    role = runtime_role_for_replacement_target(target)
    if role not in {RUNTIME_ROLE_VPN_DATAPLANE, RUNTIME_ROLE_EXPLICIT_CLIENT}:
        return None
    return external_selection_cache_key(target, role), role


def _selection_cache_key(item: dict[str, Any] | None) -> str | None:
    binding = _selection_cache_binding(item)
    return binding[0] if binding else None


def _selection_cache_keys_for_visibility(
    connection: Any, previous: object, current: object,
) -> set[str]:
    before = previous if isinstance(previous, dict) else {}
    after = current if isinstance(current, dict) else {}
    identities = before.keys() | after.keys()
    # Legacy data may contain 0. Transparent modules skip only explicit
    # False, while explicit-client runtimes use truthiness.
    changed = {
        RUNTIME_ROLE_VPN_DATAPLANE: {
            key for key in identities if (before.get(key) is False) != (after.get(key) is False)
        },
        RUNTIME_ROLE_EXPLICIT_CLIENT: {
            key for key in identities if bool(before.get(key, True)) != bool(after.get(key, True))
        },
    }
    if not any(changed.values()):
        return set()
    affected = set()
    for item in _list_external_connections(connection, enabled_only=True):
        binding = _selection_cache_binding(item)
        connection_id = normalize_external_runtime_id(item.get("connection_id"))
        if binding and connection_id and connection_id in changed[binding[1]]:
            affected.add(binding[0])
    return affected


def _clear_accounting_cache(*items: dict[str, Any] | None) -> None:
    from fwrouter_api.services.traffic import _traffic_owner_identity

    keys = {"traffic.external_monthly." + _traffic_owner_identity(item) for item in items
            if item and isinstance(item.get("collector_config"), dict)
            and item["collector_config"].get("accounting_source") is True}
    if keys:
        clear_live_probe_cache_matching(keys.__contains__)


def _clear_changed_selection_cache(keys: set[str]) -> None:
    if keys:
        clear_live_probe_cache_matching(keys.__contains__)


def _connection_conflict_target(item: dict[str, Any]) -> str:
    if str(item.get("connection_type") or "") != "external_vpn_module":
        return ""
    return str(item.get("replacement_target") or "").strip().lower()


def _validate_external_vpn_conflict(item: dict[str, Any], *, connection: Any | None = None) -> None:
    if item.get("enabled") is False:
        return
    target = _connection_conflict_target(item)
    if not target:
        return
    connection_id = str(item.get("connection_id") or "")
    enabled = (
        list_external_connections(enabled_only=True) if connection is None
        else _list_external_connections(connection, enabled_only=True)
    )
    for existing in enabled:
        if str(existing.get("connection_id") or "") == connection_id:
            continue
        if _connection_conflict_target(existing) == target:
            from fwrouter_api.services.ui_display_settings_common import ExternalConnectionValidationError

            raise ExternalConnectionValidationError(
                "EXTERNAL_VPN_MODULE_TARGET_CONFLICT",
                "Only one active external VPN module can own one replacement target.",
                {"replacement_target": "conflict"},
            )


_AUDITED_CONFIG_FIELDS = (
    "system_id", "label", "connection_type", "location", "address", "runtime_type",
    "replacement_target", "capabilities", "endpoints", "integration_mode",
    "refresh_mode", "collector_config", "description", "enabled",
)
_REGISTRY_AUDIT_CODE = "external_connection.registry_changed"


def collection_identity(item: dict[str, Any] | None) -> str | None:
    """Bind a response to its source, independent of labels and heartbeat timestamps."""
    if item is None:
        return None
    data = {field: item.get(field) for field in (
        "connection_id", "created_at", "connection_type", "enabled", "runtime_type",
        "replacement_target", "location", "address", "endpoints", "capabilities",
        "collector_config", "integration_mode", "refresh_mode",
    )}
    return hashlib.sha256(_json_dumps(data).encode()).hexdigest()


def _audit_registry_change(
    connection: Any, connection_id: str, *, action: str, changed_fields: list[str] | None = None,
) -> None:
    from fwrouter_api.services.event_contract import current_event_context, isolated_event_context
    from fwrouter_api.services.events import create_event_context, write_audit_event

    reference = "external-connection:" + hashlib.sha256(connection_id.encode("utf-8")).hexdigest()
    details: dict[str, Any] = {"entity_type": "external_connection"}
    if changed_fields is not None:
        details["changed_fields"] = changed_fields
    # Carry request correlation, not an ambient raw connection or runtime ID.
    with isolated_event_context(request_id=current_event_context().get("request_id")):
        write_audit_event(
            actor=None,
            source="external_connections_registry",
            action=action,
            event_code=_REGISTRY_AUDIT_CODE,
            legacy_event_type=_REGISTRY_AUDIT_CODE,
            entity_type="external_connection",
            entity_id=reference,
            context=create_event_context(entity_id=reference),
            details=details,
            connection=connection,
        )


def upsert_external_connection_record(
    item: dict[str, Any], *, expected_config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """When supplied, require the config used for validation. An empty dict means create only."""
    connection_id = _slugify_system_id(item.get("connection_id"))
    if not connection_id:
        from fwrouter_api.services.ui_display_settings_common import ExternalConnectionValidationError

        raise ExternalConnectionValidationError(
            "INVALID_EXTERNAL_CONNECTION_ID",
            "External connection id is required.",
            {"connection_id": "required"},
        )
    normalized = _normalize_custom_external_systems([item])
    if not normalized:
        from fwrouter_api.services.ui_display_settings_common import ExternalConnectionValidationError

        raise ExternalConnectionValidationError(
            "INVALID_EXTERNAL_CONNECTION",
            "External connection payload failed validation.",
            {"connection_id": "required"},
        )
    stored = dict(normalized[0])
    stored["connection_id"] = connection_id
    stored["system_id"] = _slugify_system_id(stored.get("system_id") or connection_id)
    stored["enabled"] = item.get("enabled", True) is not False
    if stored.get("connection_type") == RUNTIME_ID_EXTERNAL_VPN and not stored.get("replacement_target"):
        from fwrouter_api.services.ui_display_settings_common import ExternalConnectionValidationError

        raise ExternalConnectionValidationError(
            "INVALID_EXTERNAL_CONNECTION", "Select the runtime to replace.", {"replacement_target": "required"},
        )
    _validate_external_vpn_conflict(stored)
    accounting_config = stored.get("collector_config")
    dns_observer = isinstance(accounting_config, dict) and accounting_config.get("dns_events_source") is True
    if dns_observer:
        from fwrouter_api.adapters.dns_events import dns_endpoint
        from fwrouter_api.services.ui_display_settings_common import ExternalConnectionValidationError

        try:
            dns_endpoint(stored)
        except (ValueError, OSError) as exc:
            raise ExternalConnectionValidationError(
                "INVALID_EXTERNAL_CONNECTION", "Invalid DNS observation source.",
                {"collector_config.dns_events_source": "invalid_dns_observer"},
            ) from exc
    if isinstance(accounting_config, dict) and accounting_config.get("accounting_source"):
        from fwrouter_api.services.ui_display_settings_common import ExternalConnectionValidationError

        if (
            not stored["enabled"]
            or stored.get("connection_type") != "external_network_source"
            or stored.get("integration_mode") != "http_poll"
            or stored.get("refresh_mode") != "interval"
            or not accounting_config.get("apply_traffic")
        ):
            raise ExternalConnectionValidationError(
                "INVALID_TRAFFIC_ACCOUNTING_OWNER",
                "Accounting source requires an enabled interval HTTP external network source with traffic ingestion enabled.",
                {"collector_config.accounting_source": "invalid_owner"},
            )
        from fwrouter_api.adapters.metrics import accounting_endpoint

        try:
            raw = item.get("collector_config") or item.get("collector") or {}
            config = {**accounting_config, "timeout_seconds": raw.get("timeout_seconds", 5)}
            accounting_endpoint(str(stored.get("runtime_type") or ""), config)
        except ValueError as exc:
            raise ExternalConnectionValidationError(
                "INVALID_TRAFFIC_ACCOUNTING_OWNER", str(exc),
                {"collector_config.accounting_source": "invalid_endpoint"},
            ) from exc
    with db_session() as connection:
        # Keep the early validation order, then serialize claims and their writes.
        connection.execute("BEGIN IMMEDIATE")
        _validate_external_vpn_conflict(stored, connection=connection)
        previous = _get_external_connection(connection, connection_id)
        if expected_config is not None and (
            bool(previous) != bool(expected_config)
            or (previous and any(
                previous.get(field) != expected_config.get(field)
                for field in ("connection_id", "created_at", *_AUDITED_CONFIG_FIELDS)
            ))
        ):
            from fwrouter_api.services.ui_display_settings_common import ExternalConnectionValidationError

            raise ExternalConnectionValidationError(
                "EXTERNAL_CONNECTION_CHANGED",
                "Connection changed while editing. Reload before retrying.",
                {"connection_id": "conflict"},
            )
        target = stored.get("replacement_target")
        if (stored.get("connection_type") == RUNTIME_ID_EXTERNAL_VPN and target
                and (not previous or previous.get("replacement_target") != target
                     or previous.get("connection_type") != RUNTIME_ID_EXTERNAL_VPN)):
            from fwrouter_api.services.runtime_adapters import runtime_role_for_replacement_target
            from fwrouter_api.services.ui_display_settings_common import ExternalConnectionValidationError

            if runtime_role_for_replacement_target(target) not in {
                RUNTIME_ROLE_VPN_DATAPLANE, RUNTIME_ROLE_EXPLICIT_CLIENT,
            }:
                raise ExternalConnectionValidationError(
                    "INVALID_EXTERNAL_CONNECTION",
                    "External runtime target is not registered.",
                    {"replacement_target": "unsupported"},
                )
        if dns_observer and stored["enabled"] and any(
            other["connection_id"] != connection_id
            and (other.get("collector_config") or {}).get("dns_events_source") is True
            for other in _list_external_connections(connection, enabled_only=True)
        ):
            raise ExternalConnectionValidationError(
                "DNS_EVENTS_OWNER_CONFLICT", "Only one DNS observation source can be enabled.",
                {"collector_config.dns_events_source": "owner_conflict"},
            )
        if isinstance(accounting_config, dict) and accounting_config.get("accounting_source") is True:
            candidates = connection.execute(
                "SELECT value_json FROM external_connections WHERE enabled = 1 AND connection_id != ?",
                (connection_id,),
            ).fetchall()
            if any((_json_loads(row["value_json"]) or {}).get("collector_config", {}).get("accounting_source") is True
                   for row in candidates):
                raise ExternalConnectionValidationError(
                    "TRAFFIC_ACCOUNTING_OWNER_CONFLICT",
                    "Only one external connection can own traffic accounting.",
                    {"collector_config.accounting_source": "owner_conflict"},
                )
        connection.execute(
            """
            INSERT INTO external_connections (
                connection_id, system_id, label, connection_type, runtime_type,
                replacement_target, location, address, integration_mode, refresh_mode,
                enabled, value_json, created_at, updated_at, last_seen_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, ?)
            ON CONFLICT(connection_id) DO UPDATE SET
                system_id = excluded.system_id,
                label = excluded.label,
                connection_type = excluded.connection_type,
                runtime_type = excluded.runtime_type,
                replacement_target = excluded.replacement_target,
                location = excluded.location,
                address = excluded.address,
                integration_mode = excluded.integration_mode,
                refresh_mode = excluded.refresh_mode,
                enabled = excluded.enabled,
                value_json = excluded.value_json,
                updated_at = CURRENT_TIMESTAMP,
                last_seen_at = COALESCE(excluded.last_seen_at, external_connections.last_seen_at)
            """,
            (
                connection_id,
                stored["system_id"],
                stored["label"],
                stored["connection_type"],
                stored["runtime_type"],
                stored["replacement_target"],
                stored["location"],
                stored["address"],
                stored["integration_mode"],
                stored["refresh_mode"],
                1 if stored["enabled"] else 0,
                _json_dumps(stored),
                datetime.now(timezone.utc).replace(tzinfo=None).isoformat(sep=" ", timespec="microseconds"),
                item.get("last_seen_at"),
            ),
        )
        connection.execute(
            """
            INSERT INTO external_connection_generated_state (connection_id, state_json, updated_at)
            VALUES (?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(connection_id) DO UPDATE SET
                state_json = excluded.state_json,
                updated_at = CURRENT_TIMESTAMP
            """,
            (
                connection_id,
                _json_dumps(
                    {
                        "connection_id": connection_id,
                        "system_id": stored["system_id"],
                        "connection_type": stored["connection_type"],
                        "runtime_type": stored["runtime_type"],
                        "replacement_target": stored["replacement_target"],
                        "integration_mode": stored["integration_mode"],
                        "refresh_mode": stored["refresh_mode"],
                        "collector": f"external_connection:{connection_id}",
                    }
                ),
            ),
        )
        # Compare the same persisted projection on both sides of the write.
        current = _get_external_connection(connection, connection_id)
        if current is None:
            raise RuntimeError("External connection missing after upsert.")
        changed_fields = []
        if previous is None:
            _audit_registry_change(connection, connection_id, action="external_connection_created")
        else:
            changed_fields = [
                field for field in _AUDITED_CONFIG_FIELDS if previous.get(field) != current.get(field)
            ]
            if changed_fields:
                _audit_registry_change(
                    connection, connection_id, action="external_connection_updated",
                    changed_fields=changed_fields,
                )
    if collection_identity(previous) != collection_identity(current):
        from fwrouter_api.services.external_collectors import clear_external_connection_collector_state

        clear_external_connection_collector_state(connection_id)
        _clear_accounting_cache(previous, current)
    if previous is None or changed_fields:
        _clear_changed_selection_cache({
            key for item in (previous, current) if (key := _selection_cache_key(item)) is not None
        })
    clear_live_probe_cache_for_connection(connection_id)
    return current


def delete_external_connection_record(connection_id: str) -> bool:
    normalized = _slugify_system_id(connection_id)
    if not normalized or normalized != connection_id:
        return False
    with db_session() as connection:
        connection.execute("BEGIN IMMEDIATE")
        previous = _get_external_connection(connection, normalized)
        deleted = connection.execute(
            """
            DELETE FROM external_connections
            WHERE connection_id = ?
            """,
            (normalized,),
        ).rowcount
        if deleted:
            _audit_registry_change(connection, normalized, action="external_connection_deleted")
    if deleted:
        key = _selection_cache_key(previous)
        if key is not None:
            _clear_changed_selection_cache({key})
        from fwrouter_api.services.external_collectors import clear_external_connection_collector_state

        clear_external_connection_collector_state(normalized)
        _clear_accounting_cache(previous)
    clear_live_probe_cache_for_connection(normalized)
    return bool(deleted)


def mark_external_connection_seen(
    connection_id: str,
    *,
    details: dict[str, Any] | None = None,
    expected_identity: str | None = None,
) -> bool | None:
    normalized = _slugify_system_id(connection_id)
    failure = False if expected_identity is not None else None
    if not normalized:
        return failure
    with db_session() as connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            "SELECT * FROM external_connections WHERE connection_id = ?",
            (normalized,),
        ).fetchone()
        if row is None:
            return failure
        if expected_identity is not None and collection_identity(_row_to_connection(row)) != expected_identity:
            return False
        payload = _json_loads(row["value_json"])
        if payload is None:
            return failure
        if details:
            payload["last_event"] = dict(details)
            updated = connection.execute(
                """
                UPDATE external_connections
                SET value_json = ?, last_seen_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP
                WHERE connection_id = ?
                """,
                (_json_dumps(payload), normalized),
            )
        else:
            updated = connection.execute(
                """
                UPDATE external_connections
                SET last_seen_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP
                WHERE connection_id = ?
                """,
                (normalized,),
            )
        changed = updated.rowcount > 0
    if changed:
        clear_live_probe_cache_for_connection(normalized)
    # Preserve the historical heartbeat API. A successful heartbeat returns None.
    # False is reserved for a missing or identity-mismatched record so callers
    # that opt into the identity fence can fail closed.
    return None if changed else False


def get_external_connection_generated_state(connection_id: str) -> dict[str, Any] | None:
    connection = get_external_connection(connection_id)
    if not connection:
        return None
    with db_session() as db:
        row = db.execute(
            """
            SELECT state_json, updated_at
            FROM external_connection_generated_state
            WHERE connection_id = ?
            """,
            (connection["connection_id"],),
        ).fetchone()
    if row is None:
        return None
    state = _json_loads(row["state_json"]) or {}
    state["updated_at"] = row["updated_at"]
    return state


def upsert_external_connection_generated_state(connection_id: str, state: dict[str, Any]) -> dict[str, Any]:
    connection = get_external_connection(connection_id)
    if not connection:
        from fwrouter_api.services.ui_display_settings_common import ExternalConnectionValidationError

        raise ExternalConnectionValidationError(
            "EXTERNAL_CONNECTION_NOT_FOUND",
            "External connection is not registered.",
            {"connection_id": "not_found"},
        )
    payload = dict(state)
    payload["connection_id"] = connection["connection_id"]
    with db_session() as db:
        db.execute(
            """
            INSERT INTO external_connection_generated_state (connection_id, state_json, updated_at)
            VALUES (?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(connection_id) DO UPDATE SET
                state_json = excluded.state_json,
                updated_at = CURRENT_TIMESTAMP
            """,
            (connection["connection_id"], _json_dumps(payload)),
        )
    clear_live_probe_cache_for_connection(connection["connection_id"])
    return get_external_connection_generated_state(connection["connection_id"]) or payload
