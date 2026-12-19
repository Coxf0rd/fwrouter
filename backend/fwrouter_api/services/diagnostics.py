from __future__ import annotations

from datetime import UTC, datetime
import inspect
import json
import re
from typing import Any

from pydantic import BaseModel, Field

from fwrouter_api.db.connection import existing_database_readonly_connection
from fwrouter_api.db.schema_state import EXPECTED_SCHEMA_VERSION, inspect_database_schema
from fwrouter_api.services.events import list_recent_events, summarize_events
from fwrouter_api.services.event_contract import sanitize_value
from fwrouter_api.services.external_connections_registry import list_external_connections
from fwrouter_api.services.health_contract import (
    UserHealth,
    is_unconfirmed_stale_explicit_xray,
    max_health,
    normalize_health_state,
)
from fwrouter_api.services.reconcile import ReconcileResponse, ReconcileResult, build_reconcile_response
from fwrouter_api.services.state_projection import (
    build_module_state_projection,
    build_routing_state_projection,
    build_subject_state_projection,
    build_vpn_state_projection,
    build_watchdog_state_projection,
    build_xray_state_projection,
    subject_projection_covers,
    subject_state_confirmed,
)
from fwrouter_api.services.state_snapshot import StateSnapshot


DiagnosticSeverity = UserHealth
_ORIGINAL_LIST_EXTERNAL_CONNECTIONS = list_external_connections
USER_IMPACT_SUBJECT_ROLES = {
    "lan_client",
    "external_network_source",
    "vless_client",
    "explicit_external_client",
}
TECHNICAL_INVENTORY_SUBJECT_ROLES = {
    "docker_runtime",
    "host_runtime",
    "router_core",
}


class DiagnosticProblem(BaseModel):
    entity_type: str
    entity_id: str
    severity: DiagnosticSeverity
    reason: str
    reason_code: str | None = None
    source: str
    suggested_investigation: str | None = None
    details: dict[str, Any] = Field(default_factory=dict)


class DiagnosticReport(BaseModel):
    status: DiagnosticSeverity
    summary: dict[str, Any]
    sections: dict[str, Any]
    problems: list[DiagnosticProblem] = Field(default_factory=list)
    generated_at: str


def _utc_timestamp() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _max_severity(values: list[str]) -> DiagnosticSeverity:
    return max_health(values)


def _machine_reason_code(value: Any) -> str | None:
    candidate = str(value or "").strip()
    return candidate.upper() if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", candidate) else None


def _watchdog_reason(reason: str | None) -> str | None:
    if reason == "WATCHDOG_FAILOVER_COOLDOWN":
        return "watchdog failover is in cooldown; dataplane impact is not confirmed"
    if reason == "WATCHDOG_MANUAL_SELECTION":
        return "watchdog automatic failover is suppressed by manual selection; dataplane impact is not confirmed"
    if reason == "WATCHDOG_RUNTIME_NOT_CONFIRMED":
        return "watchdog runtime is not confirmed"
    return reason


def _watchdog_severity(state: str | None, reason: str | None = None) -> DiagnosticSeverity:
    if reason in {"WATCHDOG_FAILOVER_COOLDOWN", "WATCHDOG_MANUAL_SELECTION"}:
        return "warning"
    return _reconcile_severity(state)


def _problem(
    *,
    entity_type: str,
    entity_id: str,
    severity: DiagnosticSeverity,
    reason: str,
    reason_code: str | None = None,
    source: str,
    suggested_investigation: str | None = None,
    details: dict[str, Any] | None = None,
) -> DiagnosticProblem:
    return DiagnosticProblem(
        entity_type=entity_type,
        entity_id=entity_id,
        severity=severity,
        reason=reason,
        reason_code=reason_code,
        source=source,
        suggested_investigation=suggested_investigation,
        details=details or {},
    )


def _reconcile_severity(state: str | None) -> DiagnosticSeverity:
    if state == "failed":
        return "failed"
    if state == "drift":
        return "degraded"
    if state == "stale":
        return "warning"
    if state == "unknown":
        return "unknown"
    return "healthy"


def _projection_severity(item: dict[str, Any] | None) -> DiagnosticSeverity:
    if not isinstance(item, dict):
        return "unknown"
    projection = item.get("projection") if isinstance(item.get("projection"), dict) else {}
    reconcile = item.get("reconcile") if isinstance(item.get("reconcile"), dict) else {}
    projection_health = normalize_health_state(projection.get("state"))
    if projection_health != "unknown":
        return projection_health
    state = str(reconcile.get("state") or "")
    if state in {"drift", "runtime_drift"}:
        return "degraded"
    if state == "failed":
        return "failed"
    if state in {"stale", "observation_stale", "intent_newer_than_runtime", "legacy_ambiguous"}:
        return "warning"
    if state == "unknown":
        return "unknown"
    if projection.get("state") == "unknown":
        return "unknown"
    if state == "in_sync":
        return "healthy"
    return "unknown"


def _problem_overall_impact(problem: DiagnosticProblem) -> bool:
    return bool(problem.details.get("overall_impact", True))


def _section_overall_status(section: dict[str, Any]) -> DiagnosticSeverity:
    status = normalize_health_state(section.get("status"))
    if status == "warning" and section.get("overall_impact") is False:
        return "healthy"
    return status


def _subject_role(item: dict[str, Any]) -> str:
    entity = item.get("entity") if isinstance(item.get("entity"), dict) else {}
    intent = item.get("intent") if isinstance(item.get("intent"), dict) else {}
    details = intent.get("details") if isinstance(intent.get("details"), dict) else {}
    return str(entity.get("role") or details.get("subject_role") or "").strip().lower()


def _subject_active(item: dict[str, Any]) -> bool:
    observation = item.get("observation") if isinstance(item.get("observation"), dict) else {}
    evidence = observation.get("evidence") if isinstance(observation.get("evidence"), dict) else {}
    return bool(evidence.get("is_active"))


def _subject_has_user_health_impact(item: dict[str, Any]) -> bool:
    if not _subject_active(item):
        return False
    role = _subject_role(item)
    if role in TECHNICAL_INVENTORY_SUBJECT_ROLES:
        return False
    return role in USER_IMPACT_SUBJECT_ROLES or role not in TECHNICAL_INVENTORY_SUBJECT_ROLES


