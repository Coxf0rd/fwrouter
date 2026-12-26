from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from fwrouter_api.adapters.xray_common import xray_writer_guard
from fwrouter_api.services import rules as rules_service
from fwrouter_api.services.rules_state_files import ManualDraftConflict, _read_manual_pair, get_manual_rules_texts
from fwrouter_api.services.rules_state_metadata import (
    _repair_stale_running_rules_state,
    list_rules_metadata,
)
from fwrouter_api.services.rules_state_store import (
    _default_rules_paths,
    _read_json_if_exists,
    _rules_state_with_updates,
    get_rules_state,
)


def _manual_view(texts: dict[str, Any]) -> dict[str, Any]:
    return {
        "draft_version": texts["draft_version"],
        "draft_present": texts["draft_present"],
        "draft_text": texts["draft_text"] if texts["draft_present"] else None,
        "active_text": texts["active_text"] or None,
        "draft_validation": rules_service.validate_manual_rules(texts["draft_text"]),
        "active_validation": rules_service.validate_manual_rules(texts["active_text"]),
    }


def get_rules_overview() -> dict[str, Any]:
    state = _repair_stale_running_rules_state(get_rules_state())
    texts = get_manual_rules_texts(state=state)
    metadata = texts["metadata"] if isinstance(texts["metadata"], dict) else {}
    return {
        "state": state,
        "metadata": list_rules_metadata(),
        "sources": {
            "configured": rules_service._configured_rules_sources(),
            "last_effective": {
                "versions": metadata.get("versions", {}),
                "source_urls": metadata.get("source_urls", {}),
                "fetch_summary": metadata.get("fetch_summary", {}),
            },
        },
        "manual": {
            **_manual_view(texts),
            "effective": texts["effective"],
        },
        "lists": {
            "static_direct_text": texts["static_direct_text"] or "",
            "big_direct_text": texts["big_direct_text"] or "",
            "big_vpn_text": texts["big_vpn_text"] or "",
        },
        "artifacts": {
            "effective_text": texts["effective_text"],
            "metadata": texts["metadata"],
            "candidate_json_path": str(_default_rules_paths()["effective_candidate_json_path"]),
            "candidate_text_path": str(_default_rules_paths()["effective_candidate_text_path"]),
        },
    }


def get_rules_summary() -> dict[str, Any]:
    state = _repair_stale_running_rules_state(get_rules_state())
    metadata_file = _read_json_if_exists(Path(state["metadata_path"]))
    metadata = metadata_file if isinstance(metadata_file, dict) else {}

    return {
        "state": state,
        "metadata": list_rules_metadata(),
        "sources": {
            "configured": rules_service._configured_rules_sources(),
            "last_effective": {
                "versions": metadata.get("versions", {}),
                "source_urls": metadata.get("source_urls", {}),
                "fetch_summary": metadata.get("fetch_summary", {}),
            },
        },
        "manual": _manual_view(_read_manual_pair(state)),
    }


def _manual_rules_audit_summary(text: str, *, present: bool = True) -> dict[str, Any]:
    validation = rules_service.validate_manual_rules(text)
    rules = validation.get("rules") if isinstance(validation.get("rules"), list) else []
    return {
        "present": present,
        "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "rule_count": len(rules),
        "valid": bool(validation.get("valid")),
    }


@xray_writer_guard()
def save_manual_draft(
    text: str, *, requested_by: str = "api", expected_draft_version: str | None = None,
) -> dict[str, Any]:
    with rules_service.db_session() as connection:
        connection.execute("BEGIN IMMEDIATE")
        # Job age is not proof that the full-update worker has stopped.
        active = connection.execute(
            "SELECT job_id, status FROM jobs WHERE job_type = ? AND status IN ('queued', 'running') LIMIT 1",
            (rules_service.JOB_TYPE_RULES_FULL_UPDATE,),
        ).fetchone()
        if active is not None:
            raise rules_service.JobLockConflictError(rules_service.LOCK_RULES_APPLY, dict(active))
        state = get_rules_state(connection)
        current = _read_manual_pair(state)
        if expected_draft_version is not None and current["draft_version"] != expected_draft_version:
            raise ManualDraftConflict
        if not current["draft_present"] or current["draft_text"] != text:
            _rules_state_with_updates(connection=connection, status="pending", error_code=None, error_message=None)
            _audit_draft_change(connection, current, text, requested_by)
            rules_service.atomic_write_text(Path(state["manual_draft_path"]), text)
    return get_rules_overview()


def _audit_draft_change(connection: Any, current: dict[str, Any], text: str, requested_by: str) -> None:
    from fwrouter_api.services.event_contract import current_event_context
    from fwrouter_api.services.events import create_event_context, write_audit_event

    entity_id = "manual-draft"
    request_id = current_event_context().get("request_id")
    write_audit_event(
        actor=requested_by,
        actor_attribution="caller_supplied",
        source="rules_admin_api",
        action="manual_rules_draft_changed",
        event_code="rules.manual_draft_changed",
        legacy_event_type="rules.manual_draft_changed",
        entity_type="rules",
        entity_id=entity_id,
        previous_value=_manual_rules_audit_summary(current["draft_text"], present=current["draft_present"]),
        new_value=_manual_rules_audit_summary(text),
        context=create_event_context(request_id=request_id, entity_id=entity_id),
        details={"entity_type": "rules", "outcome": "intent_committed"},
        connection=connection,
    )


def get_effective_rules() -> dict[str, Any]:
    texts = get_manual_rules_texts()
    return {
        "effective": texts["effective"],
        "effective_text": texts["effective_text"],
        "metadata": texts["metadata"],
        "paths": {
            "effective_json_path": str(texts["effective_json_path"]),
            "effective_text_path": str(texts["effective_text_path"]),
            "metadata_path": str(texts["metadata_path"]),
        },
    }
