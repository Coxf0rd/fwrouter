"""Reviewed profile identity migration and one-time credential adoption."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Any

from fwrouter_api.adapters.xray_common import xray_writer_guarded
from fwrouter_api.db.connection import db_session
from fwrouter_api.services.subject_taxonomy import subject_slug
from fwrouter_api.services.subscription_node_identity import IdentityConflict


def migrate_xray_subject_credentials(connection: sqlite3.Connection) -> int:
    """Backfill native identities in the caller's bootstrap/import transaction.

    A management ID alone is never credential evidence. Require the exact
    native record captured by the Xray adapter and its stable owner. Validate
    every candidate before writing, without touching unrelated metadata.
    """
    updates = []
    for subject_id, stable_key, raw in connection.execute(
        """SELECT subject_id, stable_key, metadata_json FROM subjects
           WHERE implementation_kind='xray' AND subject_type='explicit_external_client'
             AND json_extract(metadata_json, '$.detail.client_id') IS NOT NULL
             AND COALESCE(trim(json_extract(metadata_json, '$.detail.client_uuid')), '')=''"""
    ):
        metadata = json.loads(raw)
        detail = metadata["detail"]
        source = detail.get("source")
        native_id = source.get("id") if isinstance(source, dict) else None
        if (
            metadata.get("source") != "xray_adapter" or metadata.get("provider") != "xray"
            or not isinstance(native_id, str) or not subject_slug(native_id)
            or not isinstance(detail.get("client_id"), str) or not detail["client_id"].strip()
            or not isinstance(detail.get("email"), str) or not detail["email"].strip()
            or subject_id != stable_key or subject_id != "xray:" + subject_slug(native_id)
            or str(source.get("email") or "").strip() != str(detail.get("email") or "").strip()
        ):
            raise IdentityConflict("IDENTITY_XRAY_CREDENTIAL_UNPROVEN")
        updates.append((native_id.strip(), subject_id))
    if updates:
        connection.executemany(
            """UPDATE subjects SET metadata_json=json_set(metadata_json, '$.detail.client_uuid', ?)
               WHERE subject_id=?""", updates,
        )
    return len(updates)


def _verify_schema24_profile_witness(
    *, server_id: str, stored_raw: dict[str, Any], profile: dict[str, Any],
    expected_provenance: dict[str, Any],
) -> bool:
    """Prove a schema-24 JSON-profile target from its exact stored raw projection.

    Older rows predate persisted profile provenance. Reparse the operator's
    canonical witness with the current pure parser and require its complete
    normalized proxy projection to match the stored row. Only the two fields
    introduced for this migration flow may be absent/ignored.
    """
    if not isinstance(profile, dict) or server_id != "sub:" + str(expected_provenance.get("content") or ""):
        return False
    marker = stored_raw.get("_fwrouter_identity_migration_required")
    if marker is not None and marker is not True:
        return False
    if (
        stored_raw.get("_fwrouter_raw_identity_sha256") != expected_provenance.get("content")
        or stored_raw.get("_fwrouter_parser_format") != "json_profile"
        or stored_raw.get("_fwrouter_server_id") != server_id
    ):
        return False
    try:
        from fwrouter_api.adapters.subscription import _servers_from_json_profile

        parsed_servers, _diagnostics = _servers_from_json_profile(profile)
    except Exception:
        return False
    if len(parsed_servers) != 1:
        return False
    parsed = parsed_servers[0]
    if (
        parsed.server_id != server_id
        or parsed.parser_format != "json_profile"
        or hashlib.sha256(str(parsed.raw_identity or "").encode("utf-8")).hexdigest()
        != expected_provenance.get("content")
        or parsed.raw.get("_fwrouter_profile_provenance") != expected_provenance
    ):
        return False
    expected_raw = dict(parsed.raw)
    expected_raw.pop("_fwrouter_profile_provenance", None)
    expected_raw.pop("_fwrouter_identity_migration_required", None)
    normalized_stored = dict(stored_raw)
    normalized_stored.pop("_fwrouter_profile_provenance", None)
    normalized_stored.pop("_fwrouter_identity_migration_required", None)
    return normalized_stored == expected_raw


@xray_writer_guarded
def migrate_subscription_profile_identities(
    mappings: list[dict[str, Any]], *, expected_selection_revision: int | None = None,
    expected_identity_digest: str | None = None, apply: bool = False,
    expected_plan_sha256: str | None = None, checkpoint_sha256: str | None = None,
) -> dict[str, Any]:
    """Preview or install reviewed identity continuity without native changes.

    Preview is rollback-only. Apply requires the exact digest returned by a
    preview so source ownership, identity preimage, and selection revision are
    revalidated under the shared writer reservation.
    """
    from fwrouter_api.services.subscription_node_identity import (
        migrate_profile_identity, retain_credentials, origin_server_id_for_server,
        credentials_for_scope, canonical_digest, profile_provenance,
    )
    from fwrouter_api.services.subscription_profiles import _subscription_email
    from fwrouter_api.services.vpn_auto_selection_state import (
        read_selection_revision, advance_selection_revision,
    )
    if not mappings or len(mappings) > 256:
        raise IdentityConflict("IDENTITY_MIGRATION_MANIFEST_INVALID")
    if checkpoint_sha256 is not None and (
        len(checkpoint_sha256) != 64 or any(char not in "0123456789abcdef" for char in checkpoint_sha256)
    ):
        raise IdentityConflict("IDENTITY_MIGRATION_CHECKPOINT_DIGEST_INVALID")
    from fwrouter_api.services import xray_subscription_service as generation
    from fwrouter_api.db.connection import get_db_path
    from fwrouter_api.db.schema_state import EXPECTED_SCHEMA_VERSION, inspect_database_schema
    db_path = get_db_path()
    if not db_path.is_file():
        raise IdentityConflict("IDENTITY_DATABASE_UNAVAILABLE")
    schema_connection = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5.0)
    schema_connection.row_factory = sqlite3.Row
    try:
        schema_state = inspect_database_schema(schema_connection)
    finally:
        schema_connection.close()
    if schema_state.get("actual_schema_version") != EXPECTED_SCHEMA_VERSION:
        raise IdentityConflict("IDENTITY_SCHEMA_UPGRADE_REQUIRED")
    checkpoint_path = generation._xray_generation_checkpoint_path(generation._xray_adapter())
    if checkpoint_path.exists() and checkpoint_sha256 is None:
        raise IdentityConflict("IDENTITY_MIGRATION_CHECKPOINT_DIGEST_REQUIRED")
    if checkpoint_sha256 is not None and not checkpoint_path.is_file():
        raise IdentityConflict("IDENTITY_MIGRATION_CHECKPOINT_UNAVAILABLE")
    if checkpoint_sha256 is not None:
        try:
            actual_checkpoint_sha256 = hashlib.sha256(checkpoint_path.read_bytes()).hexdigest()
        except OSError as exc:
            raise IdentityConflict("IDENTITY_MIGRATION_CHECKPOINT_UNAVAILABLE") from exc
        if actual_checkpoint_sha256 != checkpoint_sha256:
            raise IdentityConflict("IDENTITY_MIGRATION_CHECKPOINT_STALE")
    old_ids = [str(item.get("old_server_id") or "") for item in mappings]
    new_ids = [str(item.get("new_server_id") or "") for item in mappings]
    if len(set(old_ids)) != len(old_ids) or len(set(new_ids)) != len(new_ids):
        raise IdentityConflict("IDENTITY_MIGRATION_AMBIGUOUS")
    with db_session() as connection:
        connection.execute("BEGIN IMMEDIATE")
        current_revision = read_selection_revision(connection)
        persisted = generation._projected_credentials(connection, active_only=True)
        identity_digest = canonical_digest(sorted((value, key) for key, value in persisted.items()))
        if expected_selection_revision is not None and current_revision != expected_selection_revision:
            raise IdentityConflict("IDENTITY_MIGRATION_SELECTION_STALE")
        if expected_identity_digest is not None and identity_digest != expected_identity_digest:
            raise IdentityConflict("IDENTITY_MIGRATION_PREIMAGE_STALE")
        source_preimage = {
            "identities": [dict(row) for row in connection.execute(
                "SELECT * FROM subscription_node_identities ORDER BY identity_id")],
            "aliases": [dict(row) for row in connection.execute(
                "SELECT * FROM subscription_node_aliases ORDER BY server_id")],
            "credentials": [dict(row) for row in connection.execute(
                "SELECT * FROM subscription_node_credentials ORDER BY scope, identity_id")],
            "credential_history": [dict(row) for row in connection.execute(
                "SELECT * FROM subscription_node_credential_history ORDER BY client_uuid")],
            "memberships": [dict(row) for row in connection.execute(
                "SELECT source_id, server_id, is_active FROM subscription_server_memberships "
                "ORDER BY source_id, server_id")],
            "servers": [dict(row) for row in connection.execute(
                "SELECT server_id, inventory_state, raw_json FROM servers ORDER BY server_id")],
        }
        plan_sha256 = canonical_digest({
            "manifest_sha256": canonical_digest(mappings),
            "selection_revision": current_revision,
            "identity_preimage_sha256": identity_digest,
            "source_preimage_sha256": canonical_digest(source_preimage),
            "checkpoint_sha256": checkpoint_sha256,
        })
        if apply and not expected_plan_sha256:
            raise IdentityConflict("IDENTITY_MIGRATION_PLAN_DIGEST_REQUIRED")
        if expected_plan_sha256 is not None and expected_plan_sha256 != plan_sha256:
            raise IdentityConflict("IDENTITY_MIGRATION_PLAN_STALE")
        tokens = [str(row["token"]) for row in connection.execute(
            "SELECT c.token FROM subscription_clients c JOIN subscription_accounts a "
            "ON a.account_id=c.account_id WHERE c.enabled=1 AND a.enabled=1 ORDER BY c.token"
        )]
        changed = 0
        inventory_changed = False
        for item in mappings:
            old_id = str(item["old_server_id"])
            origin_id = origin_server_id_for_server(connection, old_id)
            target_id = str(item["new_server_id"])
            target_row = connection.execute(
                "SELECT raw_json, inventory_state FROM servers WHERE server_id=?", (target_id,),
            ).fetchone()
            if not target_row or target_row["inventory_state"] != "active":
                raise IdentityConflict("IDENTITY_MIGRATION_SERVER_UNAVAILABLE")
            target_raw = json.loads(target_row["raw_json"] or "{}")
            expected_provenance = profile_provenance(item["new_profile"])
            if "_fwrouter_profile_provenance" in target_raw:
                if target_raw.get("_fwrouter_profile_provenance") != expected_provenance:
                    raise IdentityConflict("IDENTITY_MIGRATION_STORED_WITNESS_MISMATCH")
            else:
                if not _verify_schema24_profile_witness(
                    server_id=target_id, stored_raw=target_raw,
                    profile=item["new_profile"], expected_provenance=expected_provenance,
                ):
                    raise IdentityConflict("IDENTITY_MIGRATION_STORED_WITNESS_MISMATCH")
            for scope, email in [
                *(("subscription:" + token, _subscription_email(token, origin_id)) for token in tokens),
                ("vpn-auto", generation._vpn_auto_xray_client_email(origin_id)),
            ]:
                retained_scope = credentials_for_scope(connection, scope)
                existing = retained_scope.get(old_id)
                if existing and existing["revoked"]:
                    continue
                if email not in persisted:
                    raise IdentityConflict("IDENTITY_MIGRATION_CREDENTIAL_PREIMAGE_MISSING")
                retain_credentials(connection, scope=scope, server_id=old_id,
                                   client_uuid=persisted[email], client_email=email)
            prior = connection.execute("SELECT identity_id FROM subscription_node_aliases WHERE server_id=?",
                                       (str(item["new_server_id"]),)).fetchone()
            migrate_profile_identity(
                connection, old_server_id=old_id, new_server_id=str(item["new_server_id"]),
                old_profile=item["old_profile"], new_profile=item["new_profile"],
                expected_revision=int(item["expected_identity_revision"]),
                allow_profile_change=True,
                operator_plan_sha256=plan_sha256,
                checkpoint_sha256=checkpoint_sha256,
            )
            target_raw.pop("_fwrouter_identity_migration_required", None)
            target_raw["_fwrouter_profile_provenance"] = expected_provenance
            target_raw_json = json.dumps(
                target_raw, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
            )
            inventory_changed = inventory_changed or target_raw_json != str(target_row["raw_json"] or "")
            connection.execute(
                "UPDATE servers SET raw_json=? WHERE server_id=? AND inventory_state='active'",
                (target_raw_json, target_id),
            )
            changed += int(prior is None)
        revision = current_revision
        if changed:
            revision = advance_selection_revision(connection, expected_revision=current_revision)
            if revision is None:
                raise IdentityConflict("IDENTITY_MIGRATION_SELECTION_STALE")
        if apply and inventory_changed:
            # The reviewed migration changes exact raw_json bytes covered by
            # the inventory digest. Advance its admission marker in this same
            # transaction, but never treat the new generation as applied.
            from fwrouter_api.services.subscription import _write_subscription_inventory_candidate

            _write_subscription_inventory_candidate(connection, force_pending=True)
        if not apply:
            connection.rollback()
    return {"ok": True, "status": "applied" if apply else "dry_run",
            "mappings_count": len(mappings), "changed_count": changed,
            "preserved_identity_count": len(persisted), "selection_revision": revision,
            "identity_preimage_sha256": identity_digest, "plan_sha256": plan_sha256,
            "checkpoint_sha256": checkpoint_sha256,
            "native_applied": False, "public_snapshots_changed": False,
            "fresh_generation_required": True}