def _stale_explicit_xray_client_without_failure(item: dict[str, Any]) -> bool:
    entity = item.get("entity") if isinstance(item.get("entity"), dict) else {}
    intent = item.get("intent") if isinstance(item.get("intent"), dict) else {}
    intent_details = intent.get("details") if isinstance(intent.get("details"), dict) else {}
    observation = item.get("observation") if isinstance(item.get("observation"), dict) else {}
    reconcile = item.get("reconcile") if isinstance(item.get("reconcile"), dict) else {}
    return is_unconfirmed_stale_explicit_xray(
        subject_role=entity.get("role"),
        subject_type=intent_details.get("subject_type"),
        implementation_kind=intent_details.get("implementation_kind"),
        observation_stale=observation.get("stale"),
        reconcile_state=reconcile.get("state"),
        projection_state=_projection_severity(item),
    )


def _stale_lan_inventory_without_failure(item: dict[str, Any]) -> bool:
    observation = item.get("observation") if isinstance(item.get("observation"), dict) else {}
    evidence = observation.get("evidence") if isinstance(observation.get("evidence"), dict) else {}
    reconcile = item.get("reconcile") if isinstance(item.get("reconcile"), dict) else {}
    return bool(
        _subject_role(item) == "lan_client"
        and evidence.get("inventory_observation_source") == "dnsmasq_leases"
        and observation.get("stale")
        and (
            reconcile.get("state") in {"in_sync", "observation_stale"}
            or (reconcile.get("state") == "stale" and reconcile.get("reason_code") == "OBSERVATION_STALE")
        )
        and _projection_severity(item) not in {"failed", "degraded"}
    )


def _external_observation_unconfirmed_without_failure(item: dict[str, Any]) -> bool:
    reconcile = item.get("reconcile") if isinstance(item.get("reconcile"), dict) else {}
    return bool(
        _subject_role(item) == "external_network_source"
        and reconcile.get("reason_code") == "EXTERNAL_SOURCE_OBSERVATION_UNCONFIRMED"
        and reconcile.get("state") == "unknown"
        and _projection_severity(item) not in {"failed", "degraded"}
    )


def _subject_user_severity(item: dict[str, Any]) -> DiagnosticSeverity:
    if (
        _stale_explicit_xray_client_without_failure(item)
        or _stale_lan_inventory_without_failure(item)
        or _external_observation_unconfirmed_without_failure(item)
    ):
        return "unknown"
    return _projection_severity(item)


def _safe_subject_label(item: dict[str, Any]) -> str | None:
    entity = item.get("entity") if isinstance(item.get("entity"), dict) else {}
    identity = item.get("identity") if isinstance(item.get("identity"), dict) else {}
    entity_id = str(entity.get("id") or "").strip()
    for candidate in (entity.get("label"), identity.get("display_name")):
        label = str(candidate or "").strip()
        if not label or label == entity_id or len(label) > 120:
            continue
        if re.search(r"(?:https?://|/|[0-9a-f]{8}-[0-9a-f-]{27,}|\b[a-f0-9]{20,}\b)", label, re.I):
            continue
        if re.match(r"^(?:subject|server|entity|connection|client|uuid|id|hash|sha256|tailscale-node)[:_-]", label, re.I):
            continue
        return label
    return None


def _aggregate_unconfirmed_subject_problems(
    problems: list[DiagnosticProblem],
) -> list[DiagnosticProblem]:
    """Keep unconfirmed subject evidence visible without emitting repeated generic rows."""
    groups: dict[tuple[str, str, str, str], list[DiagnosticProblem]] = {}
    result: list[DiagnosticProblem] = []
    for problem in problems:
        if (
            problem.entity_type == "subject"
            and problem.severity == "unknown"
            and not _problem_overall_impact(problem)
        ):
            groups.setdefault((
                problem.reason_code or "SUBJECT_UNCONFIRMED",
                problem.reason,
                str(problem.details.get("role") or "unknown"),
                str(problem.details.get("provider") or "unknown"),
            ), []).append(problem)
        else:
            result.append(problem)
    for (reason_code, reason, role, provider), entries in groups.items():
        if len(entries) == 1:
            result.extend(entries)
            continue
        evidence = []
        labels = []
        for entry in entries:
            detail = entry.details
            record = {
                "entity_id": entry.entity_id,
                "observed_at": detail.get("observed_at"),
                "stale_after": detail.get("stale_after"),
                "reconcile_state": detail.get("reconcile_state"),
                "classification": detail.get("classification"),
            }
            label = detail.get("display_name")
            if label:
                record["display_name"] = label
                if len(labels) < 20:
                    labels.append({"display_name": label})
            evidence.append(record)
        result.append(_problem(
            entity_type="subject",
            entity_id=f"aggregate:{reason_code.lower()}:{role}:{provider}",
            severity="unknown",
            reason=reason,
            reason_code=reason_code,
            source="subject_state_projection",
            suggested_investigation="refresh client/source inventory to confirm current state",
            details={
                "overall_impact": False,
                "classification": "aggregated_unconfirmed_observations",
                "affected_count": len(entries),
                "affected_entities": labels,
                "omitted_label_count": max(0, len(entries) - len(labels)),
                "role": role,
                "provider": provider,
                "evidence": evidence,
            },
        ))
    return result


