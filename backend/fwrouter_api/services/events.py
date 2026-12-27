from __future__ import annotations

import json
import hashlib
from datetime import datetime, timezone
from pathlib import Path
import re
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, Field

from fwrouter_api.core.config import get_settings
from fwrouter_api.db.connection import db_session
from fwrouter_api.services.event_contract import (
    EVENT_SCHEMA_VERSION,
    bounded_event_message,
    database_timestamp,
    event_context_from_details,
    normalize_event_details,
    sanitize_value,
)
from fwrouter_api.services.jsonl_io import append_jsonl


EventCategory = Literal["audit", "operational", "diagnostic"]
EventSeverity = Literal["debug", "info", "warning", "error"]

CORE_EVENT_CODE_CATALOG: dict[str, EventCategory] = {
    "job.terminal_outcome": "audit",
    "provider_operation_verified": "operational",
    "provider_operation_unconfirmed": "operational",
    "provider_emergency_direct": "operational",
    "provider_vpn_reentry": "operational",
    "user_action": "audit",
    "config_change": "audit",
    "manual_apply": "audit",
    "client.alias_changed": "audit",
    "client.created": "audit",
    "client.deleted": "audit",
    "client.mode_changed": "audit",
    "server.preferences_changed": "audit",
    "client_list.show_inactive_changed": "audit",
    "client_list.mutation_denied": "operational",
    "client_list.mutation_conflict": "operational",
    "server.vpn_auto_membership_changed": "audit",
    "server.assignment_changed": "audit",
    "module.desired_state_changed": "audit",
    "module.lifecycle_changed": "audit",
    "subscription.source_added": "audit",
    "subscription.source_delete_requested": "audit",
    "subscription.configuration_changed": "audit",
    "subscription.provider_configuration_changed": "audit",
    "subscription.identity_disabled": "audit",
    "external_connection.registry_changed": "audit",
    "core.bypass_enabled": "audit",
    "core.bypass_disabled": "audit",
    "rules.manual_draft_changed": "audit",
    "rules.manual_set_activated": "audit",
    "rules.external_sources_applied": "audit",
    "routing.global_mode_changed": "audit",
    "routing.selective_default_changed": "audit",
    "routing.server_mode_changed": "audit",
    "routing.global_fixed_server_changed": "audit",
    "client.create_failed": "operational",
    "client.delete_failed": "operational",
    "client.alias_update_failed": "operational",
    "admin.audit_event_missing": "operational",
    "client.mode_apply_failed": "operational",
    "server.assignment_apply_failed": "operational",
    "apply_started": "operational",
    "apply_finished": "operational",
    "apply_completed": "operational",
    "apply_failed": "operational",
    "apply_dry_run_completed": "operational",
    "subscription_refresh_applied": "operational",
    "subscription_refresh_partial": "operational",
    "subscription_refresh_failed": "operational",
    "subscription_refresh_unconfirmed": "operational",
    "subscription_refresh_apply_failed": "operational",
    "server_selection_noop": "operational",
    "subscription_source_delete_applied": "operational",
    "subscription_source_delete_apply_failed": "operational",
    "manual_rules_apply_completed": "operational",
    "manual_rules_apply_failed": "operational",
    "runtime_failed": "operational",
    "reconcile_drift": "operational",
    "failover": "operational",
    "HEALTH_MEMBER_STATE_CHANGED": "diagnostic",
    "HEALTH_MEMBER_RECOVERED": "diagnostic",
    "HEALTH_GROUP_PROBE_TRANSITION": "diagnostic",
    "HEALTH_EFFECTIVE_MEMBER_CHANGED": "diagnostic",
}

AUDIT_EVENT_TYPES = {"user_action", "config_change", "manual_apply"}
OPERATIONAL_EVENT_TYPES = {
    "apply_started",
    "apply_finished",
    "runtime_failed",
    "reconcile_drift",
    "failover",
}
DIAGNOSTIC_EVENT_TYPES = {
    "probe_result",
    "debug_dump",
    "materialization_details",
    "mihomo.stage_input_context_changed",
}
DIAGNOSTIC_LEGACY_EVENT_TYPES = {
    "vpn_watchdog_healthy",
    "vpn_watchdog_no_traffic",
    "xray_binding_materialized",
    "mihomo_candidate_config_written",
    "mihomo_candidate_config_validated",
    "mihomo_candidate_promoted",
    "mihomo_selective_default_fast_reconciled",
}

CORE_EVENT_CODE_CATALOG.update({
    code: "diagnostic"
    for code in DIAGNOSTIC_EVENT_TYPES | DIAGNOSTIC_LEGACY_EVENT_TYPES
})


class EventContext(BaseModel):
    request_id: str | None = None
    job_id: str | None = None
    apply_id: str | None = None
    entity_id: str | None = None
    server_id: str | None = None
    connection_id: str | None = None
    workflow_id: str | None = None
    causation_id: str | None = None
    correlation_id: str | None = None
    recovery_attempt_id: str | None = None


class AuditEvent(BaseModel):
    event_id: str
    timestamp: str
    actor: str | None = None
    actor_attribution: str | None = None
    source: str | None = None
    request_id: str | None = None
    action: str
    entity_type: str | None = None
    entity_id: str | None = None
    result: str
    previous_value: Any = None
    new_value: Any = None
    job_id: str | None = None
    apply_id: str | None = None
    server_id: str | None = None
    connection_id: str | None = None
    component: str = "fwrouter-api"
    event_code: str = Field(min_length=1, pattern=r".*\S.*")
    schema_version: int = EVENT_SCHEMA_VERSION
    workflow_id: str | None = None
    causation_id: str | None = None
    details: dict[str, Any] = Field(default_factory=dict)


