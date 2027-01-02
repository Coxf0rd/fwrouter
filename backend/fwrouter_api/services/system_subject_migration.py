"""Normalize persisted identities before discovery or imported intent can use them."""
from __future__ import annotations

import sqlite3

from fwrouter_api.adapters.xray_common import xray_writer_guarded
from fwrouter_api.db.connection import db_session
from fwrouter_api.services.subject_taxonomy import SYSTEM_SUBJECT_ROLE_BY_TYPE, subject_slug
from fwrouter_api.services.ui_client_list_settings import _read_raw, _write_row, parse_display_row


def _destination(row: sqlite3.Row) -> str | None:
    kind = row["subject_type"]
    key = row["stable_key"]
    if kind == "fwrouter" and key == "fwrouter:global":
        return key
    if kind == "host":
        if key == "host:ssh" and row["systemd_unit"] in (None, "ssh.service"):
            return key
        if row["subject_id"] == "host:ssh-service" and row["systemd_unit"] == "ssh.service":
            return "host:ssh"
    if kind == "docker":
        project = subject_slug(row["compose_project"] or "")
        service = subject_slug(row["compose_service"] or "")
        if project and service and row["subject_id"] == f"docker:{project}-{service}":
            return f"docker:{project}:{service}"
    return None


def _move_display_keys(connection: sqlite3.Connection, moves: dict[str, str]) -> None:
    display = parse_display_row(_read_raw(connection))
    hidden = display.get("hidden_subject_ids", [])
    preferences = display.get("subject_traffic_preferences", {})
    if (not isinstance(hidden, list) or any(not isinstance(item, str) for item in hidden)
            or not isinstance(preferences, dict)):
        raise ValueError("SUBJECT_DISPLAY_MIGRATION_CONFLICT")
    changed = False
    if any(item in moves for item in hidden):
        display["hidden_subject_ids"] = list(dict.fromkeys(moves.get(item, item) for item in hidden))
        changed = True
    for old, new in moves.items():
        if old in preferences:
            if new in preferences and preferences[new] != preferences[old]:
                raise ValueError("SUBJECT_DISPLAY_MIGRATION_CONFLICT")
            preferences[new] = preferences.pop(old)
            changed = True
    if changed:
        _write_row(connection, display)


def _merge_duplicate(connection: sqlite3.Connection, source: sqlite3.Row, target: sqlite3.Row) -> None:
    # Former discovery could leave an inactive copy beside a current identity.
    # Never choose between two live policies, different projects or distinct aliases.
    if (source["is_active"] or target["is_deleted"]
            or source["subject_type"] != target["subject_type"]
            or target["stable_key"] != target["subject_id"]
            or source["desired_mode"] != target["desired_mode"]
            or source["apply_state"] != "clean"
            or any(source[k] != target[k] for k in ("compose_project", "compose_service", "systemd_unit"))):
        raise ValueError("SYSTEM_SUBJECT_MIGRATION_CONFLICT")
    alias = source["alias"]
    if alias and alias != source["container_name"] and alias != target["alias"]:
        if target["alias"] and target["alias"] != target["container_name"]:
            raise ValueError("SYSTEM_SUBJECT_ALIAS_CONFLICT")
        connection.execute("UPDATE subjects SET alias=? WHERE subject_id=?", (alias, target["subject_id"]))
    if source["is_deleted"] and connection.execute(
        """SELECT 1 FROM subject_user_overrides WHERE subject_id=?
           UNION ALL SELECT 1 FROM subject_server_overrides WHERE subject_id=?""",
        (source["subject_id"], source["subject_id"]),
    ).fetchone():
        raise ValueError("SYSTEM_SUBJECT_RETIRED_OVERRIDE_CONFLICT")


