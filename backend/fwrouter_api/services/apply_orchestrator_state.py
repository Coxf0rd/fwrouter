from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from fwrouter_api.db.connection import db_session
from fwrouter_api.services.core_bypass import get_core_bypass_state
from fwrouter_api.services.dataplane_status import build_runtime_enforcement_state
from fwrouter_api.services.rules import (
    mark_rules_job_failed,
)
from fwrouter_api.services.servers import (
    ensure_routing_global_state,
    update_subject_server_override_apply_status,
)
from fwrouter_api.services.subject_policy import (
    enrich_subject_with_effective_state,
)
from fwrouter_api.services.subject_server_override_codec import project_row
from fwrouter_api.services.subject_taxonomy import (
    LEGACY_TAILSCALE_SUBJECT_TYPES,
    LEGACY_SUBJECT_IDENTITIES,
    transparent_ingress_contract_for_subject,
    subject_follows_global_mode,
)
from fwrouter_api.services.subjects import list_subjects
from fwrouter_api.services.apply_orchestrator_results import _scoped_runtime_error_code, _scoped_runtime_message


def startup_routing_digest(routing: dict[str, Any]) -> str:
    """Bind all persisted routing fields without copying diagnostics into job input."""
    import hashlib
    import json

    return hashlib.sha256(json.dumps(routing, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def read_scoped_recovery_subjects() -> list[dict[str, Any]]:
    """Return active LAN and registered external subjects with a committed scoped mode."""

    from fwrouter_api.services.scoped_egress import _matcher_from_subject

    aliases = LEGACY_TAILSCALE_SUBJECT_TYPES
    placeholders = ", ".join("?" for _ in aliases)
    with db_session() as connection:
        rows = connection.execute(
            f"""
            SELECT subject_id, subject_type, implementation_kind, desired_mode, applied_mode, apply_state,
                   (SELECT ip_address FROM subject_lan WHERE subject_lan.subject_id=subjects.subject_id) AS lan_ip,
                   CASE WHEN subject_type != 'lan' AND json_valid(metadata_json)
                        THEN json_extract(metadata_json, '$.detail') END AS provider_detail
            FROM subjects
            WHERE is_active = 1
              AND is_deleted = 0
              AND (
                  subject_type = 'lan'
                  OR (
                      subject_type IN ({placeholders})
                      AND (implementation_kind IS NULL OR implementation_kind IN ('', 'unknown', {placeholders}))
                      AND subject_role IN ('unknown', 'external_network_source')
                      AND NOT EXISTS (
                          SELECT 1 FROM subjects AS other
                          WHERE other.stable_key = subjects.stable_key AND other.is_deleted = 0
                            AND other.subject_id != subjects.subject_id
                            AND other.subject_type IN ('external_network_client', {placeholders})
                      )
                  )
                  OR (
                      subject_type = 'external_network_client'
                      AND subject_role = 'external_network_source'
                  )
              )
              AND desired_mode IN ('direct', 'selective', 'vpn')
              AND applied_mode = desired_mode AND apply_state = 'clean'
              AND NOT EXISTS (
                  SELECT 1 FROM subject_user_overrides AS overrides
                  WHERE overrides.subject_id = subjects.subject_id
              )
            ORDER BY updated_at DESC, subject_id
            """,
            (*aliases, *aliases, *aliases),
        ).fetchall()

    subjects = []
    for row in rows:
        subject = dict(row)
        lan_ip = subject.pop("lan_ip")
        provider_detail = subject.pop("provider_detail")
        implementation = subject.pop("implementation_kind")
        if subject["subject_type"] in aliases:
            implementation = LEGACY_SUBJECT_IDENTITIES[subject["subject_type"]][1]
        if subject["subject_type"] != "lan" and not transparent_ingress_contract_for_subject(
            subject["subject_type"], implementation,
        ):
            continue
        try:
            if subject["subject_type"] == "lan":
                source = {**subject, "detail": {"ip_address": lan_ip}}
            else:
                source = {
                    **subject, "subject_type": "external_network_client", "implementation_kind": implementation,
                    "detail": json.loads(provider_detail) if provider_detail else {},
                }
            matcher = _matcher_from_subject(source).get("matcher")
            if matcher:
                subject["matcher"] = matcher
        except (TypeError, ValueError):
            # A malformed persisted address must never validate an older live rule.
            subject["matcher"] = None
        subjects.append(subject)
    return subjects


def _load_user_override_map() -> dict[str, dict[str, Any]]:
    with db_session() as connection:
        rows = connection.execute(
            """
            SELECT subject_id, override_mode, override_until, created_by, updated_at
            FROM subject_user_overrides
            WHERE override_mode IS NOT NULL
              AND override_until > CURRENT_TIMESTAMP
            """
        ).fetchall()
    return {str(row["subject_id"]): dict(row) for row in rows}


def _load_server_override_map() -> dict[str, dict[str, Any]]:
    with db_session() as connection:
        rows = connection.execute(
            """
            SELECT
                subject_id,
                selected_server_id,
                selected_target_kind,
                selected_until,
                apply_state,
                error_code,
                error_message,
                updated_at
            FROM subject_server_overrides
            WHERE (selected_target_kind = 'vpn_auto' OR selected_server_id IS NOT NULL)
              AND selected_until > CURRENT_TIMESTAMP
            """
        ).fetchall()
    return {
        str(row["subject_id"]): project_row(row)
        for row in rows
        if project_row(row) is not None
    }


def _project_future_subjects(
    *,
    current_subjects: list[dict[str, Any]],
    enrich: Callable[..., dict[str, Any]],
    routing: dict[str, Any],
    user_overrides: dict[str, dict[str, Any]],
    server_overrides: dict[str, dict[str, Any]],
    runtime_enforcement: dict[str, Any],
    bypass_state: dict[str, Any],
    desired_mode_updates: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    updates = desired_mode_updates or {}
    projected = []
    for current_subject in current_subjects:
        subject_id = str(current_subject["subject_id"])
        subject = dict(current_subject)
        if subject_id in updates:
            subject["desired_mode"] = updates[subject_id]
        projected.append(enrich(
            subject,
            routing=routing,
            user_override=user_overrides.get(subject_id),
            server_override=server_overrides.get(subject_id),
            runtime_enforcement=runtime_enforcement,
            bypass_state=bypass_state,
        ))
    return projected


def _load_subjects_with_overrides(
    *,
    routing: dict[str, Any],
    user_overrides: dict[str, dict[str, Any]],
    server_overrides: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    runtime_enforcement = build_runtime_enforcement_state()
    bypass_state = get_core_bypass_state()
    return _project_future_subjects(
        current_subjects=list_subjects(include_deleted=False, limit=1000),
        enrich=enrich_subject_with_effective_state,
        routing=routing,
        user_overrides=user_overrides,
        server_overrides=server_overrides,
        runtime_enforcement=runtime_enforcement,
        bypass_state=bypass_state,
    )


def _subject_follows_global(subject: dict[str, Any]) -> bool:
    return subject_follows_global_mode(str(subject["subject_type"]))


def _routing_mode(routing: dict[str, Any] | None) -> str:
    state = routing or {}
    return str(state.get("applied_mode") or state.get("desired_mode") or "direct")


def _persist_global_error(*, code: str, message: str) -> None:
    ensure_routing_global_state()
    with db_session() as connection:
        connection.execute(
            """
            UPDATE routing_global_state
            SET
                apply_state = 'failed',
                error_code = ?,
                error_message = ?,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = 1
            """,
            (code, message),
        )


def _persist_subject_failure(subject_id: str) -> None:
    with db_session() as connection:
        connection.execute(
            """
            UPDATE subjects
            SET
                apply_state = 'failed',
                updated_at = CURRENT_TIMESTAMP
            WHERE subject_id = ?
            """,
            (subject_id,),
        )


def _update_subject_apply_state(subject_id: str, apply_state: str) -> None:
    with db_session() as connection:
        connection.execute(
            """
            UPDATE subjects
            SET
                apply_state = ?,
                updated_at = CURRENT_TIMESTAMP
            WHERE subject_id = ?
            """,
            (apply_state, subject_id),
        )


def _persist_rules_error(
    *,
    job_id: str,
    code: str,
    message: str,
    effective_artifact: dict[str, Any] | None = None,
) -> None:
    mark_rules_job_failed(
        job_id=job_id,
        code=code,
        message=message,
        update_type="manual_apply",
        effective_artifact=effective_artifact,
    )


def _find_subject_in_subjects(subjects: list[dict[str, Any]], subject_id: str) -> dict[str, Any] | None:
    for subject in subjects:
        if str(subject["subject_id"]) == subject_id:
            return subject
    return None


def _sync_subject_server_override_statuses(subjects: list[dict[str, Any]]) -> None:
    for subject in subjects:
        sid = str(subject["subject_id"])
        effective_state = subject.get("effective_state") if isinstance(subject, dict) else None
        runtime = effective_state.get("scoped_runtime") if isinstance(effective_state, dict) else None
        if not isinstance(runtime, dict):
            runtime = subject.get("scoped_runtime") if isinstance(subject, dict) else None
        if not isinstance(runtime, dict):
            status = str(subject.get("scoped_runtime_status") or "unknown")
        else:
            status = str(runtime.get("status") or "unknown")
        
        if status == "applied":
            update_subject_server_override_apply_status(sid, apply_state="clean")
        else:
            update_subject_server_override_apply_status(
                sid,
                apply_state="pending",
                error_code=_scoped_runtime_error_code(status),
                error_message=_scoped_runtime_message(status),
            )
