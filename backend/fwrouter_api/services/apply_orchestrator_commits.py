from __future__ import annotations

import sqlite3
import subprocess
from typing import Any

from fwrouter_api.db.connection import db_session
from fwrouter_api.adapters.xray_common import xray_writer_guarded
from fwrouter_api.services.custom_servers import VIRTUAL_XRAY_VPN_AUTO_SERVER_ID
from fwrouter_api.services.servers import (
    ensure_routing_global_state,
    get_routing_global_state,
    get_server,
)
from fwrouter_api.services.subject_policy import (
    _validate_subject_mode,
    USER_OVERRIDE_TTL_DAYS,
)
from fwrouter_api.services.subject_taxonomy import (
    SERVER_OVERRIDE_SUBJECT_TYPES,
    explicit_external_client_subject_allows_virtual_vpn_auto,
)


def _validate_subject_user_mode(subject: dict[str, Any], mode: str) -> dict[str, str] | None:
    return _validate_subject_mode(subject, mode=mode, actor_scope="user")


def _validate_subject_admin_mode(subject: dict[str, Any], mode: str) -> dict[str, str] | None:
    return _validate_subject_mode(subject, mode=mode, actor_scope="admin")


def _validate_subject_server_override_request(
    subject: dict[str, Any],
    server_id: str,
) -> dict[str, Any] | None:
    subject_type = str(subject["subject_type"])
    if server_id == VIRTUAL_XRAY_VPN_AUTO_SERVER_ID:
        if not explicit_external_client_subject_allows_virtual_vpn_auto(
            subject_type, str(subject.get("implementation_kind") or "")
        ):
            return {
                "code": "SERVER_OVERRIDE_VPN_AUTO_XRAY_ONLY",
                "message": "Virtual vpn-auto override is supported only for compatible explicit external clients.",
            }
        return None

    if subject_type not in SERVER_OVERRIDE_SUBJECT_TYPES:
        return {
            "code": "SUBJECT_TYPE_NOT_SUPPORTED",
            "message": f"Server override is not supported for subject type: {subject_type}.",
        }

    server = get_server(server_id)
    if server is None:
        return {
            "code": "SERVER_NOT_FOUND",
            "message": f"Server not found: {server_id}",
        }

    if server.get("inventory_state") != "active":
        return {
            "code": "SERVER_NOT_ACTIVE",
            "message": f"Server is not active: {server_id}",
            "server": server,
        }

    return None


def _write_routing_audit(
    connection: Any,
    *,
    action: str,
    event_code: str,
    requested_by: str,
    job_id: str,
    apply_id: str | None,
    previous_value: dict[str, Any],
    new_value: dict[str, Any],
) -> None:
    if previous_value == new_value:
        return
    from fwrouter_api.services.event_contract import current_event_context
    from fwrouter_api.services.events import create_event_context, write_audit_event

    request_id = current_event_context().get("request_id")
    entity_id = "global"
    write_audit_event(
        actor=requested_by,
        actor_attribution="caller_supplied",
        source="routing_admin_api",
        action=action,
        event_code=event_code,
        legacy_event_type=event_code,
        entity_type="routing",
        entity_id=entity_id,
        previous_value=previous_value,
        new_value=new_value,
        context=create_event_context(
            request_id=request_id,
            job_id=job_id,
            apply_id=apply_id,
            entity_id=entity_id,
        ),
        details={"outcome": "intent_committed"},
        connection=connection,
    )