class OperationalEvent(BaseModel):
    event_id: str
    timestamp: str
    severity: EventSeverity
    event_type: str
    entity_type: str | None = None
    entity_id: str | None = None
    job_id: str | None = None
    apply_id: str | None = None
    request_id: str | None = None
    server_id: str | None = None
    connection_id: str | None = None
    component: str = "fwrouter-api"
    event_code: str = Field(min_length=1, pattern=r".*\S.*")
    schema_version: int = EVENT_SCHEMA_VERSION
    operation: str | None = None
    outcome: str | None = None
    workflow_id: str | None = None
    causation_id: str | None = None
    recovery_attempt_id: str | None = None
    reconcile_state: str | None = None
    message: str
    details: dict[str, Any] = Field(default_factory=dict)


class DiagnosticEvent(BaseModel):
    event_id: str
    timestamp: str
    severity: EventSeverity
    event_type: str
    component: str = "general"
    entity_type: str | None = None
    entity_id: str | None = None
    request_id: str | None = None
    job_id: str | None = None
    apply_id: str | None = None
    server_id: str | None = None
    connection_id: str | None = None
    event_code: str = Field(min_length=1, pattern=r".*\S.*")
    schema_version: int = EVENT_SCHEMA_VERSION
    operation: str | None = None
    outcome: str | None = None
    workflow_id: str | None = None
    causation_id: str | None = None
    recovery_attempt_id: str | None = None
    message: str
    details: dict[str, Any] = Field(default_factory=dict)


class EventSummary(BaseModel):
    last_error: OperationalEvent | None = None
    last_drift: OperationalEvent | None = None
    last_apply: OperationalEvent | None = None
    last_change: AuditEvent | OperationalEvent | None = None


def _utc_timestamp() -> str:
    return datetime.now(timezone.utc).isoformat()


def _json_dumps(value: dict[str, Any] | None) -> str | None:
    if value is None:
        return None
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _json_loads(value: str | None) -> dict[str, Any]:
    if not value:
        return {}
    try:
        loaded = json.loads(value)
    except json.JSONDecodeError:
        return {"raw": value}
    if isinstance(loaded, dict):
        return loaded
    return {"value": loaded}


def _parse_timestamp(value: Any) -> datetime:
    raw = str(value or "").strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    if " " in raw and "T" not in raw:
        raw = raw.replace(" ", "T") + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return datetime.min.replace(tzinfo=timezone.utc)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _safe_severity(value: Any) -> EventSeverity:
    severity = str(value or "info").strip().lower()
    if severity in {"debug", "info", "warning", "error"}:
        return severity  # type: ignore[return-value]
    return "info"


def _safe_component(value: str | None) -> str:
    normalized = "".join(
        character if character.isalnum() or character in {"-", "_"} else "_"
        for character in str(value or "general")
    ).strip("_")
    return normalized or "general"


def _required_event_code(value: str) -> str:
    code = str(value or "").strip()
    if not code:
        raise ValueError("event_code must be a non-empty stable code")
    return code[:256]


def safe_actor_identifier(value: Any) -> str:
    candidate = str(value or "api").strip()
    if len(candidate) <= 64 and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:@-]*", candidate):
        return candidate
    return "api"


def safe_human_label(value: Any, *, entity_id: Any = None) -> str | None:
    """Return a bounded non-credential label suitable for journal summaries."""
    if not isinstance(value, str):
        return None
    label = " ".join(value.split()).strip()
    if (
        not label or len(label) > 120 or label == str(entity_id or "").strip()
        or ":" in label or "/" in label or "@" in label
        or label.lower().startswith("fwrouter-e2e-")
        or any(marker in label.lower() for marker in ("password", "passwd", "token", "secret", "credential", "subscription_uri"))
        or (len(label) == 36 and label.count("-") == 4)
        or (len(label) >= 32 and all(char.isalnum() or char in "_-" for char in label))
    ):
        return None
    return label


def _safe_audit_entity_id(entity_type: str | None, entity_id: str | None) -> str | None:
    value = str(entity_id or "").strip()
    if not value:
        return None
    if value.startswith("xray-client:"):
        return value
    is_external_client = str(entity_type or "").lower() == "external_client"
    is_xray_subject = str(entity_type or "").lower() == "subject" and value.lower().startswith("xray:")
    if is_external_client or is_xray_subject:
        raw_identity = value.split(":", 1)[1] if is_xray_subject else value
        digest = hashlib.sha256(raw_identity.encode("utf-8")).hexdigest()[:20]
        return f"xray-client:{digest}"
    return value


def _sanitize_audit_payload(value: Any, *, entity_type: str | None = None) -> Any:
    if isinstance(value, dict):
        safe: dict[str, Any] = {}
        for key, item in value.items():
            normalized = re.sub(r"[^a-z0-9]", "", str(key).lower())
            if normalized in {"clientid", "clientuuid", "subscriptiontoken"}:
                safe[str(key)] = "[REDACTED]"
            elif normalized in {"entityid", "subjectid"} and isinstance(item, str):
                safe[str(key)] = _safe_audit_entity_id(entity_type, item)
            else:
                safe[str(key)] = _sanitize_audit_payload(item, entity_type=entity_type)
        return sanitize_value(safe)
    if isinstance(value, (list, tuple)):
        return [_sanitize_audit_payload(item, entity_type=entity_type) for item in value]
    return sanitize_value(value)