def _subject_projection_problem(item: dict[str, Any]) -> DiagnosticProblem | None:
    severity = _subject_user_severity(item)
    if severity in {"healthy", "inactive", "disabled"}:
        return None
    entity = item.get("entity") if isinstance(item.get("entity"), dict) else {}
    observation = item.get("observation") if isinstance(item.get("observation"), dict) else {}
    reconcile = item.get("reconcile") if isinstance(item.get("reconcile"), dict) else {}
    reason_code = str(reconcile.get("reason_code") or "")
    role = _subject_role(item)
    intent = item.get("intent") if isinstance(item.get("intent"), dict) else {}
    intent_details = intent.get("details") if isinstance(intent.get("details"), dict) else {}
    if reason_code in {"EXTERNAL_SOURCE_MISSING", "EXTERNAL_SOURCE_OFFLINE"}:
        reason = "active external network source is currently unavailable; current routing confirmation is incomplete"
    elif reason_code == "EXTERNAL_SOURCE_OBSERVATION_UNCONFIRMED":
        reason = "external source presence is unknown or expired; current routing confirmation is incomplete"
    elif bool(observation.get("stale")):
        reason = "client or source observation is stale; current routing confirmation is incomplete"
    elif reconcile.get("state") == "runtime_drift":
        reason = "client or source runtime path does not match intent"
    elif severity == "failed":
        reason = "client or source runtime path is unavailable"
    else:
        reason = "client or source state is not fully confirmed"
    return _problem(
        entity_type="subject",
        entity_id=str(entity.get("id") or "unknown"),
        severity=severity,
        reason=reason,
        reason_code=(
            reason_code if reason_code in {"EXTERNAL_SOURCE_MISSING", "EXTERNAL_SOURCE_OFFLINE"}
            else "EXTERNAL_SOURCE_OBSERVATION_UNCONFIRMED" if reason_code == "EXTERNAL_SOURCE_OBSERVATION_UNCONFIRMED"
            else "SUBJECT_OBSERVATION_STALE" if observation.get("stale")
            else "SUBJECT_RUNTIME_DRIFT" if reconcile.get("state") == "runtime_drift"
            else "SUBJECT_RUNTIME_UNAVAILABLE" if severity == "failed"
            else "SUBJECT_UNCONFIRMED"
        ),
        source="subject_state_projection",
        suggested_investigation="check client/source inventory freshness and reconcile result",
        details={
            "role": role,
            "provider": str(intent_details.get("implementation_kind") or intent_details.get("subject_type") or "unknown"),
            "display_name": _safe_subject_label(item),
            "observed_at": observation.get("observed_at"),
            "stale_after": observation.get("stale_after"),
            "reconcile_state": reconcile.get("state"),
            "reason_code": reason_code or reconcile.get("reason_code"),
            "overall_impact": not (
                _stale_explicit_xray_client_without_failure(item)
                or _stale_lan_inventory_without_failure(item)
                or _external_observation_unconfirmed_without_failure(item)
            ),
            "classification": (
                "external_source_unavailable"
                if reason_code in {"EXTERNAL_SOURCE_MISSING", "EXTERNAL_SOURCE_OFFLINE"}
                else "stale_observation"
                if bool(observation.get("stale"))
                or reason_code == "EXTERNAL_SOURCE_OBSERVATION_UNCONFIRMED"
                else "runtime_state"
            ),
        },
    )


def _safe_call(name: str, loader: Any) -> tuple[dict[str, Any], DiagnosticProblem | None]:
    try:
        payload = loader()
    except Exception as exc:
        return {}, _problem(
            entity_type="diagnostics",
            entity_id=name,
            severity="failed",
            reason=f"{name} unavailable: {exc}",
            source=f"{name}_projection",
            suggested_investigation="check projection source",
        )
    if isinstance(payload, dict):
        return payload, None
    return {}, _problem(
        entity_type="diagnostics",
        entity_id=name,
        severity="failed",
        reason=f"{name} returned invalid payload",
        source=f"{name}_projection",
        suggested_investigation="check projection source",
    )


def _supported_kwargs(loader: Any, kwargs: dict[str, Any]) -> dict[str, Any]:
    try:
        signature = inspect.signature(loader)
    except (TypeError, ValueError):
        return kwargs
    params = signature.parameters
    if any(param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values()):
        return kwargs
    return {key: value for key, value in kwargs.items() if key in params}


def _call_projection_loader(loader: Any, *, snapshot: StateSnapshot, **kwargs: Any) -> dict[str, Any]:
    call_kwargs = _supported_kwargs(loader, {"snapshot": snapshot, **kwargs})
    return loader(**call_kwargs)


def _call_reconcile_loader(loader: Any, *, snapshot: StateSnapshot) -> ReconcileResponse:
    call_kwargs = _supported_kwargs(loader, {"snapshot": snapshot})
    return loader(**call_kwargs)


def _check_database() -> tuple[dict[str, Any], list[DiagnosticProblem]]:
    problems: list[DiagnosticProblem] = []
    try:
        with existing_database_readonly_connection() as connection:
            schema_state = inspect_database_schema(connection)
            integrity_rows = connection.execute("PRAGMA integrity_check").fetchall()
            fk_rows = connection.execute("PRAGMA foreign_key_check").fetchall()
    except Exception as exc:
        return {
            "status": "failed",
            "reason_code": "DATABASE_UNAVAILABLE",
            "schema_version": None,
            "expected_schema_version": EXPECTED_SCHEMA_VERSION,
            "integrity_check": "unavailable",
            "foreign_key_check": "unavailable",
        }, [
            _problem(
                entity_type="database",
                entity_id="main",
                severity="failed",
                reason=f"database unavailable: {exc}",
                reason_code="DATABASE_UNAVAILABLE",
                source="database",
                suggested_investigation="check database path and sqlite access",
            )
        ]

    integrity_values = [str(row[0]) for row in integrity_rows]
    integrity_ok = integrity_values == ["ok"]
    fk_count = len(fk_rows)
    schema_ok = bool(schema_state.get("ok"))
    severity: DiagnosticSeverity = "healthy"
    if not schema_ok or not integrity_ok:
        severity = "failed"
    elif fk_count:
        severity = "warning"
    if not schema_ok:
        problems.append(
            _problem(
                entity_type="database",
                entity_id="schema",
                severity="failed",
                reason="database schema mismatch",
                reason_code="DATABASE_SCHEMA_MISMATCH",
                source="database_schema",
                suggested_investigation="check schema_state inspection",
                details={
                    "expected_schema_version": schema_state.get("expected_schema_version"),
                    "actual_schema_version": schema_state.get("actual_schema_version"),
                    "problems": schema_state.get("problems") or [],
                },
            )
        )
    if not integrity_ok:
        problems.append(
            _problem(
                entity_type="database",
                entity_id="integrity",
                severity="failed",
                reason="database integrity check failed",
                reason_code="DATABASE_INTEGRITY_FAILED",
                source="sqlite_integrity_check",
                suggested_investigation="inspect sqlite integrity_check output",
                details={"integrity_check": integrity_values},
            )
        )
    if fk_count:
        problems.append(
            _problem(
                entity_type="database",
                entity_id="foreign_keys",
                severity="warning",
                reason="legacy database references need cleanup; no runtime impact is confirmed",
                reason_code="LEGACY_DATABASE_REFERENCES",
                source="sqlite_foreign_key_check",
                suggested_investigation="inspect sqlite foreign_key_check output",
                details={
                    "foreign_key_violations": fk_count,
                    "classification": "legacy_history_issue",
                    "overall_impact": False,
                },
            )
        )
    reason = None
    if not schema_ok:
        reason = "database schema does not match expected version"
    elif not integrity_ok:
        reason = "database integrity check failed"
    elif fk_count:
        reason = "legacy database references need cleanup; no runtime impact is confirmed"
    schema_summary = {
        "status": schema_state.get("status"),
        "problem_count": len(schema_state.get("problems") or []),
    }
    profile = schema_state.get("compatibility_profile")
    if isinstance(profile, str):
        schema_summary["compatibility_profile"] = profile
        notes = schema_state.get("compatibility_notes")
        if isinstance(notes, list):
            schema_summary["compatibility_notes"] = [str(note) for note in notes]
    return {
        "status": severity,
        "reason": reason,
        "reason_code": (
            "DATABASE_SCHEMA_MISMATCH" if not schema_ok else
            "DATABASE_INTEGRITY_FAILED" if not integrity_ok else
            "LEGACY_DATABASE_REFERENCES" if fk_count else None
        ),
        "affected_entity_count": len(problems),
        "last_observation": None,
        "schema_version": schema_state.get("actual_schema_version"),
        "expected_schema_version": schema_state.get("expected_schema_version"),
        "integrity_check": "healthy" if integrity_ok else "failed",
        "foreign_key_check": "healthy" if fk_count == 0 else "warning",
        "foreign_key_violations": fk_count,
        "overall_impact": False if fk_count and schema_ok and integrity_ok else True,
        "classification": "legacy_history_issue" if fk_count and schema_ok and integrity_ok else None,
        "schema": schema_summary,
    }, problems