def _commit_global_mode(
    *, mode: str, requested_by: str = "api", job_id: str = "", apply_id: str | None = None,
    expected_core_revision: int | None = None, expected_apply_id: str | None = None,
    expected_core_snapshot: tuple[str, str, str] | None = None,
    expected_selection_revision: int | None = None,
    expected_recovery_routing: dict[str, Any] | None = None,
) -> dict[str, Any]:
    # Never seed a missing row or expire fixed mode on behalf of a fenced job.
    fenced = expected_selection_revision is not None or expected_recovery_routing is not None
    if not fenced:
        ensure_routing_global_state()
    with db_session() as connection:
        if expected_core_revision is not None or fenced:
            connection.execute("BEGIN IMMEDIATE")
        if fenced:
            from fwrouter_api.services.vpn_auto_selection_state import read_selection_revision

            try:
                selection = read_selection_revision(connection)
            except ValueError as exc:
                raise RuntimeError("SELECTION_INTENT_STALE") from exc
            if type(expected_selection_revision) is not int or selection != expected_selection_revision:
                raise RuntimeError("SELECTION_INTENT_STALE")
            current = connection.execute("SELECT * FROM routing_global_state WHERE id=1").fetchone()
            if current is None:
                raise RuntimeError("ROUTING_INTENT_STALE")
            if expected_recovery_routing is not None:
                if (expected_core_revision is None or
                        {key: current[key] for key in current.keys() if key != "id"} != expected_recovery_routing):
                    raise RuntimeError("ROUTING_INTENT_STALE")
        if expected_core_revision is not None:
            from fwrouter_api.services.core_intent import assert_core_intent_snapshot_current
            if not assert_core_intent_snapshot_current(
                connection, expected_core_revision, expected_core_snapshot,
            ):
                raise RuntimeError("CORE_INTENT_STALE")
            owned = connection.execute(
                "SELECT status, core_intent_revision FROM apply_versions WHERE apply_id=?",
                (expected_apply_id,),
            ).fetchone()
            latest = connection.execute(
                "SELECT apply_id FROM apply_versions ORDER BY created_at DESC, apply_id DESC LIMIT 1",
            ).fetchone()
            if (
                owned is None or owned["status"] != "applied"
                or owned["core_intent_revision"] != expected_core_revision
                or latest is None or latest["apply_id"] != expected_apply_id
            ):
                raise RuntimeError("CORE_APPLY_BINDING_STALE")
        previous = connection.execute(
            "SELECT desired_mode FROM routing_global_state WHERE id = 1"
        ).fetchone()
        connection.execute(
            """
            UPDATE routing_global_state
            SET
                desired_mode = ?,
                applied_mode = ?,
                apply_state = 'clean',
                error_code = NULL,
                error_message = NULL,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = 1
            """,
            (mode, mode),
        )
        _write_routing_audit(
            connection,
            action="global_mode_changed",
            event_code="routing.global_mode_changed",
            requested_by=requested_by,
            job_id=job_id,
            apply_id=apply_id,
            previous_value={"mode": str(previous["desired_mode"] or "") if previous else ""},
            new_value={"mode": mode},
        )
    return get_routing_global_state() or ensure_routing_global_state()


@xray_writer_guarded
def _commit_global_server_mode(
    *, server_mode: str, requested_by: str = "api", job_id: str = "", apply_id: str | None = None
) -> dict[str, Any]:
    ensure_routing_global_state()
    with db_session() as connection:
        previous = connection.execute(
            "SELECT server_mode FROM routing_global_state WHERE id = 1"
        ).fetchone()
        previous_mode = str(previous["server_mode"] or "auto") if previous else "auto"
        connection.execute(
            """
            UPDATE routing_global_state
            SET
                server_mode = ?,
                apply_state = 'clean',
                error_code = NULL,
                error_message = NULL,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = 1
            """,
            (server_mode,),
        )
        if previous_mode != str(server_mode or "auto"):
            from fwrouter_api.services.vpn_auto_selection_state import advance_selection_revision, read_selection_revision
            revision = read_selection_revision(connection)
            if advance_selection_revision(connection, expected_revision=revision) is None:
                raise RuntimeError("VPN-auto selection revision changed during fixed-mode commit.")
        _write_routing_audit(
            connection,
            action="global_server_mode_changed",
            event_code="routing.server_mode_changed",
            requested_by=requested_by,
            job_id=job_id,
            apply_id=apply_id,
            previous_value={"server_mode": str(previous["server_mode"] or "") if previous else ""},
            new_value={"server_mode": server_mode},
        )
    return get_routing_global_state() or ensure_routing_global_state()


