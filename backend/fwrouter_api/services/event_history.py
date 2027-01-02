"""One-time upgrade of SQLite journal payloads, after database admission."""
from __future__ import annotations

import json
from typing import Any
from uuid import uuid4

from fwrouter_api.db.connection import db_session
from fwrouter_api.services.event_contract import EVENT_SCHEMA_VERSION, decode_journal_details
from fwrouter_api.services.events import classify_event, known_event_category_for_retention


HISTORY_MARKER = ("operational_logs_format", str(EVENT_SCHEMA_VERSION))


def _upgrade_details(details: dict[str, Any], event_type: str, event_id: str) -> dict[str, Any] | None:
    version = details.get("schema_version", 1)
    if type(version) is not int or version not in (1, EVENT_SCHEMA_VERSION):
        return None
    category = details.get("event_category")
    if category is not None and category not in ("audit", "operational", "diagnostic"):
        return None
    code = details.get("event_code") or event_type
    if not isinstance(code, str) or not code.strip():
        return None
    details = details.copy()
    # Inferring a display category must not make previously unclassified
    # evidence eligible for expiry.
    if known_event_category_for_retention(event_type, details=details) is None:
        details["retention_hold"] = True
    resolved = classify_event(event_type, details=details, event_code=code)
    if category and category != resolved:
        details["retention_hold"] = True
    details.update(event_id=event_id, event_category=resolved, event_code=code.strip(),
                   schema_version=EVENT_SCHEMA_VERSION)
    return details


def upgrade_event_history() -> dict[str, int]:
    """Commit row identities, categories and the completion marker together."""
    counts = {"updated": 0, "unconverted": 0}
    with db_session() as connection:
        connection.execute("BEGIN IMMEDIATE")
        marker = connection.execute(
            "SELECT value FROM schema_meta WHERE key = ?", (HISTORY_MARKER[0],)
        ).fetchone()
        if marker is not None:
            if marker[0] != HISTORY_MARKER[1]:
                raise ValueError("EVENT_HISTORY_VERSION_UNSUPPORTED")
            return counts

        # Advance by rowid, which is not changed by updating the text primary key.
        last = None
        while True:
            clause = "WHERE rowid > ?" if last is not None else ""
            rows = connection.execute(
                f"""SELECT rowid, event_id, event_type, details_json FROM operational_logs
                    {clause} ORDER BY rowid LIMIT 128""",
                (last,) if last is not None else (),
            ).fetchall()
            if not rows:
                break
            for row in rows:
                last = row["rowid"]
                event_id = row["event_id"] or str(uuid4())
                original = decode_journal_details(row["details_json"])
                details = (
                    _upgrade_details(original, row["event_type"], event_id)
                    if original is not None else None
                )
                if details is None:
                    counts["unconverted"] += 1
                    continue
                if row["event_id"] and details == original:
                    continue
                if not row["event_id"]:
                    # A storage ID cannot authenticate historical identity claims.
                    details["event_id_generated"] = True
                try:
                    encoded = json.dumps(details, sort_keys=True, allow_nan=False)
                except (ValueError, RecursionError):
                    counts["unconverted"] += 1
                    continue
                connection.execute(
                    "UPDATE operational_logs SET event_id = ?, details_json = ? WHERE rowid = ?",
                    (event_id, encoded, last),
                )
                counts["updated"] += 1
        connection.execute("INSERT INTO schema_meta (key, value) VALUES (?, ?)", HISTORY_MARKER)
    return counts