def _reconcile_problem(result: ReconcileResult) -> DiagnosticProblem | None:
    severity = _reconcile_severity(result.reconcile_state)
    if result.entity_type == "subject" and result.reconcile_state == "stale" and result.reason == "OBSERVATION_STALE":
        return _problem(
            entity_type="subject",
            entity_id=result.entity_id,
            severity="unknown",
            reason="subject observation is stale; runtime impact is not confirmed",
            reason_code="SUBJECT_OBSERVATION_STALE",
            source="subject_reconcile",
            suggested_investigation="refresh client/source inventory to confirm current state",
            details={**result.details, "overall_impact": False, "classification": "stale_observation"},
        )
    if severity in {"healthy", "inactive", "disabled", "unknown"}:
        return None
    reason = result.reason or result.reconcile_state
    if result.entity_type == "xray" and result.reason == "binding_missing":
        missing = result.details.get("missing_subject_ids")
        if isinstance(missing, list) and missing:
            reason = "configured client has no applied Xray binding; traffic impact is unconfirmed"
    elif result.entity_type == "subject" and result.reconcile_state == "stale":
        reason = "subject observation is stale; runtime impact is not confirmed"
    elif result.entity_type == "routing" and result.reconcile_state == "drift":
        reason = "routing dataplane does not fully match intent"
    elif result.entity_type == "vpn" and result.reconcile_state == "drift":
        reason = "VPN runtime path does not fully match intent"
    elif result.entity_type == "watchdog" and result.reconcile_state == "stale":
        reason = "watchdog last observation is stale"
    elif result.entity_type == "watchdog":
        reason = _watchdog_reason(reason) or "watchdog state is not confirmed"
        if result.reason in {"WATCHDOG_FAILOVER_COOLDOWN", "WATCHDOG_MANUAL_SELECTION"}:
            severity = "warning"
    return _problem(
        entity_type=result.entity_type,
        entity_id=result.entity_id,
        severity=severity,
        reason=reason,
        reason_code=(
            "XRAY_BINDING_MISSING" if result.entity_type == "xray" and result.reason == "binding_missing"
            else "ROUTING_DRIFT" if result.entity_type == "routing" and result.reconcile_state == "drift"
            else "VPN_DRIFT" if result.entity_type == "vpn" and result.reconcile_state == "drift"
            else "WATCHDOG_STALE" if result.entity_type == "watchdog" and result.reconcile_state == "stale"
            else (_machine_reason_code(result.reason) or f"{result.entity_type.upper()}_{result.reconcile_state.upper()}")
        ),
        source=f"{result.entity_type}_reconcile",
        suggested_investigation="check reconcile result",
        details=result.details,
    )


def _build_modules_section(
    projection: dict[str, Any],
    reconcile_entities: list[ReconcileResult],
) -> tuple[dict[str, Any], list[DiagnosticProblem]]:
    items = projection.get("items") if isinstance(projection.get("items"), list) else []
    module_results = [result for result in reconcile_entities if result.entity_type == "module"]
    severities = [
        severity
        for item in items
        if (severity := _projection_severity(item)) not in {"inactive", "disabled"}
    ]
    problems = [problem for result in module_results if (problem := _reconcile_problem(result))]
    configured = sum(1 for item in items if (item.get("intent") or {}).get("state") == "enabled")
    observed = sum(
        1
        for item in items
        if (item.get("observation") or {}).get("state") in {"running", "active", "paused"}
    )
    drift = sum(1 for result in module_results if result.reconcile_state == "drift")
    return {
        "status": _max_severity(severities),
        "configured": configured,
        "observed": observed,
        "drift": drift,
        "total": len(items),
        "summary": projection.get("summary") or {},
    }, problems