def move_external_subject_identity(connection: sqlite3.Connection, old: str, new: str) -> None:
    """Keep the original policy and accounting rows when an ingress owner is assigned."""
    if not connection.in_transaction:
        raise RuntimeError("SUBJECT_MIGRATION_REQUIRES_TRANSACTION")
    if old != new:
        if connection.execute("SELECT 1 FROM subjects WHERE subject_id=?", (new,)).fetchone():
            raise ValueError("SUBJECT_IDENTITY_MIGRATION_CONFLICT")
        _move_display_keys(connection, {old: new})
        connection.execute("PRAGMA defer_foreign_keys = ON")
    connection.execute("UPDATE subjects SET subject_id=?, stable_key=? WHERE subject_id=?", (new, new, old))
    if old != new:
        _move_owned_rows(connection, old, new)


def _move_owned_rows(connection: sqlite3.Connection, old: str, new: str) -> None:
    for table in ("traffic_monthly", "traffic_counter_snapshots",
                  "subject_user_overrides", "subject_server_overrides"):
        connection.execute(f"UPDATE {table} SET subject_id=? WHERE subject_id=?", (new, old))


def migrate_subject_identities(connection: sqlite3.Connection) -> dict[str, int]:
    from fwrouter_api.services.subject_groups import subscription_group_id_migrations
    from fwrouter_api.services.xray_identity_migration import migrate_xray_subject_credentials

    if not connection.in_transaction:
        raise RuntimeError("SUBJECT_MIGRATION_REQUIRES_TRANSACTION")
    rows = connection.execute(
        """SELECT s.subject_id, s.subject_type, s.stable_key, s.is_active, s.is_deleted,
                  s.alias, s.desired_mode, s.apply_state, d.compose_project, d.compose_service,
                  d.container_name, h.systemd_unit
           FROM subjects s LEFT JOIN subject_docker d USING(subject_id)
           LEFT JOIN subject_host h USING(subject_id)
           WHERE s.subject_type IN ('docker', 'host', 'fwrouter')"""
    ).fetchall()
    by_id = {row["subject_id"]: row for row in rows}
    moves: dict[str, str] = {}
    for old, row in by_id.items():
        new = _destination(row)
        if new and new != old:
            moves[old] = new
    if len(set(moves.values())) != len(moves) or moves.keys() & set(moves.values()):
        raise ValueError("SYSTEM_SUBJECT_MIGRATION_AMBIGUOUS")
    groups = subscription_group_id_migrations(connection)
    if moves or groups:
        _move_display_keys(connection, moves | groups)
    if moves:
        # Keep SQLite foreign keys enabled. All dependent rows move in this transaction.
        connection.execute("PRAGMA defer_foreign_keys = ON")
    for old, new in moves.items():
        row = by_id[old]
        kind = row["subject_type"]
        if new in by_id:
            _merge_duplicate(connection, row, by_id[new])
        else:
            connection.execute(
                """UPDATE subjects SET subject_id=?, stable_key=?, subject_role=?,
                   implementation_kind=?, updated_at=CURRENT_TIMESTAMP WHERE subject_id=?""",
                (new, new, SYSTEM_SUBJECT_ROLE_BY_TYPE[kind], kind, old),
            )
            connection.execute(f"UPDATE subject_{kind} SET subject_id=? WHERE subject_id=?", (new, old))
        # Uniqueness conflicts (including a duplicated accounting month) abort the
        # whole migration. Never sum potentially overlapping measurements.
        _move_owned_rows(connection, old, new)
        if new in by_id:
            connection.execute("DELETE FROM subjects WHERE subject_id=?", (old,))
    return {
        "system": len(moves),
        "subscription_groups": len(groups),
        "xray_credentials": migrate_xray_subject_credentials(connection),
    }


@xray_writer_guarded
def upgrade_subject_identities() -> dict[str, int | str]:
    from fwrouter_api.services.subscription import _subscription_inventory_checkpoint_write_gate

    # Subject overrides and Xray UUIDs are part of the checkpoint source digest.
    # Let recovery use its original projection before rewriting these keys.
    gate = _subscription_inventory_checkpoint_write_gate()
    if not gate.get("ok"):
        return {"deferred": str(gate.get("error_code") or "XRAY_GENERATION_RECOVERY_REQUIRED")}
    with db_session() as connection:
        connection.execute("BEGIN IMMEDIATE")
        return migrate_subject_identities(connection)