def _snapshot_event_entity_label(connection: Any, entity_type: str | None, entity_id: str | None) -> str | None:
    if connection is None or not entity_id:
        return None
    normalized_type = str(entity_type or "").lower()
    query = {
        "subject": "SELECT COALESCE(NULLIF(alias, ''), display_name) AS label FROM subjects WHERE subject_id = ?",
        "client": "SELECT COALESCE(NULLIF(alias, ''), display_name) AS label FROM subjects WHERE subject_id = ?",
        "server": "SELECT server_name AS label FROM servers WHERE server_id = ?",
        "module": "SELECT module_name AS label FROM modules WHERE module_name = ?",
    }.get(normalized_type)
    if not query:
        return None
    row = connection.execute(query, (entity_id,)).fetchone()
    return safe_human_label(row["label"], entity_id=entity_id) if row else None


def _membership_server_ids(value: Any) -> list[str]:
    ids = value.get("server_ids") if isinstance(value, dict) else None
    return [item for item in ids[:1000] if isinstance(item, str)] if isinstance(ids, list) else []


def _server_name_snapshots(connection: Any, server_ids: list[str]) -> dict[str, str]:
    unique_ids = list(dict.fromkeys(item for item in server_ids if item))[:1000]
    if connection is None or not unique_ids:
        return {}
    placeholders = ",".join("?" for _ in unique_ids)
    rows = connection.execute(
        f"SELECT server_id, server_name FROM servers WHERE server_id IN ({placeholders})", unique_ids
    ).fetchall()
    return {
        str(row["server_id"]): label
        for row in rows
        if (label := safe_human_label(row["server_name"], entity_id=row["server_id"]))
    }


def _validate_event_code_category(event_code: str, category: EventCategory) -> str:
    code = _required_event_code(event_code)
    known_category = CORE_EVENT_CODE_CATALOG.get(code)
    if known_category and known_category != category:
        raise ValueError(f"event_code {code} belongs to category {known_category}, not {category}")
    return code