def _build_subjects_section(
    projection: dict[str, Any],
    reconcile_entities: list[ReconcileResult],
    *,
    source_failed: bool = False,
) -> tuple[dict[str, Any], list[DiagnosticProblem]]:
    raw_items = projection.get("items")
    items = [item for item in raw_items if isinstance(item, dict)] if isinstance(raw_items, list) else []
    subject_results = [result for result in reconcile_entities if result.entity_type == "subject"]
    impact_items = [item for item in items if _subject_has_user_health_impact(item)]
    impact_items_by_id = {
        str((item.get("entity") or {}).get("id") or ""): item
        for item in impact_items
        if isinstance(item.get("entity"), dict)
    }
    impact_ids = impact_items_by_id.keys()
    problems = [
        problem
        for item in impact_items
        if (problem := _subject_projection_problem(item))
    ]
    known_problem_ids = {problem.entity_id for problem in problems}
    for result in subject_results:
        if result.entity_id not in impact_ids or result.entity_id in known_problem_ids:
            continue
        if problem := _reconcile_problem(result):
            problem.details.setdefault("overall_impact", True)
            if label := _safe_subject_label(impact_items_by_id[result.entity_id]):
                problem.details.setdefault("display_name", label)
            problems.append(problem)
    problems = _aggregate_unconfirmed_subject_problems(problems)
    active_count = sum(_subject_active(item) for item in items)
    inactive_count = len(items) - active_count
    drift_ids = {result.entity_id for result in subject_results if result.reconcile_state == "drift"}
    drift_ids.update(
        str(item["entity"]["id"])
        for item in items
        if (item.get("reconcile") or {}).get("state") in {"runtime_drift", "drift"}
        and (item.get("entity") or {}).get("id")
    )
    severities = [_subject_user_severity(item) for item in impact_items]
    complete = subject_projection_covers(projection, [result.entity_id for result in subject_results]) and not any(
        result.entity_type == "subject_inventory" and result.reconcile_state != "in_sync"
        for result in reconcile_entities
    )
    if source_failed:
        severities.append("failed")
    elif not complete or not all(map(subject_state_confirmed, impact_items)):
        severities.append("unknown")
    severities.extend(
        _reconcile_severity(result.reconcile_state)
        for result in subject_results
        if result.entity_id in impact_ids
        and not (
            result.reconcile_state == "stale"
            and any(
                (
                    _stale_explicit_xray_client_without_failure(item)
                    or _stale_lan_inventory_without_failure(item)
                )
                and str((item.get("entity") or {}).get("id") or "") == result.entity_id
                for item in impact_items
            )
        )
    )
    status = _max_severity(severities)
    # Confirmed drift survives partial coverage; only complete evidence can establish zero.
    zero_confirmed = status == "healthy" and all(map(subject_state_confirmed, items))
    drift_count = len(drift_ids) if drift_ids or zero_confirmed else None
    stale_unconfirmed_count = sum(
        1 for item in items
        if isinstance(item, dict)
        and (
            _stale_explicit_xray_client_without_failure(item)
            or _stale_lan_inventory_without_failure(item)
        )
    )
    technical_stale_count = sum(
        1
        for item in items
        if isinstance(item, dict)
        and _subject_role(item) in TECHNICAL_INVENTORY_SUBJECT_ROLES
        and bool((item.get("observation") or {}).get("stale"))
    )
    primary_problem = next(
        (problem for problem in problems if _problem_overall_impact(problem)),
        problems[0] if problems else None,
    )
    reason = primary_problem.reason if primary_problem else None
    impactful_observations = [
        str(problem.details.get("observed_at") or "")
        for problem in problems
        if _problem_overall_impact(problem) and problem.details.get("observed_at")
    ]
    all_observations = [
        str((item.get("observation") or {}).get("observed_at") or "")
        for item in items
        if isinstance(item, dict)
    ]
    affected_entities = []
    for problem in problems:
        if not _problem_overall_impact(problem):
            continue
        label = problem.details.get("display_name")
        if isinstance(label, str) and label:
            affected_entities.append({"display_name": label})
    return {
        "status": status,
        "reason": reason,
        "reason_code": primary_problem.reason_code if primary_problem else None,
        "affected_entity_count": sum(1 for problem in problems if _problem_overall_impact(problem)),
        "affected_entities": affected_entities,
        "last_observation": max(impactful_observations or all_observations, default="") or None,
        "active_count": active_count,
        "inactive_count": inactive_count,
        "drift_count": drift_count,
        "technical_stale_count": technical_stale_count,
        "stale_unconfirmed_count": stale_unconfirmed_count,
        "total": len(items),
        "summary": {
            **(projection["summary"] if isinstance(projection.get("summary"), dict) else {}),
            "inventory_complete": complete and not source_failed,
            "drift_count": drift_count,
        },
    }, problems


def _build_single_section(
    *,
    name: str,
    item: dict[str, Any] | None,
    reconcile_entities: list[ReconcileResult],
) -> tuple[dict[str, Any], list[DiagnosticProblem]]:
    result = next((entity for entity in reconcile_entities if entity.entity_type == name), None)
    problems = []
    if result:
        maybe_problem = _reconcile_problem(result)
        if maybe_problem:
            problems.append(maybe_problem)
    result_state = result.reconcile_state if result else None
    reconcile_severity = (
        _watchdog_severity(result_state, result.reason if result else None)
        if name == "watchdog"
        else _reconcile_severity(result_state)
    )
    projection_severity = _projection_severity(item)
    if (
        name == "watchdog"
        and result is not None
        and result.reason in {"WATCHDOG_FAILOVER_COOLDOWN", "WATCHDOG_MANUAL_SELECTION"}
        and projection_severity == "failed"
    ):
        projection_severity = "warning"
    severity = _max_severity([projection_severity, reconcile_severity])
    projection_reconcile = (item or {}).get("reconcile") or {}
    projection_reason = (item or {}).get("reason") or {}
    observation = (item or {}).get("observation") or {}
    reason = (
        problems[0].reason
        if problems
        else result.reason
        if result and result.reason
        else projection_reason.get("code")
    )
    if name == "watchdog":
        reason = _watchdog_reason(reason)
    affected_entity_count = len(problems)
    if affected_entity_count == 0 and severity in {"warning", "degraded", "failed"} and reason:
        affected_entity_count = 1
    return {
        "status": severity,
        "reason": reason,
        "reason_code": None if severity in {"healthy", "inactive", "disabled"} else (
            "WATCHDOG_FAILOVER_COOLDOWN" if name == "watchdog" and result and result.reason == "WATCHDOG_FAILOVER_COOLDOWN" else
            "WATCHDOG_MANUAL_SELECTION" if name == "watchdog" and result and result.reason == "WATCHDOG_MANUAL_SELECTION" else
            "WATCHDOG_STALE" if name == "watchdog" and result_state == "stale" else
            "ROUTING_DRIFT" if name == "routing" and result_state == "drift" else
            "VPN_DRIFT" if name == "vpn" and result_state == "drift" else
            "XRAY_BINDING_MISSING" if name == "xray" and result and result.reason == "binding_missing" else
            _machine_reason_code(projection_reason.get("code"))
            or (problems[0].reason_code if problems else None)
            or (f"{name.upper()}_{str(result_state).upper()}" if result_state else None)
        ),
        "affected_entity_count": affected_entity_count,
        "last_observation": observation.get("observed_at"),
        "intent": (item or {}).get("intent") or {},
        "execution": (item or {}).get("execution") or {},
        "observation": observation,
        "effective": (item or {}).get("effective") or {},
        "reconcile": {
            "state": result_state if result else projection_reconcile.get("state"),
            "reason": result.reason if result else projection_reason.get("code"),
        },
    }, problems


