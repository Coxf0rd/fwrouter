from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from fwrouter_api.core.config import get_settings
from fwrouter_api.db.connection import db_session


CONTROL_PLANE_SNAPSHOT_VERSION = "2026-05-14.control-plane-transfer.v2"
TRANSFER_DIRNAME = "transfer"
CONTROL_PLANE_TABLES = (
    "settings",
    "modules",
    "subjects",
    "subject_lan",
    "subject_docker",
    "subject_host",
    "subject_fwrouter",
    "servers",
    "server_custom_https_proxy",
    "server_preferences",
    "server_ping_state",
    "routing_global_state",
    "subject_server_overrides",
    "subject_user_overrides",
    "subscription_state",
    "subscription_server_memberships",
    "rules_state",
    "rules_metadata",
)


def subscription_memberships_for_import(state: dict[str, Any]) -> list[tuple[Any, ...]]:
    """Bind active edges to existing sources and servers, never to a supplied URL."""
    from fwrouter_api.services.subscription import _source_id, _subscription_sources

    subscription = state.get("subscription_state") or {}
    if not isinstance(subscription, dict) or subscription.get("url_redacted"):
        return []
    sources = {_source_id(source["url"]): source for source in _subscription_sources(subscription.get("metadata"))}
    active = {
        row["server_id"]: row for row in state.get("servers") or []
        if isinstance(row, dict) and isinstance(row.get("server_id"), str) and row.get("inventory_state") == "active"
    }
    explicit = "subscription_server_memberships" in state
    if explicit:
        edges = state["subscription_server_memberships"]
        if not isinstance(edges, list):
            raise ValueError("SNAPSHOT_SUBSCRIPTION_MEMBERSHIPS_INVALID")
    else:
        # Old private snapshots may identify owners via an embedded server list.
        # Without that evidence leave inventory unowned until a successful refresh.
        edges = [
            {"source_id": ref, "server_id": entry.get("server_id"), "entry": entry}
            for ref, source in sources.items() if isinstance(source.get("servers"), list)
            for entry in source["servers"] if isinstance(entry, dict)
        ]

    rows = []
    seen = set()
    for edge in edges:
        ref = edge.get("source_id") if isinstance(edge, dict) else None
        server_id = edge.get("server_id") if isinstance(edge, dict) else None
        if (not isinstance(ref, str) or ref not in sources or not isinstance(server_id, str)
                or server_id not in active or (ref, server_id) in seen):
            if explicit:
                raise ValueError("SNAPSHOT_SUBSCRIPTION_MEMBERSHIPS_INVALID")
            continue
        server = active[server_id]
        if explicit:
            identity = edge.get("entry_identity_hash")
            if not isinstance(identity, str) or not re.fullmatch(r"[a-f0-9]{64}", identity):
                raise ValueError("SNAPSHOT_SUBSCRIPTION_MEMBERSHIPS_INVALID")
        else:
            entry = edge["entry"]
            raw = entry.get("raw")
            try:
                stored = json.loads(server.get("raw_json") or "null")
            except (TypeError, ValueError):
                continue
            if not isinstance(raw, dict) or not raw or raw != stored:
                continue
            material = str(entry.get("raw_identity") or "").strip() or json.dumps(
                raw, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            )
            identity = hashlib.sha256(material.encode("utf-8")).hexdigest()
        seen.add((ref, server_id))
        fields = (identity, edge.get("parser_format"), edge.get("display_name") or server.get("server_name"),
                  edge.get("first_seen_at"), edge.get("last_seen_at"), edge.get("updated_at"))
        if any(value is not None and not isinstance(value, str) for value in fields):
            raise ValueError("SNAPSHOT_SUBSCRIPTION_MEMBERSHIPS_INVALID")
        rows.append((ref, server_id, sources[ref]["url"], *fields))
    return rows


def _utc_now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _fetch_rows(query: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    with db_session() as connection:
        rows = connection.execute(query, params).fetchall()
    return [dict(row) for row in rows]


def _fetch_one(query: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
    with db_session() as connection:
        row = connection.execute(query, params).fetchone()
    return dict(row) if row else None


def _json_loads_or_none(value: str | None) -> Any:
    if not value:
        return None
    return json.loads(value)


def _detail_table_for_subject_type(subject_type: str) -> str | None:
    mapping = {
        "lan": "subject_lan",
        "docker": "subject_docker",
        "host": "subject_host",
        "fwrouter": "subject_fwrouter",
    }
    return mapping.get(subject_type)


def _transfer_dir() -> Path:
    path = get_settings().paths.state_dir / TRANSFER_DIRNAME
    path.mkdir(parents=True, exist_ok=True)
    return path


def _snapshot_file_path() -> Path:
    return _transfer_dir() / f"control-plane-snapshot.{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}.{uuid4().hex}.json"


def _parse_datetime(value: Any) -> datetime | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=UTC)
        except ValueError:
            continue
    return None


def _state_from_snapshot(snapshot: dict[str, Any]) -> dict[str, Any]:
    state = snapshot.get("state")
    return state if isinstance(state, dict) else {}


def _insert_rows(connection, query: str, rows: list[tuple[Any, ...]]) -> None:  # noqa: ANN001
    if rows:
        connection.executemany(query, rows)
