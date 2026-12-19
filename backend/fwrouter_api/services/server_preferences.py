from __future__ import annotations

import json as json
from typing import Any

from fwrouter_api.db.connection import db_session
from fwrouter_api.adapters.xray_common import xray_writer_guard
from fwrouter_api.services.events import write_audit_event
from fwrouter_api.services.auto_eligibility import (
    auto_eligible_sql,
    exclusive_pool_sql,
    provider_internal_member_sql,
    provider_managed_legacy_sql,
    server_is_in_exclusive_pool,
)
from fwrouter_api.services.subject_taxonomy import explicit_external_client_allows_virtual_vpn_auto as explicit_external_client_allows_virtual_vpn_auto


VIRTUAL_XRAY_VPN_AUTO_SERVER_ID = "virtual:xray:vpn-auto"
MANUAL_SERVER_TTL_HOURS = 24
GLOBAL_FIXED_SERVER_TTL_HOURS = 24


from fwrouter_api.services.server_global_selection import _validate_global_fixed_server
from fwrouter_api.services.server_inventory import list_servers


def _unique_server_ids(server_ids: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []

    for server_id in server_ids:
        normalized = str(server_id or "").strip()
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        result.append(normalized)

    return result


def _reconcile_mihomo_after_server_preferences(
    *,
    enabled: bool,
) -> dict[str, Any] | None:
    if not enabled:
        return None

    from fwrouter_api.services.mihomo_config import reconcile_mihomo_runtime

    return dict(reconcile_mihomo_runtime() or {})


def _preference_server_summary(server: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(server, dict):
        return None

    preferences = server.get("preferences") if isinstance(server.get("preferences"), dict) else {}
    ping = server.get("ping") if isinstance(server.get("ping"), dict) else {}

    return {
        "server_id": server.get("server_id"),
        "server_name": server.get("server_name"),
        "provider_name": server.get("provider_name"),
        "inventory_state": server.get("inventory_state"),
        "preferences": {
            "vpn_auto": bool(preferences.get("vpn_auto")),
            "vpn_auto_priority": int(preferences.get("vpn_auto_priority") or 0),
            "vpn_auto_priority_origin": preferences.get("vpn_auto_priority_origin") or "legacy",
            "global_list": bool(preferences.get("global_list", True)),
            "remembered_until": preferences.get("remembered_until"),
            "manually_deleted_at": preferences.get("manually_deleted_at"),
        },
        "ping": {
            "status": ping.get("status"),
            "last_ping_ms": ping.get("last_ping_ms"),
            "checked_at": ping.get("checked_at"),
            "checked_by": ping.get("checked_by"),
            "error_code": ping.get("error_code"),
            "error_message": ping.get("error_message"),
        },
    }


def _preference_server_summaries(servers: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        summary
        for summary in (_preference_server_summary(server) for server in servers)
        if summary is not None
    ]


def _fixed_workflow_pending(connection: Any) -> bool:
    from fwrouter_api.services.xray_vpn_auto_pending import _load_row

    pending = _load_row(connection)
    workflow = pending.get("workflow") if isinstance(pending, dict) else None
    return bool(
        isinstance(pending, dict) and pending.get("pending") is True
        and isinstance(workflow, dict) and workflow.get("kind") == "global_fixed_server"
    )


def _normalize_vpn_auto_priority(value: Any) -> tuple[bool, int | None, str | None]:
    if isinstance(value, bool) or not isinstance(value, int):
        return False, None, "vpn_auto_priority must be an integer between -1 and 5."
    if value < -1 or value > 5:
        return False, None, "vpn_auto_priority must be between -1 and 5."
    return True, value, None


def _preference_target_error(connection: Any, server_id: str) -> dict[str, Any] | None:
    row = connection.execute(
        f"""SELECT s.inventory_state, COALESCE(p.manually_deleted_at, '') AS manually_deleted_at,
                   ({provider_managed_legacy_sql()}) AS provider_managed_legacy,
                   ({provider_internal_member_sql()}) AS provider_internal_member
            FROM servers s LEFT JOIN server_preferences p ON p.server_id=s.server_id
            WHERE s.server_id=?""",
        (server_id,),
    ).fetchone()
    if row is None or str(row["inventory_state"] or "") != "active":
        return {"error_code": "SERVER_NOT_FOUND_OR_INACTIVE", "error_message": f"Server is not active in full inventory: {server_id}"}
    if row["provider_managed_legacy"] or row["provider_internal_member"]:
        return {"error_code": "SERVER_PROVIDER_MANAGED" if row["provider_managed_legacy"] else "SERVER_INTERNAL_MEMBER",
                "error_message": "Server is not an independent selectable target."}
    if row["manually_deleted_at"]:
        return {"error_code": "SERVER_MANUALLY_DELETED", "error_message": f"Server is manually deleted: {server_id}"}
    return None


def _configured_auto_intent_is_editable(connection: Any, server_id: str) -> bool:
    """Ordinary servers keep configured Auto intent outside an exclusive pool."""
    if server_is_in_exclusive_pool(connection, server_id):
        return True
    provider_root = connection.execute(
        "SELECT 1 FROM provider_bindings WHERE logical_server_id=? AND enabled=1 LIMIT 1",
        (server_id,),
    ).fetchone()
    return provider_root is None


_AUTO_FIELDS = ("vpn_auto", "vpn_auto_priority", "vpn_auto_priority_origin")
_PREFERENCE_FIELDS = (*_AUTO_FIELDS, "global_list")


def _preference_snapshot(connection: Any, server_id: str) -> dict[str, Any]:
    """Read one authorized target, including only public manual ping fields."""
    row = connection.execute(
        """SELECT s.server_id, s.server_name, s.provider_name, s.inventory_state,
                  p.vpn_auto, p.vpn_auto_priority, p.vpn_auto_priority_origin,
                  p.global_list, p.remembered_until, p.manually_deleted_at,
                  ps.manual_status, ps.manual_ping_ms, ps.manual_checked_at,
                  ps.manual_checked_by, ps.manual_error_code, ps.manual_error_message
           FROM servers s
           LEFT JOIN server_preferences p ON p.server_id = s.server_id
           LEFT JOIN server_ping_state ps ON ps.server_id = s.server_id
           WHERE s.server_id = ?""",
        (server_id,),
    ).fetchone()
    return {
        "server_id": row["server_id"],
        "server_name": row["server_name"],
        "provider_name": row["provider_name"],
        "inventory_state": row["inventory_state"],
        "preferences": {
            "vpn_auto": bool(row["vpn_auto"]),
            "vpn_auto_priority": int(row["vpn_auto_priority"] or 0),
            "vpn_auto_priority_origin": row["vpn_auto_priority_origin"] or "legacy",
            "global_list": bool(row["global_list"]) if row["global_list"] is not None else True,
            "remembered_until": row["remembered_until"],
            "manually_deleted_at": row["manually_deleted_at"],
        },
        "ping": {
            "status": row["manual_status"] or "unknown",
            "last_ping_ms": row["manual_ping_ms"],
            "checked_at": row["manual_checked_at"],
            "checked_by": row["manual_checked_by"],
            "error_code": row["manual_error_code"],
            "error_message": row["manual_error_message"],
        },
    }


def _auto_postimage(
    base: dict[str, Any], enabled: bool | None, priority: int | None, *, legacy: bool,
) -> dict[str, Any]:
    auto = base["vpn_auto"]
    number = base["vpn_auto_priority"]
    origin = base["vpn_auto_priority_origin"]
    # Older clients echoed the unedited priority with their membership toggle.
    echo = legacy and enabled is not None and priority == number
    if priority is not None and not echo:
        number, origin = priority, "manual"
    elif enabled is True and not auto and number == 0 and origin != "manual":
        number, origin = 1, "auto"
    elif enabled is False and number == 1 and origin == "auto":
        number = 0
    return {
        "vpn_auto": auto if enabled is None else enabled,
        "vpn_auto_priority": number,
        "vpn_auto_priority_origin": origin,
    }


def update_server_preferences(
    server_id: str,
    *,
    vpn_auto: bool | None = None,
    vpn_auto_priority: int | None = None,
    global_list: bool | None = None,
    expected_preferences: dict[str, Any] | None = None,
    reconcile_mihomo: bool = True,
    reconcile_after_preferences: Any = None,
    requested_by: str = "api",
) -> dict[str, Any]:
    """Update user-visible preferences for one active server.

    vpn_auto and global_list both affect generated Mihomo selector/runtime
    shape. Any change to either may require config reconcile.
    """

    normalized_server_id = str(server_id or "").strip()

    def rejected(error_code: str, error_message: str, **details: Any) -> dict[str, Any]:
        return {
            "ok": False, "changed": False, "changed_fields": [],
            "server_id": normalized_server_id, "requested_by": requested_by,
            "server": None, "mihomo_reconcile": None,
            "error_code": error_code, "error_message": error_message, **details,
        }

    if not normalized_server_id:
        return rejected("SERVER_ID_EMPTY", "Server id is empty.")
    auto_requested = vpn_auto is not None or vpn_auto_priority is not None
    if not auto_requested and global_list is None:
        return rejected("SERVER_PREFERENCES_EMPTY", "Provide at least one preference.")
    if vpn_auto_priority is not None:
        valid, _, error = _normalize_vpn_auto_priority(vpn_auto_priority)
        if not valid:
            return rejected("VPN_AUTO_PRIORITY_INVALID", error or "Invalid priority.")

    protected = expected_preferences is not None
    if protected:
        required = set(_AUTO_FIELDS) if auto_requested else set()
        if global_list is not None:
            required.add("global_list")
        if (not isinstance(expected_preferences, dict) or set(expected_preferences) != required
                or any(value is not None and type(value) is not bool for value in (vpn_auto, global_list))
                or any(type(expected_preferences[k]) is not bool for k in required & {"global_list", "vpn_auto"})
                or (auto_requested and (
                    not _normalize_vpn_auto_priority(expected_preferences["vpn_auto_priority"])[0]
                    or expected_preferences["vpn_auto_priority_origin"] not in ("manual", "auto", "legacy")
                ))):
            return rejected("SERVER_PREFERENCES_EXPECTED_INVALID", "Invalid preference precondition.")

    with xray_writer_guard(timeout_seconds=5.0), db_session() as connection:
        from fwrouter_api.services.vpn_auto_selection_state import (
            advance_selection_revision, selection_pool_signature,
        )
        connection.execute("BEGIN IMMEDIATE")
        target_error = _preference_target_error(connection, normalized_server_id)
        if target_error:
            return rejected(**target_error)
        server = _preference_snapshot(connection, normalized_server_id)
        previous_value = {key: server["preferences"][key] for key in _PREFERENCE_FIELDS}
        base = expected_preferences if protected else previous_value
        groups = []
        if auto_requested:
            groups.append(("vpn_auto", _auto_postimage(base, vpn_auto, vpn_auto_priority, legacy=not protected)))
        if global_list is not None:
            groups.append(("global_list", {"global_list": global_list}))

        # Check each independent group before the first write. A complete match
        # of its intended result is idempotent, including the priority origin.
        changes = {}
        for group, target in groups:
            actual = {key: previous_value[key] for key in target}
            if actual == target:
                continue
            if any(actual[key] != base[key] for key in target):
                return rejected(
                    "SERVER_PREFERENCES_CONFLICT", "The edited preference group changed.",
                    conflict_group=group, server=server,
                )
            changes.update({key: value for key, value in target.items() if actual[key] != value})

        if not changes:
            return {
                "ok": True, "changed": False, "changed_fields": [],
                "requested_by": requested_by, "server_id": normalized_server_id,
                "server": server, "mihomo_reconcile": None, "error_code": None, "error_message": None,
            }
        if _fixed_workflow_pending(connection):
            return rejected("FIXED_WORKFLOW_PENDING",
                            "Server preferences are locked by the active fixed-server workflow.", server=server)
        auto_changed = any(key in changes for key in _AUTO_FIELDS)
        if auto_changed and not _configured_auto_intent_is_editable(connection, normalized_server_id):
            return rejected("VPN_AUTO_EXCLUSIVE_SOURCE",
                            "This server is outside the active exclusive vpn-auto source.", server=server)

        pool_before = selection_pool_signature(connection)
        xray_eligible_ids_before = _eligible_vpn_auto_server_ids(connection) if auto_changed else None
        changed_fields = [key for key in _PREFERENCE_FIELDS if key in changes]
        assignments = ", ".join(f"{key} = ?" for key in changed_fields)
        connection.execute(
            "INSERT OR IGNORE INTO server_preferences (server_id) VALUES (?)",
            (normalized_server_id,),
        )
        connection.execute(
            f"UPDATE server_preferences SET {assignments}, updated_at = CURRENT_TIMESTAMP WHERE server_id = ?",
            (*[changes[key] for key in changed_fields], normalized_server_id),
        )
        server = _preference_snapshot(connection, normalized_server_id)
        new_value = {key: server["preferences"][key] for key in _PREFERENCE_FIELDS}
        if previous_value != new_value:
            write_audit_event(
                actor=requested_by,
                actor_attribution="caller_supplied",
                source="api",
                action="preferences_changed",
                event_code="server.preferences_changed",
                entity_type="server",
                entity_id=normalized_server_id,
                previous_value=previous_value,
                new_value=new_value,
                details={"changed_fields": sorted(set(changed_fields))},
                connection=connection,
            )

        effective_pool_changed = selection_pool_signature(connection) != pool_before
        xray_eligible_ids_changed = (
            xray_eligible_ids_before is not None
            and _eligible_vpn_auto_server_ids(connection) != xray_eligible_ids_before
        )
        if effective_pool_changed:
            advance_selection_revision(connection)
        if effective_pool_changed and xray_eligible_ids_changed:
            from fwrouter_api.services.xray_vpn_auto_pending import mark_xray_vpn_auto_pending

            mark_xray_vpn_auto_pending(connection, trigger="server_preferences")

    eligibility_changed = effective_pool_changed
    membership_or_eligibility_changed = eligibility_changed or "global_list" in changed_fields
    reconcile_callback = reconcile_after_preferences or _reconcile_mihomo_after_server_preferences
    mihomo_reconcile = (
        reconcile_callback(enabled=True)
        if reconcile_mihomo and membership_or_eligibility_changed
        else None
    )
    auto_select = None
    if eligibility_changed:
        auto_select = _maybe_reselect_vpn_auto_after_membership_change(
            reason="vpn_auto_membership_changed",
        )
    from fwrouter_api.services.xray_vpn_auto_pending import get_xray_vpn_auto_pending_state
    xray_pending = (
        get_xray_vpn_auto_pending_state()
        if xray_eligible_ids_changed and eligibility_changed
        else None
    )

    if mihomo_reconcile is not None and not mihomo_reconcile.get("ok", False):
        return {
            "ok": False,
            "changed": True,
            "changed_fields": changed_fields,
            "requested_by": requested_by,
            "server_id": normalized_server_id,
            "server": server,
            "mihomo_reconcile": mihomo_reconcile,
            "auto_select": auto_select,
            "xray_vpn_auto_reconcile": xray_pending,
            "error_code": "MIHOMO_RECONCILE_FAILED",
            "error_message": "Server preferences were updated, but Mihomo runtime reconcile failed.",
        }

    return {
        "ok": True,
        "changed": True,
        "changed_fields": changed_fields,
        "requested_by": requested_by,
        "server_id": normalized_server_id,
        "server": server,
        "mihomo_reconcile": mihomo_reconcile,
        "auto_select": auto_select,
        "xray_vpn_auto_reconcile": xray_pending,
        "error_code": None,
        "error_message": None,
    }


def _eligible_vpn_auto_server_ids(connection: Any) -> list[str]:
    rows = connection.execute(
        f"""
        SELECT p.server_id
        FROM server_preferences p
        JOIN servers s ON s.server_id = p.server_id
        WHERE {auto_eligible_sql(server_alias="s", preferences_alias="p")}
        ORDER BY p.server_id
        """
    ).fetchall()
    return [str(row["server_id"]) for row in rows]


def _current_vpn_auto_server_ids() -> list[str]:
    with db_session() as connection:
        return _eligible_vpn_auto_server_ids(connection)


def _maybe_reselect_vpn_auto_after_membership_change(
    *,
    reason: str,
) -> dict[str, Any]:
    from fwrouter_api.services.selector import get_vpn_auto_state, select_vpn_auto_server

    state = get_vpn_auto_state()
    if str(state.get("server_mode") or "auto") != "auto":
        return {
            "ok": True,
            "triggered": False,
            "status": "skipped_not_auto_mode",
            "state": state,
        }

    if int(state.get("auto_selectable_candidates_count") or 0) <= 0:
        return {
            "ok": False,
            "triggered": False,
            "status": "vpn_auto_no_auto_selectable_candidates_last_good_retained",
            "error_code": "VPN_AUTO_NO_ELIGIBLE_ALTERNATIVE",
            "last_good_retained": True,
            "state": get_vpn_auto_state(),
        }

    if bool(state.get("active_auto_server_valid")):
        return {
            "ok": True,
            "triggered": False,
            "status": "active_auto_server_still_valid",
            "state": state,
        }

    selector_result = select_vpn_auto_server(
        apply=True,
        check_on_demand=True,
        exclude_active=bool(state.get("active_auto_server_id")),
        reason=reason,
        post_check=True,
        origin="server_preferences",
    )
    return {
        "ok": bool(selector_result.get("ok")),
        "triggered": True,
        "status": "reselected" if selector_result.get("ok") else "no_working_candidates",
        "selector": selector_result,
        "state": get_vpn_auto_state(),
    }


def replace_vpn_auto_servers(
    server_ids: list[str],
    *,
    reconcile_mihomo: bool = True,
    reconcile_after_preferences: Any = None,
    requested_by: str = "api",
) -> dict[str, Any]:
    """Replace the whole vpn-auto membership with an explicit server list."""

    normalized_server_ids = _unique_server_ids(server_ids)
    invalid_servers: list[dict[str, Any]] = []

    for server_id in normalized_server_ids:
        validation = _validate_global_fixed_server(server_id)
        if not validation["ok"]:
            invalid_servers.append(
                {
                    "server_id": server_id,
                    "error_code": validation["error_code"],
                    "error_message": validation["error_message"],
                    "server": validation["server"],
                }
            )

    if invalid_servers:
        return {
            "ok": False,
            "changed": False,
            "requested_by": requested_by,
            "server_ids": normalized_server_ids,
            "invalid_servers": invalid_servers,
            "vpn_auto_servers": _preference_server_summaries(list_servers(inventory_state="active", vpn_auto=True, limit=1000)),
            "mihomo_reconcile": None,
            "error_code": "VPN_AUTO_SERVER_INVALID",
            "error_message": "One or more requested vpn-auto servers are invalid.",
        }

    with db_session() as connection:
        out_of_scope = [
            server_id for server_id in normalized_server_ids
            if not server_is_in_exclusive_pool(connection, server_id)
        ]
    if out_of_scope:
        return {
            "ok": False,
            "changed": False,
            "requested_by": requested_by,
            "server_ids": normalized_server_ids,
            "invalid_servers": [
                {"server_id": server_id, "error_code": "VPN_AUTO_EXCLUSIVE_SOURCE"}
                for server_id in out_of_scope
            ],
            "vpn_auto_servers": _preference_server_summaries(list_servers(inventory_state="active", vpn_auto=True, limit=1000)),
            "mihomo_reconcile": None,
            "error_code": "VPN_AUTO_EXCLUSIVE_SOURCE",
            "error_message": "Requested servers must belong to the active exclusive vpn-auto source.",
        }

    current_server_ids = _current_vpn_auto_server_ids()
    if set(current_server_ids) == set(normalized_server_ids):
        vpn_auto_servers = list_servers(inventory_state="active", vpn_auto=True, limit=1000)
        return {
            "ok": True,
            "changed": False,
            "requested_by": requested_by,
            "server_ids": normalized_server_ids,
            "current_server_ids": current_server_ids,
            "vpn_auto_count": len(vpn_auto_servers),
            "vpn_auto_servers": _preference_server_summaries(vpn_auto_servers),
            "mihomo_reconcile": None,
            "error_code": None,
            "error_message": None,
        }

    with xray_writer_guard(timeout_seconds=5.0), db_session() as connection:
        from fwrouter_api.services.vpn_auto_selection_state import (
            advance_selection_revision, selection_pool_signature,
        )
        if _fixed_workflow_pending(connection):
            return {
                "ok": False,
                "changed": False,
                "requested_by": requested_by,
                "server_ids": normalized_server_ids,
                "current_server_ids": current_server_ids,
                "vpn_auto_count": len(current_server_ids),
                "vpn_auto_servers": _preference_server_summaries(
                    list_servers(inventory_state="active", vpn_auto=True, limit=1000),
                ),
                "mihomo_reconcile": None,
                "error_code": "FIXED_WORKFLOW_PENDING",
                "error_message": "VPN-auto membership is locked by the active fixed-server workflow.",
            }
        current_invalid = [
            {"server_id": server_id, **error}
            for server_id in normalized_server_ids
            if (error := _preference_target_error(connection, server_id)) is not None
        ]
        current_out_of_scope = [
            server_id for server_id in normalized_server_ids
            if not server_is_in_exclusive_pool(connection, server_id)
        ]
        if current_invalid or current_out_of_scope:
            invalid = current_invalid + [
                {"server_id": server_id, "error_code": "VPN_AUTO_EXCLUSIVE_SOURCE"}
                for server_id in current_out_of_scope
            ]
            return {
                "ok": False,
                "changed": False,
                "requested_by": requested_by,
                "server_ids": normalized_server_ids,
                "invalid_servers": invalid,
                "vpn_auto_servers": _preference_server_summaries(list_servers(inventory_state="active", vpn_auto=True, limit=1000)),
                "mihomo_reconcile": None,
                "error_code": "VPN_AUTO_EXCLUSIVE_SOURCE" if current_out_of_scope else "VPN_AUTO_SERVER_INVALID",
                "error_message": "Requested servers changed eligibility or left the active exclusive source before the update.",
            }
        pool_before = selection_pool_signature(connection)
        old_eligible_rows = connection.execute(
            f"""
            SELECT p.server_id
            FROM server_preferences p
            JOIN servers s ON s.server_id = p.server_id
            WHERE {auto_eligible_sql(server_alias="s", preferences_alias="p")}
            ORDER BY p.server_id
            """
        ).fetchall()
        old_eligible_ids = [str(row["server_id"]) for row in old_eligible_rows]
        old_rows = connection.execute(
            f"""SELECT p.server_id FROM server_preferences p JOIN servers s ON s.server_id=p.server_id
                WHERE p.vpn_auto = 1 AND {exclusive_pool_sql('s')} ORDER BY p.server_id"""
        ).fetchall()
        previous_membership = [str(row["server_id"]) for row in old_rows]
        connection.execute(
            f"""
            UPDATE server_preferences
            SET
                vpn_auto = 0,
                vpn_auto_priority = CASE
                    WHEN vpn_auto_priority = 1 AND COALESCE(vpn_auto_priority_origin, 'legacy') = 'auto' THEN 0
                    ELSE vpn_auto_priority
                END,
                updated_at = CURRENT_TIMESTAMP
            WHERE vpn_auto = 1 AND server_id IN (
                SELECT s.server_id FROM servers s WHERE {exclusive_pool_sql('s')}
            )
            """
        )

        if normalized_server_ids:
            connection.executemany(
                "INSERT OR IGNORE INTO server_preferences (server_id) VALUES (?)",
                [(server_id,) for server_id in normalized_server_ids],
            )
            placeholders = ", ".join("?" for _ in normalized_server_ids)
            connection.execute(
                f"""
                UPDATE server_preferences
                SET
                    vpn_auto = 1,
                    vpn_auto_priority = CASE
                        WHEN vpn_auto_priority = 0 AND COALESCE(vpn_auto_priority_origin, 'legacy') != 'manual' THEN 1
                        ELSE vpn_auto_priority
                    END,
                    vpn_auto_priority_origin = CASE
                        WHEN vpn_auto_priority = 0 AND COALESCE(vpn_auto_priority_origin, 'legacy') != 'manual' THEN 'auto'
                        ELSE COALESCE(vpn_auto_priority_origin, 'legacy')
                    END,
                    updated_at = CURRENT_TIMESTAMP
                WHERE server_id IN ({placeholders})
                """,
                tuple(normalized_server_ids),
            )
        new_rows = connection.execute(
            f"""SELECT p.server_id FROM server_preferences p JOIN servers s ON s.server_id=p.server_id
                WHERE p.vpn_auto = 1 AND {exclusive_pool_sql('s')} ORDER BY p.server_id"""
        ).fetchall()
        new_membership = [str(row["server_id"]) for row in new_rows]
        new_eligible_rows = connection.execute(
            f"""
            SELECT p.server_id
            FROM server_preferences p
            JOIN servers s ON s.server_id = p.server_id
            WHERE {auto_eligible_sql(server_alias="s", preferences_alias="p")}
            ORDER BY p.server_id
            """
        ).fetchall()
        new_eligible_ids = [str(row["server_id"]) for row in new_eligible_rows]
        runtime_shape_changed = set(old_eligible_ids) != set(new_eligible_ids)
        if selection_pool_signature(connection) != pool_before:
            advance_selection_revision(connection)
        if set(previous_membership) != set(new_membership):
            write_audit_event(
                actor=requested_by,
                actor_attribution="caller_supplied",
                source="api",
                action="vpn_auto_membership_changed",
                event_code="server.vpn_auto_membership_changed",
                entity_type="server_assignment",
                entity_id="vpn-auto",
                previous_value={"server_ids": previous_membership},
                new_value={"server_ids": new_membership},
                details={"changed_count": len(set(previous_membership) ^ set(new_membership))},
                connection=connection,
            )
        if runtime_shape_changed:
            from fwrouter_api.services.xray_vpn_auto_pending import mark_xray_vpn_auto_pending

            mark_xray_vpn_auto_pending(connection, trigger="vpn_auto_membership")

    vpn_auto_servers = list_servers(inventory_state="active", vpn_auto=True, limit=1000)
    reconcile_callback = reconcile_after_preferences or _reconcile_mihomo_after_server_preferences
    mihomo_reconcile = reconcile_callback(
        enabled=reconcile_mihomo,
    )
    auto_select = _maybe_reselect_vpn_auto_after_membership_change(
        reason="vpn_auto_membership_changed",
    )
    from fwrouter_api.services.xray_vpn_auto_pending import get_xray_vpn_auto_pending_state
    xray_pending = get_xray_vpn_auto_pending_state() if runtime_shape_changed else None

    if mihomo_reconcile is not None and not mihomo_reconcile.get("ok", False):
        return {
            "ok": False,
            "changed": True,
            "requested_by": requested_by,
            "server_ids": normalized_server_ids,
            "current_server_ids": current_server_ids,
            "vpn_auto_count": len(vpn_auto_servers),
            "vpn_auto_servers": _preference_server_summaries(vpn_auto_servers),
            "mihomo_reconcile": mihomo_reconcile,
            "auto_select": auto_select,
            "xray_vpn_auto_reconcile": xray_pending,
            "error_code": "MIHOMO_RECONCILE_FAILED",
            "error_message": "VPN-auto list was updated, but Mihomo runtime reconcile failed.",
        }

    return {
        "ok": True,
        "changed": True,
        "requested_by": requested_by,
        "server_ids": normalized_server_ids,
        "previous_server_ids": current_server_ids,
        "vpn_auto_count": len(vpn_auto_servers),
        "vpn_auto_servers": _preference_server_summaries(vpn_auto_servers),
        "mihomo_reconcile": mihomo_reconcile,
        "auto_select": auto_select,
        "xray_vpn_auto_reconcile": xray_pending,
        "error_code": None,
        "error_message": None,
    }