def _build_xray_section(
    projection: dict[str, Any],
    reconcile_entities: list[ReconcileResult],
) -> tuple[dict[str, Any], list[DiagnosticProblem]]:
    item = projection.get("xray") if isinstance(projection.get("xray"), dict) else {}
    section, problems = _build_single_section(
        name="xray",
        item=item,
        reconcile_entities=reconcile_entities,
    )
    effective = item.get("effective") if isinstance(item.get("effective"), dict) else {}
    observation = item.get("observation") if isinstance(item.get("observation"), dict) else {}
    evidence = observation.get("evidence") if isinstance(observation.get("evidence"), dict) else {}
    pending_count = int(
        effective.get("pending_apply_count") or len(evidence.get("pending_subject_ids") or [])
    )
    failed_count = int(
        effective.get("failed_apply_count") or len(evidence.get("failed_binding_ids") or [])
    )
    missing = (
        evidence.get("missing_binding_ids")
        if isinstance(evidence.get("missing_binding_ids"), list)
        else []
    )
    reconcile_missing = {
        str(subject_id)
        for result in reconcile_entities
        if result.entity_type == "xray" and result.reason == "binding_missing"
        for subject_id in (result.details.get("missing_subject_ids") or [])
        if subject_id
    }
    missing_ids = {str(subject_id) for subject_id in missing if subject_id} | reconcile_missing
    if pending_count and section["status"] == "healthy":
        section["status"] = "warning"
        section["reason_code"] = "XRAY_BINDING_PENDING"
        problems.append(
            _problem(
                entity_type="xray",
                entity_id="xray",
                severity="warning",
                reason="pending binding is runtime confirmed",
                reason_code="XRAY_BINDING_PENDING",
                source="xray_reconcile",
                suggested_investigation="check reconcile result",
                details={"pending_apply_count": pending_count, "reconcile_state": "in_sync"},
            )
        )
    for subject_id in sorted(missing_ids):
        if not any(problem.entity_id == str(subject_id) for problem in problems):
            problems.append(
                _problem(
                    entity_type="xray",
                    entity_id=str(subject_id),
                    severity="degraded",
                    reason="configured client has no applied Xray binding; traffic impact is unconfirmed",
                    reason_code="XRAY_BINDING_MISSING",
                    source="xray_reconcile",
                    suggested_investigation="check reconcile result",
                )
            )
    if failed_count and section["status"] != "failed":
        section["status"] = "degraded"
        section["reason_code"] = "XRAY_BINDING_FAILED"
    elif missing_ids and not section.get("reason_code"):
        section["reason_code"] = "XRAY_BINDING_MISSING"
    if missing_ids and section["status"] not in {"failed", "degraded"}:
        section["status"] = "degraded"
        section["reason_code"] = "XRAY_BINDING_MISSING"
    section.update(
        {
            "affected_entity_count": failed_count + len(missing_ids),
            "last_observation": observation.get("observed_at"),
            "clients_count": int(
                effective.get("active_clients_count") or evidence.get("active_clients_count") or 0
            ),
            "bindings": int(
                effective.get("runtime_bindings_count") or evidence.get("bindings_count") or 0
            ),
            "pending": pending_count,
            "failed": failed_count,
            "drift": len(missing_ids),
        }
    )
    return section, problems


def _build_external_connections_section(
    xray_section: dict[str, Any],
    *,
    snapshot: StateSnapshot | None = None,
) -> tuple[dict[str, Any], list[DiagnosticProblem]]:
    if snapshot and list_external_connections is _ORIGINAL_LIST_EXTERNAL_CONNECTIONS:
        connections = snapshot.external_connections()
    else:
        connections = list_external_connections(enabled_only=False)
    enabled = [item for item in connections if item.get("enabled")]
    stale_enabled = [
        item
        for item in enabled
        if str(item.get("refresh_mode") or "") == "interval" and not item.get("last_seen_at")
    ]
    problems = [
        _problem(
            entity_type="external_connection",
            entity_id=str(item.get("connection_id") or "unknown"),
            severity="warning",
            reason="no successful interval collector observation has been recorded",
            reason_code="EXTERNAL_INTEGRATION_OBSERVATION_MISSING",
            source="external_connections_registry",
            suggested_investigation="check interval collector configuration and latest successful run",
            details={
                "connection_type": item.get("connection_type"),
                "refresh_mode": item.get("refresh_mode"),
                "classification": "optional_integration",
                "overall_impact": False,
            },
        )
        for item in stale_enabled
    ]
    status = _max_severity([str(xray_section.get("status") or "healthy")] + [problem.severity for problem in problems])
    xray_status = normalize_health_state(xray_section.get("status"))
    overall_impact = xray_status in {"degraded", "failed"} or any(_problem_overall_impact(problem) for problem in problems)
    return {
        **xray_section,
        "status": status,
        "reason": xray_section.get("reason") or ("external integration observation missing" if problems else None),
        "reason_code": xray_section.get("reason_code") or ("EXTERNAL_INTEGRATION_OBSERVATION_MISSING" if problems else None),
        "affected_entity_count": int(xray_section.get("affected_entity_count") or 0) + len(problems),
        "connections_total": len(connections),
        "connections_enabled": len(enabled),
        "connections_stale": len(stale_enabled),
        "overall_impact": overall_impact,
    }, problems


def _build_watchdog_section(
    projection: dict[str, Any],
    reconcile_entities: list[ReconcileResult],
) -> tuple[dict[str, Any], list[DiagnosticProblem]]:
    item = projection.get("watchdog") if isinstance(projection.get("watchdog"), dict) else {}
    section, problems = _build_single_section(
        name="watchdog",
        item=item,
        reconcile_entities=reconcile_entities,
    )
    legacy = item.get("legacy") if isinstance(item.get("legacy"), dict) else {}
    raw = legacy.get("raw") if isinstance(legacy.get("raw"), dict) else {}
    module = raw.get("module") if isinstance(raw.get("module"), dict) else {}
    state = raw.get("watchdog_state") if isinstance(raw.get("watchdog_state"), dict) else {}
    section.update(
        {
            "enabled": (
                str(module.get("desired_state") or (item.get("intent") or {}).get("state") or "")
                == "enabled"
            ),
            "last_decision": state.get("last_processed_decision_id"),
            "last_success": state.get("last_successful_failover_at"),
            "failure_candidates": state.get("failure_candidate"),
        }
    )
    return section, problems