def _commit_selective_default(
    *, selective_default: str, requested_by: str = "api", job_id: str = "", apply_id: str | None = None
) -> dict[str, Any]:
    ensure_routing_global_state()
    with db_session() as connection:
        previous = connection.execute(
            "SELECT selective_default FROM routing_global_state WHERE id = 1"
        ).fetchone()
        connection.execute(
            """
            UPDATE routing_global_state
            SET
                selective_default = ?,
                apply_state = 'clean',
                error_code = NULL,
                error_message = NULL,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = 1
            """,
            (selective_default,),
        )
        _write_routing_audit(
            connection,
            action="selective_default_changed",
            event_code="routing.selective_default_changed",
            requested_by=requested_by,
            job_id=job_id,
            apply_id=apply_id,
            previous_value={"selective_default": str(previous["selective_default"] or "") if previous else ""},
            new_value={"selective_default": selective_default},
        )
    return get_routing_global_state() or ensure_routing_global_state()


def _recovery_snapshot(connection: sqlite3.Connection) -> dict[str, Any]:
    from fwrouter_api.services.core_intent import (
        assert_core_intent_current, assert_core_intent_snapshot_current, read_core_intent_revision,
    )
    from fwrouter_api.services.vpn_auto_selection_state import read_selection_revision
    from fwrouter_api.services.xray_vpn_auto_pending import _load_row, _pending_fixed_owner

    revision = read_core_intent_revision(connection)
    if (not assert_core_intent_current(connection, revision, require_pending=False)
            or not assert_core_intent_snapshot_current(connection, revision, ("enabled", "managed", "clean"))
            or _pending_fixed_owner(_load_row(connection))):
        raise ValueError("CORE_RECOVERY_OWNER_UNAVAILABLE")
    row = connection.execute("SELECT * FROM routing_global_state WHERE id=1").fetchone()
    if (row is None or row["desired_mode"] != row["applied_mode"]
            or row["apply_state"] not in {"clean", "failed"}):
        raise ValueError("ROUTING_INTENT_STALE")
    routing = dict(row)
    routing.pop("id")
    latest = connection.execute(
        "SELECT apply_id, status, core_intent_revision FROM apply_versions "
        "ORDER BY created_at DESC, apply_id DESC LIMIT 1",
    ).fetchone()
    return {
        "routing": routing, "core_revision": revision,
        "selection": {"revision": read_selection_revision(connection)},
        "latest_apply": dict(latest) if latest is not None else None,
    }


