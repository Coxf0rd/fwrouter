from __future__ import annotations

import json as json
from typing import Any

from fwrouter_api.db.connection import db_session
from fwrouter_api.adapters.xray_common import xray_writer_guard
from fwrouter_api.services.subject_taxonomy import explicit_external_client_allows_virtual_vpn_auto as explicit_external_client_allows_virtual_vpn_auto


VIRTUAL_XRAY_VPN_AUTO_SERVER_ID = "virtual:xray:vpn-auto"
MANUAL_SERVER_TTL_HOURS = 24
GLOBAL_FIXED_SERVER_TTL_HOURS = 24


def fixed_intent_is_clean_and_unexpired(routing: dict[str, Any]) -> bool:
    """Verify a fixed assignment against the current persisted target and SQLite clock."""
    if not isinstance(routing, dict) or routing.get("server_mode") != "fixed":
        return False
    fixed_id = str(routing.get("desired_fixed_server_id") or "").strip()
    if (
        not fixed_id
        or str(routing.get("applied_fixed_server_id") or "").strip() != fixed_id
        or str(routing.get("apply_state") or "").strip().lower() != "clean"
        or routing.get("error_code")
        or routing.get("error_message")
    ):
        return False
    with db_session() as connection:
        row = connection.execute(
            """SELECT server_mode, desired_fixed_server_id, applied_fixed_server_id,
                      fixed_server_until, apply_state, error_code, error_message,
                      datetime(fixed_server_until) IS NOT NULL
                        AND datetime(fixed_server_until) > CURRENT_TIMESTAMP AS ttl_live
               FROM routing_global_state WHERE id=1"""
        ).fetchone()
    if row is None:
        return False
    persisted = {
        "server_mode": str(row["server_mode"] or "auto"),
        "desired_fixed_server_id": str(row["desired_fixed_server_id"] or ""),
        "applied_fixed_server_id": str(row["applied_fixed_server_id"] or ""),
        "fixed_server_until": row["fixed_server_until"],
        "apply_state": str(row["apply_state"] or ""),
        "error_code": row["error_code"],
        "error_message": row["error_message"],
    }
    if any(routing.get(key) != value for key, value in persisted.items()):
        return False
    return bool(row["ttl_live"])