def _build_events_section() -> tuple[dict[str, Any], list[DiagnosticProblem]]:
    events = list_recent_events(limit=200)
    summary = summarize_events(events).model_dump(mode="json")
    problems: list[DiagnosticProblem] = []
    for key, reason in (
        ("last_error", "recent operational error"),
        ("last_drift", "recent reconcile drift event"),
    ):
        event = summary.get(key)
        if isinstance(event, dict):
            problems.append(
                _problem(
                    entity_type=str(event.get("entity_type") or "event"),
                    entity_id=str(event.get("entity_id") or event.get("event_id") or key),
                    severity="warning",
                    reason=reason,
                    source="events",
                    suggested_investigation="check recent events",
                    details={
                        "event_type": event.get("event_type"),
                        "message": event.get("message"),
                    },
                )
            )
    all_diagnostic = list(events.get("diagnostic") or [])
    technical = [
        event for event in all_diagnostic
        if (event.get("details") or {}).get("record_source") == "technical_jsonl"
    ]
    transition_codes = {
        "HEALTH_MEMBER_STATE_CHANGED", "HEALTH_MEMBER_RECOVERED",
        "HEALTH_GROUP_PROBE_TRANSITION", "HEALTH_EFFECTIVE_MEMBER_CHANGED",
    }
    transition_events = [
        event
        for category in ("audit", "operational", "diagnostic")
        for event in events.get(category, [])
        if str(event.get("event_code") or "") in transition_codes or (
            (event.get("details") or {}).get("event_code_compatibility") == "legacy_event_type"
            and str(event.get("event_type") or "").startswith(
                ("logical_member_health_", "logical_group_probe_", "logical_effective_member_")
            )
        )
    ]
    history_events = list({
        str(event.get("event_id") or json.dumps(event, sort_keys=True)): event
        for event in [*all_diagnostic, *transition_events]
    }.values())
    failures = [
        event for event in history_events
        if str(event.get("severity") or "").lower() in {"warning", "error"}
        or (
            str(event.get("event_code") or "") in transition_codes
            and str(event.get("outcome") or "").lower() in {"failed", "timeout", "transport_error", "runtime_missing"}
        )
        or (
            (event.get("details") or {}).get("event_code_compatibility") == "legacy_event_type"
            and any(marker in str(event.get("event_type") or "").lower()
                    for marker in ("failed", "failure", "timeout", "error"))
        )
    ]
    resolved = [
        event for event in history_events
        if str(event.get("outcome") or "").lower() in {"recovered", "resolved", "success", "healthy"}
        or str(event.get("event_code") or "") in {"HEALTH_MEMBER_RECOVERED", "RECOVERY_COMPLETED"}
        or ((event.get("details") or {}).get("event_code_compatibility") == "legacy_event_type" and any(
            marker in str(event.get("event_type") or "").lower()
            for marker in ("recovered", "recovery_completed", "member_recovered")
        ))
    ]
    history = sanitize_value({
        "recent_technical_failures": failures[:50],
        "resolved_or_recovery_events": resolved[:50],
        "coverage": {
            "window": "up to 200 recent records per FWRouter event source",
            "sources": {
                "operational_sqlite": {
                    "available": True,
                    "records": len(events.get("audit", [])) + len(events.get("operational", []))
                    + sum((event.get("details") or {}).get("record_source") == "operational_sqlite" for event in all_diagnostic),
                },
                "technical_jsonl": {"available": True, "records": len(technical)},
                "health_transition_events": {"available": True, "records": len({
                    str(event.get("event_id") or id(event)) for event in transition_events
                })},
                "systemd_journal": {"available": False, "reason": "not queried by diagnostic event projection"},
                "mihomo_container": {"available": False, "reason": "not queried by diagnostic event projection"},
                "xray_container": {"available": False, "reason": "not queried by diagnostic event projection"},
            },
        },
    })
    return {
        "status": "warning" if problems else "healthy",
        "last_errors": summary.get("last_error"),
        "last_drift_events": summary.get("last_drift"),
        "last_failed_operations": summary.get("last_error"),
        "last_apply": summary.get("last_apply"),
        "last_change": summary.get("last_change"),
        "history": history,
    }, problems