def _commit_repaired_global_runtime(
    *, expected_routing: dict[str, Any], proof_snapshot: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    with db_session() as connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute("SELECT * FROM routing_global_state WHERE id=1").fetchone()
        if row is None or {k: row[k] for k in row.keys() if k != "id"} != expected_routing:
            return None
        if proof_snapshot is not None and _recovery_snapshot(connection) != proof_snapshot:
            return None
        connection.execute(
            "UPDATE routing_global_state SET apply_state='clean', error_code=NULL, "
            "error_message=NULL, updated_at=CURRENT_TIMESTAMP WHERE id=1",
        )
        current = connection.execute("SELECT * FROM routing_global_state WHERE id=1").fetchone()
        return {k: current[k] for k in current.keys() if k != "id"}


def repair_failed_startup_routing(routing: dict[str, Any]) -> dict[str, Any] | None:
    """Only retire a failure if the same apply still owns both native reads and the DB."""
    from fwrouter_api.adapters.xray_common import xray_writer_guard
    from fwrouter_api.services.native_proof import _core_readback
    from fwrouter_api.services.provider_recovery import emergency_override

    if routing.get("apply_state") != "failed":
        return None
    try:
        with xray_writer_guard(timeout_seconds=5):
            if emergency_override():
                return None
            with db_session() as connection:
                connection.execute("BEGIN")
                snapshot = _recovery_snapshot(connection)
            if snapshot["routing"] != routing:
                return None
            proof = _core_readback(snapshot, _verify_failed_routing=True)
            if (proof.get("applied_manifest_mode_status") != "MATCH"
                    or proof.get("native_rule_semantics_match_owner_receipt") is not True
                    or proof.get("live_mode") != routing["desired_mode"] or emergency_override()):
                return None
            return _commit_repaired_global_runtime(expected_routing=routing, proof_snapshot=snapshot)
    except (OSError, ValueError, RuntimeError, sqlite3.Error, subprocess.SubprocessError):
        return None


def _commit_subject_admin_mode(*, subject_id: str, mode: str) -> None:
    with db_session() as connection:
        if mode != "global":
            connection.execute(
                """
                DELETE FROM subject_user_overrides
                WHERE subject_id = ?
                """,
                (subject_id,),
            )
        connection.execute(
            """
            UPDATE subjects
            SET
                desired_mode = ?,
                applied_mode = ?,
                apply_state = 'clean',
                updated_at = CURRENT_TIMESTAMP
            WHERE subject_id = ?
            """,
            (mode, mode, subject_id),
        )


def _stage_subject_admin_mode(
    *,
    subject_id: str,
    mode: str,
    requested_by: str = "api",
    job_id: str | None = None,
) -> None:
    with db_session() as connection:
        previous = connection.execute(
            "SELECT desired_mode FROM subjects WHERE subject_id = ?",
            (subject_id,),
        ).fetchone()
        connection.execute(
            """
            UPDATE subjects
            SET
                desired_mode = ?,
                apply_state = 'pending',
                updated_at = CURRENT_TIMESTAMP
            WHERE subject_id = ?
            """,
            (mode, subject_id),
        )
        previous_mode = str(previous["desired_mode"] or "global") if previous else "global"
        if previous is not None and previous_mode != mode:
            from fwrouter_api.services.events import create_event_context, write_audit_event

            write_audit_event(
                actor=requested_by,
                actor_attribution="caller_supplied",
                source="api",
                action="mode_changed",
                event_code="client.mode_changed",
                legacy_event_type="mutation_set_subject_admin_mode_success",
                entity_type="subject",
                entity_id=subject_id,
                previous_value={"desired_mode": previous_mode},
                new_value={"desired_mode": mode},
                context=create_event_context(job_id=job_id, entity_id=subject_id),
                details={"outcome": "intent_committed"},
                connection=connection,
            )


def _commit_subject_user_mode(*, subject_id: str, mode: str, requested_by: str) -> None:
    with db_session() as connection:
        connection.execute(
            """
            INSERT INTO subject_user_overrides (subject_id, override_mode, override_until, created_by)
            VALUES (?, ?, datetime('now', '+' || ? || ' days'), ?)
            ON CONFLICT(subject_id) DO UPDATE SET
                override_mode = excluded.override_mode,
                override_until = excluded.override_until,
                created_by = excluded.created_by,
                updated_at = CURRENT_TIMESTAMP
            """,
            (subject_id, mode, USER_OVERRIDE_TTL_DAYS, requested_by),
        )
        connection.execute(
            """
            UPDATE subjects
            SET
                apply_state = 'clean',
                updated_at = CURRENT_TIMESTAMP
            WHERE subject_id = ?
            """,
            (subject_id,),
        )


def _clear_subject_user_mode(*, subject_id: str) -> None:
    with db_session() as connection:
        connection.execute(
            """
            DELETE FROM subject_user_overrides
            WHERE subject_id = ?
            """,
            (subject_id,),
        )
        connection.execute(
            """
            UPDATE subjects
            SET
                apply_state = 'clean',
                updated_at = CURRENT_TIMESTAMP
            WHERE subject_id = ?
            """,
            (subject_id,),
        )