def get_routing_global_state(*, expire_ttl: bool = True) -> dict[str, Any] | None:
    """Return global routing/server selection state."""

    with db_session() as connection:
        row = connection.execute(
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
                fixed_server_until <= CURRENT_TIMESTAMP AS fixed_expired,
                active_auto_server_id,
                apply_state,
                error_code,
                error_message,
                updated_at
            FROM routing_global_state
            WHERE id = 1
            """
        ).fetchone()

    if row is None:
        return None
    if expire_ttl and row["server_mode"] == "fixed" and row["fixed_expired"]:
        # SQLite evaluated the deadline on the same row we pass to the writer.
        _clear_expired_global_fixed_server_state(row)
        return get_routing_global_state()

    return {
        "desired_mode": row["desired_mode"],
        "applied_mode": row["applied_mode"],
        "selective_default": row["selective_default"],
        "server_mode": row["server_mode"],
        "desired_fixed_server_id": row["desired_fixed_server_id"],
        "applied_fixed_server_id": row["applied_fixed_server_id"],
        "fixed_server_until": row["fixed_server_until"],
        "active_auto_server_id": row["active_auto_server_id"],
        "apply_state": row["apply_state"],
        "error_code": row["error_code"],
        "error_message": row["error_message"],
        "updated_at": row["updated_at"],
    }


def _clear_expired_global_fixed_server_state(row: Any) -> bool:
    write_details = {
        "desired_fixed_server_id": row["desired_fixed_server_id"],
        "applied_fixed_server_id": row["applied_fixed_server_id"],
        "fixed_server_until": row["fixed_server_until"],
    }
    from fwrouter_api.services.vpn_auto_selection_state import advance_selection_revision, read_selection_revision
    from fwrouter_api.services.events import classify_event
    from fwrouter_api.services.logs import publish_committed_operational_event, write_operational_log_in_connection

    with xray_writer_guard(timeout_seconds=5.0), db_session() as connection:
        connection.execute("BEGIN IMMEDIATE")
        revision = read_selection_revision(connection)
        changed = connection.execute(
            """
            UPDATE routing_global_state
            SET server_mode = 'auto', desired_fixed_server_id = NULL,
                applied_fixed_server_id = NULL, fixed_server_until = NULL,
                apply_state = 'pending', error_code = NULL, error_message = NULL,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = 1 AND server_mode = 'fixed'
              AND fixed_server_until IS NOT NULL AND fixed_server_until <= CURRENT_TIMESTAMP
              AND desired_fixed_server_id IS ? AND applied_fixed_server_id IS ? AND fixed_server_until IS ?
            """,
            (row["desired_fixed_server_id"], row["applied_fixed_server_id"], row["fixed_server_until"]),
        )
        if changed.rowcount != 1:
            return False
        if advance_selection_revision(connection, expected_revision=revision) is None:
            raise RuntimeError("VPN-auto selection revision changed during fixed-mode TTL expiry.")
        from fwrouter_api.services.xray_vpn_auto_pending import mark_xray_vpn_auto_pending

        mark_xray_vpn_auto_pending(
            connection,
            trigger="global_fixed_server_ttl_expired",
            immediate=True,
            supersede_fixed_workflow=True,
        )
        event = write_operational_log_in_connection(
            connection, event_type="global_fixed_server_expired",
            message="Global fixed server TTL expired and desired state was returned to auto.",
            level="info", details=write_details, component="fwrouter-api",
            event_category=classify_event("global_fixed_server_expired", details=write_details),
        )
    try:
        publish_committed_operational_event(event)
    except OSError as exc:
        raise RuntimeError("Global fixed server expiry committed in SQLite. JSONL publication incomplete.") from exc
    return True


def _expired_fixed_assignment() -> dict[str, Any] | None:
    with db_session() as connection:
        row = connection.execute(
            """
            SELECT
                desired_fixed_server_id,
                applied_fixed_server_id,
                fixed_server_until
            FROM routing_global_state
            WHERE id = 1
              AND server_mode = 'fixed'
              AND fixed_server_until IS NOT NULL
              AND fixed_server_until <= CURRENT_TIMESTAMP
            """
        ).fetchone()

        return dict(row) if row is not None else None


def expire_global_fixed_server(
    *,
    dry_run: bool = True,
    apply_runtime: bool = False,
) -> dict[str, Any]:
    expired = _expired_fixed_assignment()
    if expired is not None and not dry_run:
        from fwrouter_api.adapters.xray_common import xray_writer_guard

        with xray_writer_guard(timeout_seconds=30.0):
            # Re-read under the same writer fence; a renewal may have replaced
            # the row after the initial scheduler scan.
            current = _expired_fixed_assignment()
            if current is None:
                expired = None
                runtime_apply = {"skipped": True, "reason": "fixed_intent_renewed"}
            else:
                cleared = _clear_expired_global_fixed_server_state(current)
                expired = current if cleared else None
                if cleared and apply_runtime:
                    from fwrouter_api.services.server_global_selection import apply_global_auto_server

                    runtime_apply = apply_global_auto_server(requested_by="global_fixed_server_ttl")
                else:
                    runtime_apply = {"skipped": True} if cleared else {"skipped": True, "reason": "fixed_intent_changed"}
    else:
        runtime_apply = {"skipped": True}

    return {
        "dry_run": dry_run,
        "runtime_apply": runtime_apply,
        "expired_global_fixed_server_count": 1 if expired is not None else 0,
        "expired_global_fixed_server": expired,
    }


def ensure_routing_global_state() -> dict[str, Any]:
    """Ensure singleton global routing state row exists."""

    with db_session() as connection:
        connection.execute(
            """
            INSERT OR IGNORE INTO routing_global_state (
                id,
                desired_mode,
                selective_default,
                server_mode,
                apply_state
            )
            VALUES (1, 'direct', 'direct', 'auto', 'clean')
            """
        )

    state = get_routing_global_state()
    if state is None:
        raise RuntimeError("Failed to initialize routing_global_state row")
    return state


def set_global_mode(
    mode: str,
    *,
    requested_by: str = "api",
) -> dict[str, Any]:
    from fwrouter_api.services.apply_orchestrator import set_global_mode as run_global_mode_transaction

    return run_global_mode_transaction(mode, requested_by=requested_by)


def reconcile_current_routing_if_drift(
    *,
    requested_by: str = "api",
) -> dict[str, Any]:
    from fwrouter_api.services.apply_orchestrator import (
        reconcile_current_routing_if_drift as run_routing_drift_reconcile,
    )

    return run_routing_drift_reconcile(requested_by=requested_by)


def set_selective_default(
    selective_default: str,
    *,
    requested_by: str = "api",
) -> dict[str, Any]:
    from fwrouter_api.services.apply_orchestrator import set_selective_default as run_selective_default_transaction

    return run_selective_default_transaction(
        selective_default,
        requested_by=requested_by,
    )