def build_diagnostic_report(*, snapshot: StateSnapshot | None = None, include_history: bool = True) -> DiagnosticReport:
    snapshot = snapshot or StateSnapshot()
    generated_at = _utc_timestamp()
    sections: dict[str, Any] = {}
    problems: list[DiagnosticProblem] = []

    database_section, database_problems = _check_database()
    sections["database"] = database_section
    problems.extend(database_problems)

    if database_section.get("status") == "failed":
        not_run = {
            "status": "unknown",
            "executed": False,
            "reason_code": "NOT_RUN_DATABASE_ADMISSION_FAILED",
        }
        for section_name in ("subjects", "routing", "vpn", "connections", "watchdog"):
            sections[section_name] = dict(not_run)
        hidden_sections: dict[str, Any] = {"modules": dict(not_run)}
        if include_history:
            hidden_sections["events"] = dict(not_run)
        summary = {
            "overall_status": "failed",
            "generated_at": generated_at,
            "checks_total": len(sections),
            "checks_failed": 1,
            "checks_warning": 0,
            "hidden_sections": {
                **hidden_sections,
                "diagnostic_only_problem_count": 0,
            },
        }
        return DiagnosticReport(
            status="failed",
            summary=summary,
            sections=sections,
            problems=problems,
            generated_at=generated_at,
        )

    module_projection, projection_problem = _safe_call(
        "modules",
        lambda: snapshot.projection("modules", lambda snap: _call_projection_loader(build_module_state_projection, snapshot=snap)),
    )
    if projection_problem:
        problems.append(projection_problem)
    subject_projection, projection_problem = _safe_call(
        "subjects",
        lambda: snapshot.projection(
            "subjects",
            lambda snap: _call_projection_loader(build_subject_state_projection, snapshot=snap),
        ),
    )
    subject_source_failed = projection_problem is not None
    if projection_problem:
        problems.append(projection_problem)
    routing_projection, projection_problem = _safe_call(
        "routing",
        lambda: snapshot.projection("routing", lambda snap: _call_projection_loader(build_routing_state_projection, snapshot=snap)),
    )
    if projection_problem:
        problems.append(projection_problem)
    vpn_projection, projection_problem = _safe_call(
        "vpn",
        lambda: snapshot.projection("vpn", lambda snap: _call_projection_loader(build_vpn_state_projection, snapshot=snap)),
    )
    if projection_problem:
        problems.append(projection_problem)
    xray_projection, projection_problem = _safe_call(
        "xray",
        lambda: snapshot.projection("xray", lambda snap: _call_projection_loader(build_xray_state_projection, snapshot=snap)),
    )
    if projection_problem:
        problems.append(projection_problem)
    watchdog_projection, projection_problem = _safe_call(
        "watchdog",
        lambda: snapshot.projection(
            "watchdog",
            lambda snap: _call_projection_loader(build_watchdog_state_projection, snapshot=snap),
        ),
    )
    if projection_problem:
        problems.append(projection_problem)

    try:
        reconcile = _call_reconcile_loader(build_reconcile_response, snapshot=snapshot)
        reconcile_entities = reconcile.entities
    except Exception as exc:
        reconcile_entities = []
        subject_source_failed = True
        problems.append(
            _problem(
                entity_type="reconcile",
                entity_id="global",
                severity="failed",
                reason=f"reconcile unavailable: {exc}",
                source="reconcile",
                suggested_investigation="check reconcile framework",
            )
        )

    modules_section, section_problems = _build_modules_section(
        module_projection,
        reconcile_entities,
    )
    hidden_problems: list[DiagnosticProblem] = []
    hidden_problems.extend(section_problems)
    sections["subjects"], section_problems = _build_subjects_section(
        subject_projection,
        reconcile_entities,
        source_failed=subject_source_failed,
    )
    problems.extend(section_problems)
    sections["routing"], section_problems = _build_single_section(
        name="routing",
        item=(
            routing_projection.get("routing")
            if isinstance(routing_projection.get("routing"), dict)
            else {}
        ),
        reconcile_entities=reconcile_entities,
    )
    problems.extend(section_problems)
    sections["vpn"], section_problems = _build_single_section(
        name="vpn",
        item=vpn_projection.get("vpn") if isinstance(vpn_projection.get("vpn"), dict) else {},
        reconcile_entities=reconcile_entities,
    )
    sections["vpn"].update(
        {
            "adapter_state": sections["vpn"]["effective"].get("adapter_state")
            or sections["vpn"]["observation"].get("state"),
            "selected_server": sections["vpn"]["effective"].get("selected_server_id")
            or sections["vpn"]["intent"].get("target_id"),
            "health": sections["vpn"]["observation"].get("evidence", {}).get("health", {}),
        }
    )
    problems.extend(section_problems)
    xray_section, section_problems = _build_xray_section(xray_projection, reconcile_entities)
    sections["connections"], external_problems = _build_external_connections_section(
        xray_section,
        snapshot=snapshot,
    )
    problems.extend(section_problems)
    problems.extend(external_problems)
    sections["watchdog"], section_problems = _build_watchdog_section(
        watchdog_projection,
        reconcile_entities,
    )
    problems.extend(section_problems)
    events_section: dict[str, Any] = {}
    if include_history:
        events_section, section_problems = _build_events_section()
        hidden_problems.extend(section_problems)

    status = _max_severity(
        [_section_overall_status(section) for section in sections.values()]
        + [problem.severity for problem in problems if _problem_overall_impact(problem)]
        + [modules_section.get("status", "healthy")]
    )
    checks_total = len(sections)
    checks_failed = sum(1 for section in sections.values() if section.get("status") == "failed")
    checks_warning = sum(
        1 for section in sections.values() if section.get("status") in {"warning", "degraded"}
    )
    summary = {
        "overall_status": status,
        "generated_at": generated_at,
        "checks_total": checks_total,
        "checks_failed": checks_failed,
        "checks_warning": checks_warning,
        "hidden_sections": {
            "modules": modules_section,
            "events": events_section,
            "diagnostic_only_problem_count": len(hidden_problems),
        },
    }
    return DiagnosticReport(
        status=status,
        summary=summary,
        sections=sections,
        problems=problems,
        generated_at=generated_at,
    )


def format_diagnostic_report(report: DiagnosticReport) -> str:
    sections = report.sections
    lines = [
        "FWRouter Diagnose",
        "=================",
        "",
        f"STATUS: {report.status.upper()}",
        "",
    ]

    database = sections.get("database", {})
    lines.extend(
        [
            "Database:",
            (
                f"  {str(database.get('status', 'unknown')).upper()} "
                f"schema={database.get('schema_version')}"
            ),
            "",
        ]
    )
    modules = sections.get("modules", {})
    lines.extend(
        [
            "Modules:",
            (
                f"  {str(modules.get('status', 'unknown')).upper()} "
                f"{modules.get('observed', 0)}/"
                f"{modules.get('configured', 0) or modules.get('total', 0)}"
            ),
            "",
        ]
    )
    routing = sections.get("routing", {})
    lines.extend(["Routing:", f"  {str(routing.get('status', 'unknown')).upper()}", ""])
    vpn = sections.get("vpn", {})
    lines.extend(["VPN:", f"  {str(vpn.get('status', 'unknown')).upper()}"])
    if vpn.get("selected_server"):
        lines.append(f"  active server: {vpn.get('selected_server')}")
    lines.append("")
    xray = sections.get("xray", {})
    lines.extend(["Xray:", f"  {str(xray.get('status', 'unknown')).upper()}"])
    if xray.get("pending"):
        lines.append(f"  {xray.get('pending')} pending bindings")
    if xray.get("drift"):
        lines.append(f"  {xray.get('drift')} drift")
    lines.append("")
    watchdog = sections.get("watchdog", {})
    lines.extend(["Watchdog:", f"  {str(watchdog.get('status', 'unknown')).upper()}", ""])

    lines.append("Recent problems:")
    if not report.problems:
        lines.append("  none")
    else:
        for problem in report.problems[:10]:
            lines.extend(
                [
                    f"  - {problem.severity.upper()}: {problem.reason}",
                    f"    Entity: {problem.entity_type}:{problem.entity_id}",
                    f"    Source: {problem.source}",
                ]
            )
            if problem.suggested_investigation:
                lines.append(f"    Suggested investigation: {problem.suggested_investigation}")
    return "\n".join(lines)