def _append_jsonl(path: Path, payload: dict[str, Any]) -> None:
    append_jsonl(path, json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n")


def create_event_context(
    *,
    request_id: str | None = None,
    job_id: str | None = None,
    apply_id: str | None = None,
    entity_id: str | None = None,
    server_id: str | None = None,
    connection_id: str | None = None,
    workflow_id: str | None = None,
    causation_id: str | None = None,
    correlation_id: str | None = None,
    recovery_attempt_id: str | None = None,
) -> EventContext:
    supplied = {
        key: value for key, value in {
            "request_id": request_id,
            "job_id": job_id,
            "apply_id": apply_id,
            "entity_id": entity_id,
            "server_id": server_id,
            "connection_id": connection_id,
            "workflow_id": workflow_id,
            "causation_id": causation_id,
            "correlation_id": correlation_id,
            "recovery_attempt_id": recovery_attempt_id,
        }.items() if value is not None
    }
    return EventContext(**event_context_from_details(supplied))


def classify_event(
    event_type: str,
    *,
    details: dict[str, Any] | None = None,
    event_code: str | None = None,
) -> EventCategory:
    normalized = str(event_type or "").strip().lower()
    details = details or {}
    catalog_category = CORE_EVENT_CODE_CATALOG.get(str(event_code or details.get("event_code") or "").strip())
    if catalog_category:
        return catalog_category
    if str(details.get("event_category") or "").strip().lower() in {
        "audit",
        "operational",
        "diagnostic",
    }:
        return str(details["event_category"]).strip().lower()  # type: ignore[return-value]
    if normalized in AUDIT_EVENT_TYPES:
        return "audit"
    if normalized in OPERATIONAL_EVENT_TYPES:
        return "operational"
    if normalized in DIAGNOSTIC_EVENT_TYPES or normalized in DIAGNOSTIC_LEGACY_EVENT_TYPES:
        return "diagnostic"
    if normalized.startswith("mutation_"):
        return "audit"
    if normalized.startswith("core_bypass_"):
        return "audit"
    if "config_change" in normalized or normalized.endswith("_updated"):
        return "audit"
    if "probe" in normalized or "debug" in normalized:
        return "diagnostic"
    if "materializ" in normalized and "failed" not in normalized:
        return "diagnostic"
    if "drift" in normalized:
        return "operational"
    if "failover" in normalized or "switched" in normalized:
        return "operational"
    if "failed" in normalized or "failure" in normalized or "error" in normalized:
        return "operational"
    if normalized.startswith("apply_") or normalized.startswith("runtime_"):
        return "operational"
    return "operational"


def known_event_category_for_retention(
    event_type: str,
    *,
    details: dict[str, Any] | None = None,
    event_code: str | None = None,
) -> EventCategory | None:
    """Classify only categories grounded in the existing event contract.

    Normal event reads retain their legacy fallback behavior. Retention instead
    holds unknown or malformed records because they cannot safely be assumed to
    be ordinary operational diagnostics.
    """
    supplied = details if isinstance(details, dict) else {}
    code = str(event_code or supplied.get("event_code") or "").strip()
    if code in CORE_EVENT_CODE_CATALOG:
        return CORE_EVENT_CODE_CATALOG[code]
    if "event_category" in supplied:
        category = str(supplied.get("event_category") or "").strip().lower()
        if category in {"audit", "operational", "diagnostic"}:
            return classify_event(event_type, details=supplied, event_code=code)
        return None

    normalized = str(event_type or "").strip().lower()
    recognized_pattern = (
        normalized.startswith("mutation_") or normalized.startswith("core_bypass_")
        or "config_change" in normalized or normalized.endswith("_updated")
        or "probe" in normalized or "debug" in normalized
        or ("materializ" in normalized and "failed" not in normalized)
        or "drift" in normalized or "failover" in normalized or "switched" in normalized
        or "failed" in normalized or "failure" in normalized or "error" in normalized
        or normalized.startswith("apply_") or normalized.startswith("runtime_")
    )
    if (normalized in AUDIT_EVENT_TYPES or normalized in OPERATIONAL_EVENT_TYPES
            or normalized in DIAGNOSTIC_EVENT_TYPES or normalized in DIAGNOSTIC_LEGACY_EVENT_TYPES
            or recognized_pattern):
        return classify_event(event_type, details=supplied, event_code=code)
    return None


def _context_from_details(
    *,
    subject_id: str | None = None,
    details: dict[str, Any] | None = None,
) -> EventContext:
    details = details or {}
    return create_event_context(
        request_id=details.get("request_id"),
        job_id=details.get("job_id") or details.get("last_apply_job_id"),
        apply_id=details.get("apply_id"),
        entity_id=details.get("entity_id") or subject_id,
        server_id=details.get("server_id") or details.get("selected_server_id"),
        connection_id=details.get("connection_id"),
        workflow_id=details.get("workflow_id"),
        causation_id=details.get("causation_id"),
        correlation_id=details.get("correlation_id"),
        recovery_attempt_id=details.get("recovery_attempt_id") or details.get("attempt_id"),
    )


def _details_with_event_model(
    details: dict[str, Any] | None,
    *,
    category: EventCategory,
    context: EventContext,
) -> dict[str, Any]:
    from fwrouter_api.services.api_client_attribution import apply_attribution
    payload = sanitize_value(apply_attribution(details or {}))
    if not isinstance(payload, dict):
        payload = {}
    payload["event_category"] = category
    payload["event_context"] = context.model_dump(exclude_none=True)
    for key, value in context.model_dump(exclude_none=True).items():
        payload.setdefault(key, value)
    return payload


def _insert_operational_row(
    *,
    event_id: str,
    level: EventSeverity,
    event_type: str,
    subject_id: str | None,
    message: str,
    details: dict[str, Any],
    timestamp: str | None = None,
    connection: Any | None = None,
) -> dict[str, Any]:
    timestamp = timestamp or _utc_timestamp()
    def insert_row(target: Any) -> Any:
        target.execute(
            """
            INSERT INTO operational_logs (
                event_id,
                level,
                event_type,
                subject_id,
                message,
                details_json,
                created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (event_id, level, event_type, subject_id, message, _json_dumps(details), database_timestamp(timestamp)),
        )
        return target.execute(
            """
            SELECT event_id, level, event_type, subject_id, message, details_json, created_at
            FROM operational_logs
            WHERE event_id = ?
            """,
            (event_id,),
        ).fetchone()
    if connection is None:
        with db_session() as target:
            row = insert_row(target)
    else:
        row = insert_row(connection)
    return {
        "event_id": row["event_id"],
        "level": row["level"],
        "event_type": row["event_type"],
        "subject_id": row["subject_id"],
        "message": row["message"],
        "details": _json_loads(row["details_json"]),
        "created_at": row["created_at"],
    }


def write_audit_event(
    *,
    actor: str | None,
    source: str | None,
    action: str,
    event_code: str,
    legacy_event_type: str | None = None,
    entity_type: str | None = None,
    entity_id: str | None = None,
    result: str = "success",
    actor_attribution: str | None = None,
    previous_value: Any = None,
    new_value: Any = None,
    context: EventContext | None = None,
    details: dict[str, Any] | None = None,
    connection: Any | None = None,
    event_id: str | None = None,
) -> AuditEvent:
    snapshot_entity_id = entity_id or (context.entity_id if context else None)
    entity_id = _safe_audit_entity_id(entity_type, entity_id or (context.entity_id if context else None))
    context = context or create_event_context(entity_id=entity_id)
    if entity_id and context.entity_id != entity_id:
        context = context.model_copy(update={"entity_id": entity_id})
    event_id = str(event_id or uuid4())
    timestamp = _utc_timestamp()
    component = str((details or {}).get("component") or "fwrouter-api")
    enriched = _details_with_event_model(details, category="audit", context=context)
    if isinstance(enriched, dict):
        entity_label = _snapshot_event_entity_label(connection, entity_type, snapshot_entity_id)
        if entity_label:
            enriched.setdefault("entity_label", entity_label)
        if event_code == "server.vpn_auto_membership_changed":
            previous_ids = _membership_server_ids(previous_value)
            next_ids = _membership_server_ids(new_value)
            previous_set, next_set = set(previous_ids), set(next_ids)
            added_ids = [item for item in next_ids if item not in previous_set]
            removed_ids = [item for item in previous_ids if item not in next_set]
            labels_by_id = _server_name_snapshots(connection, added_ids + removed_ids)
            enriched.setdefault("objects_added", [labels_by_id[item] for item in added_ids if item in labels_by_id][:100])
            enriched.setdefault("objects_removed", [labels_by_id[item] for item in removed_ids if item in labels_by_id][:100])
    enriched = _sanitize_audit_payload(enriched, entity_type=entity_type)
    enriched.update({
        "actor": safe_actor_identifier(actor),
        "actor_attribution": actor_attribution,
        "source": source,
        "action": action,
        "result": result,
    })
    if previous_value is not None:
        enriched["previous_value"] = _sanitize_audit_payload(previous_value, entity_type=entity_type)
    if new_value is not None:
        enriched["new_value"] = _sanitize_audit_payload(new_value, entity_type=entity_type)
    enriched["outcome"] = str((details or {}).get("outcome") or "intent_committed")
    enriched = normalize_event_details(
        enriched, event_id=event_id, timestamp=timestamp,
        severity="info", component=component,
        event_category="audit", event_code=_validate_event_code_category(event_code, "audit"),
        event_type=legacy_event_type or action,
        api_identity_snapshot=enriched.get("api_identity") if isinstance(enriched.get("api_identity"), dict) else None,
        server_api_request_id=enriched.get("api_request_id") if isinstance(enriched.get("api_request_id"), str) else None,
    )
    row = _insert_operational_row(
        event_id=event_id,
        level="info",
        event_type=legacy_event_type or action,
        subject_id=entity_id if entity_type == "subject" else None,
        message=bounded_event_message(f"{action}: {result}", fallback=action),
        details=enriched,
        timestamp=timestamp,
        connection=connection,
    )
    return _audit_from_legacy(row)


def write_operational_event(
    *,
    severity: EventSeverity = "info",
    event_type: str,
    event_code: str,
    message: str,
    entity_type: str | None = None,
    entity_id: str | None = None,
    job_id: str | None = None,
    apply_id: str | None = None,
    reconcile_state: str | None = None,
    context: EventContext | None = None,
    details: dict[str, Any] | None = None,
) -> OperationalEvent:
    context = context or create_event_context(
        job_id=job_id,
        apply_id=apply_id,
        entity_id=entity_id,
    )
    event_id = str(uuid4())
    timestamp = _utc_timestamp()
    component = str((details or {}).get("component") or "fwrouter-api")
    stable_code = _required_event_code(event_code)
    legacy_diagnostic_alias = (
        stable_code == event_type
        and stable_code in DIAGNOSTIC_EVENT_TYPES | DIAGNOSTIC_LEGACY_EVENT_TYPES
    )
    category: EventCategory = "diagnostic" if legacy_diagnostic_alias else "operational"
    if not legacy_diagnostic_alias:
        _validate_event_code_category(stable_code, "operational")
    enriched = _details_with_event_model(details, category=category, context=context)
    if legacy_diagnostic_alias:
        enriched["event_code_compatibility"] = "legacy_event_type"
    enriched = normalize_event_details(
        enriched, event_id=event_id, timestamp=timestamp, severity=severity,
        component=component, event_category=category,
        event_code=stable_code, event_type=event_type,
        api_identity_snapshot=enriched.get("api_identity") if isinstance(enriched.get("api_identity"), dict) else None,
        server_api_request_id=enriched.get("api_request_id") if isinstance(enriched.get("api_request_id"), str) else None,
    )
    if reconcile_state:
        enriched["reconcile_state"] = reconcile_state
    row = _insert_operational_row(
        event_id=event_id,
        level=severity,
        event_type=event_type,
        subject_id=entity_id if entity_type == "subject" else None,
        message=bounded_event_message(message, fallback=event_type),
        details=enriched,
        timestamp=timestamp,
    )
    return _operational_from_legacy(row)


def write_diagnostic_event(
    *,
    component: str = "general",
    severity: EventSeverity = "debug",
    event_type: str,
    event_code: str,
    message: str,
    context: EventContext | None = None,
    details: dict[str, Any] | None = None,
) -> DiagnosticEvent:
    context = context or create_event_context()
    event_id = str(uuid4())
    timestamp = _utc_timestamp()
    enriched = _details_with_event_model(details, category="diagnostic", context=context)
    component = _safe_component(str((details or {}).get("component") or component))
    stable_code = _validate_event_code_category(event_code, "diagnostic")
    enriched = normalize_event_details(
        enriched, event_id=event_id, timestamp=timestamp, severity=severity,
        component=component, event_category="diagnostic",
        event_code=stable_code, event_type=event_type,
        api_identity_snapshot=enriched.get("api_identity") if isinstance(enriched.get("api_identity"), dict) else None,
        server_api_request_id=enriched.get("api_request_id") if isinstance(enriched.get("api_request_id"), str) else None,
    )
    event = DiagnosticEvent(
        event_id=event_id,
        timestamp=timestamp,
        severity=severity,
        event_type=event_type,
        component=component,
        entity_id=context.entity_id,
        request_id=context.request_id,
        job_id=context.job_id,
        apply_id=context.apply_id,
        server_id=context.server_id,
        connection_id=context.connection_id,
        message=bounded_event_message(message, fallback=event_type),
        details=enriched,
        event_code=enriched.get("event_code"),
        schema_version=EVENT_SCHEMA_VERSION,
        operation=enriched.get("operation"),
        outcome=enriched.get("outcome"),
        workflow_id=context.workflow_id,
        causation_id=context.causation_id,
        recovery_attempt_id=context.recovery_attempt_id,
    )
    _append_jsonl(
        get_settings().paths.technical_log_dir / f"{event.component}.jsonl",
        event.model_dump(mode="json"),
    )
    return event


def log_event(
    *,
    event_type: str,
    message: str,
    level: str = "info",
    subject_id: str | None = None,
    details: dict[str, Any] | None = None,
) -> AuditEvent | OperationalEvent | DiagnosticEvent:
    legacy_details = dict(details or {})
    legacy_code = str(legacy_details.get("event_code") or "").strip()
    if not legacy_code:
        legacy_details["event_code_compatibility"] = "legacy_event_type"
        legacy_code = str(event_type or "legacy.unknown")
    details = legacy_details
    category = classify_event(event_type, details=details)
    context = _context_from_details(subject_id=subject_id, details=details)
    if category == "audit":
        return write_audit_event(
            actor=(details or {}).get("actor") or (details or {}).get("requested_by"),
            source=(details or {}).get("source"),
            action=event_type,
            event_code=legacy_code,
            entity_type="subject" if subject_id else (details or {}).get("entity_type"),
            entity_id=context.entity_id,
            result=str((details or {}).get("result") or "success"),
            actor_attribution=(details or {}).get("actor_attribution"),
            context=context,
            details=details,
        )
    if category == "diagnostic":
        return write_diagnostic_event(
            component=str((details or {}).get("component") or "legacy"),
            severity=_safe_severity(level),
            event_type=event_type,
            event_code=legacy_code,
            message=message,
            context=context,
            details=details,
        )
    return write_operational_event(
        severity=_safe_severity(level),
        event_type=event_type,
        event_code=legacy_code,
        message=message,
        entity_type="subject" if subject_id else (details or {}).get("entity_type"),
        entity_id=context.entity_id,
        job_id=context.job_id,
        apply_id=context.apply_id,
        reconcile_state=(details or {}).get("reconcile_state"),
        context=context,
        details=details,
    )


def _mark_legacy_event_code(
    details: dict[str, Any], *, event_code: Any, event_type: str, schema_version: Any
) -> None:
    """Mark missing codes and pre-v2 event_type aliases for transitional UI handling."""
    try:
        version = int(schema_version) if schema_version is not None else 1
    except (TypeError, ValueError):
        version = 1
    if not event_code or (version < EVENT_SCHEMA_VERSION and str(event_code) == event_type):
        details["event_code_compatibility"] = "legacy_event_type"


def _audit_from_legacy(event: dict[str, Any]) -> AuditEvent:
    details = sanitize_value(event.get("details") if isinstance(event.get("details"), dict) else {})
    legacy_event_type = str(event.get("event_type") or details.get("action") or "")
    _mark_legacy_event_code(
        details, event_code=details.get("event_code"), event_type=legacy_event_type,
        schema_version=details.get("schema_version"),
    )
    context = _context_from_details(subject_id=event.get("subject_id"), details=details)
    return AuditEvent(
        event_id=str(event.get("event_id") or _stable_legacy_event_id(event)),
        timestamp=str(event.get("created_at") or event.get("timestamp") or ""),
        actor=details.get("actor") or details.get("requested_by"),
        actor_attribution=details.get("actor_attribution"),
        source=details.get("source"),
        request_id=context.request_id,
        action=str(details.get("action") or event.get("event_type") or ""),
        entity_type=details.get("entity_type") or ("subject" if event.get("subject_id") else None),
        entity_id=context.entity_id,
        result=str(details.get("result") or "unknown"),
        previous_value=details.get("previous_value"),
        new_value=details.get("new_value"),
        job_id=context.job_id,
        apply_id=context.apply_id,
        server_id=context.server_id,
        connection_id=context.connection_id,
        component=str(details.get("component") or "fwrouter-api"),
        event_code=details.get("event_code") or event.get("event_type"),
        schema_version=int(details.get("schema_version") or EVENT_SCHEMA_VERSION),
        workflow_id=context.workflow_id,
        causation_id=context.causation_id,
        details=details,
    )


def _operational_from_legacy(event: dict[str, Any]) -> OperationalEvent:
    details = sanitize_value(event.get("details") if isinstance(event.get("details"), dict) else {})
    legacy_event_type = str(event.get("event_type") or "")
    _mark_legacy_event_code(
        details, event_code=details.get("event_code"), event_type=legacy_event_type,
        schema_version=details.get("schema_version"),
    )
    context = _context_from_details(subject_id=event.get("subject_id"), details=details)
    return OperationalEvent(
        event_id=str(event.get("event_id") or _stable_legacy_event_id(event)),
        timestamp=str(event.get("created_at") or event.get("timestamp") or ""),
        severity=_safe_severity(event.get("level")),
        event_type=str(event.get("event_type") or ""),
        entity_type=details.get("entity_type") or ("subject" if event.get("subject_id") else None),
        entity_id=context.entity_id,
        job_id=context.job_id,
        apply_id=context.apply_id,
        request_id=context.request_id,
        server_id=context.server_id,
        connection_id=context.connection_id,
        component=str(details.get("component") or "fwrouter-api"),
        event_code=details.get("event_code") or event.get("event_type"),
        schema_version=int(details.get("schema_version") or EVENT_SCHEMA_VERSION),
        operation=details.get("operation"),
        outcome=details.get("outcome"),
        workflow_id=context.workflow_id,
        causation_id=context.causation_id,
        recovery_attempt_id=context.recovery_attempt_id,
        reconcile_state=details.get("reconcile_state"),
        message=bounded_event_message(event.get("message")),
        details=details,
    )


def _diagnostic_from_technical(event: dict[str, Any]) -> DiagnosticEvent:
    details = sanitize_value(event.get("details") if isinstance(event.get("details"), dict) else {})
    legacy_event_type = str(event.get("event_type") or "")
    legacy_code = str(event.get("event_code") or details.get("event_code") or "")
    _mark_legacy_event_code(
        details, event_code=legacy_code, event_type=legacy_event_type,
        schema_version=event.get("schema_version", details.get("schema_version")),
    )
    context = _context_from_details(details=details)
    return DiagnosticEvent(
        event_id=str(event.get("event_id") or _stable_legacy_event_id(event)),
        timestamp=str(event.get("timestamp") or event.get("created_at") or ""),
        severity=_safe_severity(event.get("severity") or event.get("level")),
        event_type=str(event.get("event_type") or ""),
        component=_safe_component(event.get("component")),
        entity_type=details.get("entity_type"),
        entity_id=context.entity_id,
        request_id=context.request_id,
        job_id=context.job_id,
        apply_id=context.apply_id,
        server_id=context.server_id,
        connection_id=context.connection_id,
        message=bounded_event_message(event.get("message")),
        details=sanitize_value(details),
        event_code=event.get("event_code") or details.get("event_code") or event.get("event_type"),
        schema_version=int(event.get("schema_version") or details.get("schema_version") or EVENT_SCHEMA_VERSION),
        operation=event.get("operation") or details.get("operation"),
        outcome=event.get("outcome") or details.get("outcome"),
        workflow_id=context.workflow_id,
        causation_id=context.causation_id,
        recovery_attempt_id=context.recovery_attempt_id,
    )


def _stable_legacy_event_id(event: dict[str, Any]) -> str:
    canonical = json.dumps(event, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "legacy:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def adapt_legacy_event(event: dict[str, Any]) -> AuditEvent | OperationalEvent | DiagnosticEvent:
    details = event.get("details") if isinstance(event.get("details"), dict) else {}
    category = classify_event(str(event.get("event_type") or ""), details=details)
    if category == "audit":
        return _audit_from_legacy(event)
    if category == "diagnostic":
        return _diagnostic_from_technical(
            {
                "event_id": event.get("event_id"),
                "timestamp": event.get("created_at"),
                "level": event.get("level"),
                "event_type": event.get("event_type"),
                "component": details.get("component") or "operational_logs",
                "message": event.get("message"),
                "details": details,
            }
        )
    return _operational_from_legacy(event)


def _read_operational_rows(
    *,
    limit: int,
    event_category: EventCategory | None = None,
    severity: str | None = None,
    entity_id: str | None = None,
    since: str | None = None,
) -> list[dict[str, Any]]:
    safe_limit = max(1, min(limit, 500))
    where: list[str] = []
    params: list[Any] = []
    if severity:
        where.append("level = ?")
        params.append(severity)
    if entity_id:
        where.append("(subject_id = ? OR details_json LIKE ?)")
        params.extend([entity_id, f'%"{entity_id}"%'])
    if since:
        where.append("created_at >= ?")
        params.append(since)
    if event_category:
        where.append("fwrouter_event_category(event_type, details_json) = ?")
        params.append(event_category)
    where_sql = f"WHERE {' AND '.join(where)}" if where else ""
    with db_session() as connection:
        def category_for_row(event_type: str | None, details_json: str | None) -> str:
            try:
                details = json.loads(details_json or "{}")
            except (TypeError, json.JSONDecodeError):
                details = {}
            return classify_event(str(event_type or ""), details=details if isinstance(details, dict) else {})

        connection.create_function("fwrouter_event_category", 2, category_for_row, deterministic=True)
        rows = connection.execute(
            f"""
            SELECT event_id, level, event_type, subject_id, message, details_json, created_at
            FROM operational_logs
            {where_sql}
            ORDER BY created_at DESC
            LIMIT ?
            """,
            (*params, safe_limit),
        ).fetchall()
    return [
        {
            "event_id": row["event_id"],
            "level": row["level"],
            "event_type": row["event_type"],
            "subject_id": row["subject_id"],
            "message": row["message"],
            "details": _json_loads(row["details_json"]),
            "created_at": row["created_at"],
        }
        for row in rows
    ]


def _read_technical_events(
    *,
    limit: int,
    severity: str | None = None,
    since: str | None = None,
) -> list[dict[str, Any]]:
    safe_limit = max(1, min(limit, 500))
    log_dir = get_settings().paths.technical_log_dir
    events: list[dict[str, Any]] = []
    for path in sorted(log_dir.glob("*.jsonl")):
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for line in lines:
            try:
                payload = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(payload, dict):
                continue
            payload.setdefault("component", path.stem)
            payload.setdefault("details", {})
            payload_severity = _safe_severity(payload.get("severity") or payload.get("level"))
            if severity and payload_severity != severity:
                continue
            if since and _parse_timestamp(payload.get("timestamp")) < _parse_timestamp(since):
                continue
            events.append(payload)
    events.sort(key=lambda item: _parse_timestamp(item.get("timestamp")), reverse=True)
    return events[:safe_limit]


def get_event_by_id(event_id: str) -> dict[str, Any] | None:
    """Read one exact event, including events outside the recent window."""
    candidate = str(event_id or "").strip()
    if not candidate or len(candidate) > 256:
        return None
    with db_session() as connection:
        row = connection.execute(
            """SELECT event_id, level, event_type, subject_id, message, details_json, created_at
               FROM operational_logs WHERE event_id = ? LIMIT 1""",
            (candidate,),
        ).fetchone()
        if row is not None:
            raw = {
                "event_id": row["event_id"], "level": row["level"],
                "event_type": row["event_type"], "subject_id": row["subject_id"],
                "message": row["message"], "details": _json_loads(row["details_json"]),
                "created_at": row["created_at"],
            }
            event = adapt_legacy_event(raw).model_dump(mode="json")
            event["details"] = {**event.get("details", {}), "record_source": "operational_sqlite"}
            return event
        # Legacy rows without stored IDs use a deterministic ID over the canonical
        # reader representation. Search them directly so they remain addressable.
        rows = connection.execute(
            """SELECT event_id, level, event_type, subject_id, message, details_json, created_at
               FROM operational_logs WHERE event_id IS NULL OR event_id = ''"""
        ).fetchall()
    for row in rows:
        raw = {
            "event_id": row["event_id"], "level": row["level"],
            "event_type": row["event_type"], "subject_id": row["subject_id"],
            "message": row["message"], "details": _json_loads(row["details_json"]),
            "created_at": row["created_at"],
        }
        event = adapt_legacy_event(raw).model_dump(mode="json")
        if event.get("event_id") == candidate:
            event["details"] = {**event.get("details", {}), "record_source": "operational_sqlite"}
            return event
    for path in sorted(get_settings().paths.technical_log_dir.glob("*.jsonl")):
        try:
            with path.open("r", encoding="utf-8") as handle:
                for line in handle:
                    try:
                        raw = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(raw, dict):
                        continue
                    raw.setdefault("component", path.stem)
                    raw.setdefault("details", {})
                    event = _diagnostic_from_technical(raw).model_dump(mode="json")
                    if event.get("event_id") == candidate:
                        event["details"] = {**event.get("details", {}), "record_source": "technical_jsonl"}
                        return event
        except OSError:
            continue
    return None


def list_recent_events(
    *,
    limit: int = 100,
    event_category: EventCategory | None = None,
    severity: str | None = None,
    entity_id: str | None = None,
    since: str | None = None,
) -> dict[str, list[dict[str, Any]]]:
    audit: list[AuditEvent] = []
    operational: list[OperationalEvent] = []
    diagnostic: list[DiagnosticEvent] = []
    for row in _read_operational_rows(
        limit=limit,
        event_category=event_category,
        severity=severity,
        entity_id=entity_id,
        since=since,
    ):
        event = adapt_legacy_event(row)
        if isinstance(event, AuditEvent):
            audit.append(event)
        elif isinstance(event, DiagnosticEvent):
            event.details = {**event.details, "record_source": "operational_sqlite"}
            diagnostic.append(event)
        else:
            operational.append(event)
    technical_events = [] if event_category and event_category != "diagnostic" else _read_technical_events(
        limit=limit, severity=severity, since=since
    )
    for event in technical_events:
        diagnostic_event = _diagnostic_from_technical(event)
        diagnostic_event.details = {**diagnostic_event.details, "record_source": "technical_jsonl"}
        if entity_id and diagnostic_event.entity_id != entity_id:
            continue
        diagnostic.append(diagnostic_event)

    result = {
        "audit": [event.model_dump(mode="json") for event in audit],
        "operational": [event.model_dump(mode="json") for event in operational],
        "diagnostic": [event.model_dump(mode="json") for event in diagnostic],
    }
    if event_category:
        return {
            "audit": result["audit"] if event_category == "audit" else [],
            "operational": result["operational"] if event_category == "operational" else [],
            "diagnostic": result["diagnostic"] if event_category == "diagnostic" else [],
        }
    return result


def summarize_events(events: dict[str, list[dict[str, Any]]] | None = None) -> EventSummary:
    events = events or list_recent_events(limit=500)
    # Rows predating the typed contract keep their historical event_type as the
    # compatibility code when projected into the now-required model field.
    def operational_payload(event: dict[str, Any]) -> dict[str, Any]:
        payload = dict(event)
        if not payload.get("event_code"):
            payload["event_code"] = payload.get("event_type") or "legacy.unknown"
            details = dict(payload.get("details") or {})
            details["event_code_compatibility"] = "legacy_event_type"
            payload["details"] = details
        return payload

    operational = [
        OperationalEvent(**operational_payload(event))
        for event in events.get("operational", [])
    ]
    audit = [
        AuditEvent(**{**event, "event_code": event.get("event_code") or event.get("action") or "legacy.unknown"})
        for event in events.get("audit", [])
    ]
    last_error = next((event for event in operational if event.severity == "error"), None)
    last_drift = next(
        (
            event
            for event in operational
            if event.reconcile_state == "drift"
            or event.event_code in {"reconcile_drift", "ROUTING_LIVE_DRIFT_DETECTED", "ROUTING_ARTIFACT_DRIFT_DETECTED"}
            or (
                event.details.get("event_code_compatibility") == "legacy_event_type"
                and "drift" in event.event_type
            )
        ),
        None,
    )
    last_apply = next(
        (
            event for event in operational
            if event.event_code in {
                "apply_started", "apply_finished", "apply_completed", "apply_failed",
                "apply_dry_run_completed", "subscription_refresh_applied",
                "subscription_refresh_apply_failed", "manual_rules_apply_completed",
                "APPLY_STARTED", "APPLY_FINISHED",
            }
            or (
                event.details.get("event_code_compatibility") == "legacy_event_type"
                and "apply" in event.event_type
            )
        ),
        None,
    )
    candidates: list[AuditEvent | OperationalEvent] = [*audit, *operational]
    candidates.sort(key=lambda event: _parse_timestamp(event.timestamp), reverse=True)
    return EventSummary(
        last_error=last_error,
        last_drift=last_drift,
        last_apply=last_apply,
        last_change=candidates[0] if candidates else None,
    )
