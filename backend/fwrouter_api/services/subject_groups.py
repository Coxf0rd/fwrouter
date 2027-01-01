from __future__ import annotations

import hashlib
from typing import Any
import re

from fwrouter_api.db.connection import db_session


XRAY_SUBSCRIPTION_GROUP_PREFIX = "xray-subscription:"
_PROFILE_EMAIL_RE = re.compile(r"(sub-[0-9a-f]{10})-[0-9a-f]{12}@fwrouter\.local")
_GROUP_ID_RE = re.compile(re.escape(XRAY_SUBSCRIPTION_GROUP_PREFIX) + r"sub-[0-9a-f]{10}")


def subscription_group_id(token: str) -> str:
    digest = hashlib.sha1(token.strip().lower().encode("utf-8")).hexdigest()[:10]
    return f"{XRAY_SUBSCRIPTION_GROUP_PREFIX}sub-{digest}"


def _group_label(alias: str | None, display_name: str | None) -> str:
    parts = [part.strip() for part in str(alias or display_name or "").split(" / ") if part.strip()]
    return parts[1] if len(parts) >= 2 else (parts[0] if parts else "")


def xray_subscription_group_from_values(
    *,
    email: str,
    alias: str | None = None,
    display_name: str | None = None,
) -> tuple[str, str] | None:
    match = _PROFILE_EMAIL_RE.fullmatch(str(email or "").strip().lower())
    if not match:
        return None
    key = match.group(1)
    return XRAY_SUBSCRIPTION_GROUP_PREFIX + key, _group_label(alias, display_name) or key


def xray_subscription_group_from_row(row: Any) -> tuple[str, str] | None:
    return xray_subscription_group_from_values(
        email=str(row["email"] or ""),
        alias=str(row["alias"] or "") or None,
        display_name=str(row["display_name"] or "") or None,
    )


def _profile_rows(connection: Any) -> list[Any]:
    return connection.execute(
        """
        SELECT s.subject_id, s.display_name, s.alias,
               json_extract(s.metadata_json, '$.detail.email') AS email
        FROM subjects AS s
        WHERE s.is_deleted = 0 AND s.implementation_kind = 'xray'
          AND s.subject_type = 'explicit_external_client'
        ORDER BY COALESCE(s.last_seen_at, s.updated_at) DESC
        """
    ).fetchall()


def subscription_group_id_migrations(connection: Any) -> dict[str, str]:
    """Resolve unambiguous old UI preference keys only in the caller's upgrade transaction."""
    from fwrouter_api.services.ui_client_list_settings import SETTINGS_KEY, parse_display_row

    row = connection.execute("SELECT value_json FROM settings WHERE key = ?", (SETTINGS_KEY,)).fetchone()
    if not row or XRAY_SUBSCRIPTION_GROUP_PREFIX not in str(row["value_json"]):
        return {}
    settings = parse_display_row(row["value_json"])
    keys = set()
    for field in ("hidden_subject_ids", "subject_traffic_preferences"):
        values = settings.get(field)
        if isinstance(values, (dict, list)):
            keys.update(key for key in values if isinstance(key, str)
                        and key.startswith(XRAY_SUBSCRIPTION_GROUP_PREFIX) and not _GROUP_ID_RE.fullmatch(key))
    if not keys:
        return {}

    owners: dict[str, int] = {}
    for client in connection.execute("SELECT token FROM subscription_clients"):
        group_id = subscription_group_id(client["token"])
        owners[group_id] = owners.get(group_id, 0) + 1
    candidates: dict[str, set[str]] = {}
    for subject in _profile_rows(connection):
        if not str(subject["email"] or "").lower().startswith("sub-"):
            continue
        label = _group_label(subject["alias"], subject["display_name"])
        key = XRAY_SUBSCRIPTION_GROUP_PREFIX + label.lower()
        if key in keys:
            group = xray_subscription_group_from_row(subject)
            candidates.setdefault(key, set()).add(group[0] if group else "")
    return {
        key: target
        for key, matches in candidates.items() if len(matches) == 1
        for target in matches if owners.get(target) == 1
    }


def resolve_xray_subscription_group_subject_ids(group_subject_id: str) -> list[str]:
    target = str(group_subject_id or "").strip().lower()
    if not _GROUP_ID_RE.fullmatch(target):
        return []
    with db_session() as connection:
        rows = _profile_rows(connection)
    return [
        str(row["subject_id"])
        for row in rows
        if (group := xray_subscription_group_from_row(row)) and group[0] == target
    ]


def resolve_xray_subscription_group_account(
    group_subject_id: str,
    *,
    connection: Any | None = None,
) -> dict[str, Any] | None:
    """Resolve only exact profile-hash groups back to their persisted account."""
    target = str(group_subject_id or "").strip().lower()
    if not _GROUP_ID_RE.fullmatch(target):
        return None

    def _resolve(active_connection: Any) -> dict[str, Any] | None:
        rows = active_connection.execute(
            """
            SELECT sa.account_id, sa.slug, sa.display_name, sc.token,
                   (SELECT count(*) FROM subscription_clients all_sc WHERE all_sc.account_id = sa.account_id) AS client_count
            FROM subscription_accounts AS sa
            JOIN subscription_clients AS sc ON sc.account_id = sa.account_id
            ORDER BY sa.account_id, sc.client_id
            """
        ).fetchall()
        matches = []
        for row in rows:
            if target == subscription_group_id(row["token"]):
                matches.append(dict(row))
        if len(matches) != 1 or int(matches[0].get("client_count") or 0) != 1:
            return None
        return matches[0]

    if connection is not None:
        return _resolve(connection)
    with db_session() as active_connection:
        return _resolve(active_connection)
