"""Local proof binding a created standalone Xray client to its subscription."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from fwrouter_api.db.connection import db_session


OWNER_PREFIX = "xray.profile_owner.v1."


class ProfileOwnerConflict(RuntimeError):
    """The named subscription is not proven to own this native identity."""


def _owner(connection, token: str):
    return connection.execute(
        """SELECT c.client_id, c.account_id, c.enabled, a.enabled AS account_enabled, s.value_json
           FROM subscription_clients c JOIN subscription_accounts a ON c.account_id=a.account_id
           LEFT JOIN settings s ON s.key=? || c.client_id
           WHERE c.token=? AND a.slug=?""", (OWNER_PREFIX, token, token),
    ).fetchone()


def _reference(value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ProfileOwnerConflict()
    return hashlib.sha256(value.encode()).hexdigest()


def _binding(owner, token: str, refs: list[str]) -> str:
    body = json.dumps([owner["account_id"], owner["client_id"], token, *refs], separators=(",", ":"))
    return json.dumps([*refs, _reference(body)], separators=(",", ":"))


def _proof(owner, token: str, client_id: str, client_uuid: str, email: str) -> str:
    fields = (client_id, client_uuid, email)
    if not all(isinstance(value, str) and value.strip() for value in fields) or email.strip().lower() != token:
        raise ProfileOwnerConflict()
    return _binding(owner, token, [_reference(value) for value in fields])


def bind_created_profile_client(token: str, identity: dict[str, Any], client: dict[str, Any]) -> None:
    """Only call after successful creation, never during discovery or import."""
    with db_session() as connection:
        connection.execute("BEGIN IMMEDIATE")
        row = _owner(connection, token)
        if (row is None or row["value_json"] is not None or not identity.get("ok")
                or row["account_id"] != identity["account"]["account_id"]
                or row["client_id"] != identity["client"]["client_id"]):
            raise ProfileOwnerConflict()
        proof = _proof(row, token, client.get("client_id"), client.get("client_uuid"), client.get("email"))
        connection.execute("INSERT INTO settings(key, value_json) VALUES (?, ?)",
                           (OWNER_PREFIX + str(row["client_id"]), proof))


def owned_profile_client(token: str, clients, *, account_id: int | None = None, deleting: bool = False):
    """Match by name only to detect conflicts. Authorize by durable proof."""
    candidates = [client for client in clients
                  if str(client.email or "").strip().lower() in {token, token + "@fwrouter.local"}]
    with db_session() as connection:
        row = _owner(connection, token)
    if not candidates and (row is None or row["value_json"] is None):
        return None
    if row is None or (account_id is not None and row["account_id"] != account_id):
        raise ProfileOwnerConflict()
    if not candidates and deleting and not row["enabled"] and not row["account_enabled"]:
        # Retry after native deletion but before the final account commit. A
        # renamed client retaining either identifier must still block cleanup.
        try:
            stored = json.loads(row["value_json"])
        except (ValueError, TypeError) as exc:
            raise ProfileOwnerConflict() from exc
        if (not isinstance(stored, list) or len(stored) != 4
                or not all(isinstance(item, str) and len(item) == 64 for item in stored)
                or _binding(row, token, stored[:3]) != row["value_json"]
                or any(_reference(value) in stored[:2] for other in clients
                       for value in (other.client_id, other.client_uuid))):
            raise ProfileOwnerConflict()
        return None
    if len(candidates) != 1:
        raise ProfileOwnerConflict()
    client = candidates[0]
    if (row["value_json"] != _proof(row, token, client.client_id, client.client_uuid, client.email)
            or any(other is not client and {other.client_id, other.client_uuid} & {client.client_id, client.client_uuid}
                   for other in clients)):
        raise ProfileOwnerConflict()
    return client


def unlink_deleted_client(client: dict[str, Any]) -> None:
    """Forget a standalone client only after independent, verified removal."""
    token = str(client.get("email") or "").strip().lower()
    if not token or not client.get("client_uuid") or not client.get("client_id"):
        return
    with db_session() as connection:
        row = _owner(connection, token)
        if row is not None and row["value_json"] is not None:
            proof = _proof(row, token, client["client_id"], client["client_uuid"], client["email"])
            connection.execute("DELETE FROM settings WHERE key=? AND value_json=?",
                               (OWNER_PREFIX + str(row["client_id"]), proof))


def retire_profile_owner(connection, token: str) -> list[str]:
    """Collect only proven local projections in the final delete transaction."""
    row = _owner(connection, token)
    if row is None or row["value_json"] is None:
        return []
    ids = []
    for subject_id, client_id, client_uuid, email in connection.execute(
        """SELECT subject_id, json_extract(metadata_json, '$.detail.client_id'),
                  json_extract(metadata_json, '$.detail.client_uuid'), json_extract(metadata_json, '$.detail.email')
           FROM subjects WHERE implementation_kind='xray' AND subject_type='explicit_external_client'
             AND subject_role='vless_client' AND lower(json_extract(metadata_json, '$.detail.email'))=?""",
        (token,),
    ):
        if row["value_json"] == _proof(row, token, client_id, client_uuid, email):
            ids.append(subject_id)
    connection.execute("DELETE FROM settings WHERE key=?", (OWNER_PREFIX + str(row["client_id"]),))
    return ids
