from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from fwrouter_api.adapters import xray as xray_adapter_module
from fwrouter_api.core.config import get_settings
from fwrouter_api.db.connection import db_session
from fwrouter_api.services.core_bypass import get_core_bypass_state
from fwrouter_api.services.dataplane_global import read_applied_manifest
from fwrouter_api.services.dataplane_status import build_runtime_enforcement_state, read_live_dataplane_payload
from fwrouter_api.services.modules import fetch_modules
from fwrouter_api.services.server_ping import _server_id_for_runtime_target
from fwrouter_api.services.rules_state_metadata import list_rules_metadata
from fwrouter_api.services.rules_state_store import get_rules_state
from fwrouter_api.services.live_probe_cache import get_live_probe_cache
from fwrouter_api.services.state_snapshot import (
    LIVE_HEALTH_TTL_SECONDS,
    StateSnapshot,
    adapter_health_snapshot,
)
from fwrouter_api.services.runtime_adapters import (
    vpn_policy_requires_runtime,
    vpn_runtime_not_configured,
)
from fwrouter_api.services.subject_policy import enrich_subject_with_effective_state
from fwrouter_api.services.subject_server_override_codec import project_row
from fwrouter_api.services.subjects import SUBJECT_PAGE_LIMIT, get_subject, list_subjects, list_subjects_page
from fwrouter_api.services.external_source_observations import (
    cached_external_source_observations,
    resolve_unscoped_subject_observation,
)
from fwrouter_api.services.health_contract import is_unconfirmed_stale_explicit_xray
from fwrouter_api.services.provider_recovery import emergency_override
from fwrouter_api.services.subject_taxonomy import external_ingress_contract
from fwrouter_api.services.ui_state_common import _xray_subject_recent_activity_ids
from fwrouter_api.services.watchdog_status import load_watchdog_module
from fwrouter_api.services.xray_runtime_state import _load_xray_bindings_state
from fwrouter_api.services.state_projection_types import (
    EntityStateProjectionDTO,
    StateExecutionDTO,
    StateIntentDTO,
    StateObservationDTO,
    StateProjectionDTO,
    StateReconcileDTO,
)


ERROR_OBSERVATION_STATES = {"failed"}
WARNING_OBSERVATION_STATES = {"degraded", "stale", "unknown", "not_configured", "missing"}
RUNNING_OBSERVATION_STATES = {"running", "active"}
INACTIVE_OBSERVATION_STATES = {"inactive", "stopped", "paused"}
ACTIVE_EXECUTION_STATES = {"pending", "running", "applying"}
DEFAULT_STALE_AFTER_SECONDS = 300
LIVE_PROBE_STALE_AFTER_SECONDS = 30
LAN_INVENTORY_STALE_GRACE_SECONDS = 300
NONBLOCKING_WATCHDOG_ERROR_CODES = {
    "WATCHDOG_FAILOVER_COOLDOWN",
    "WATCHDOG_MANUAL_SELECTION",
}


def _dump(dto: EntityStateProjectionDTO) -> dict[str, Any]:
    return dto.model_dump(mode="json")


def _safe_health(adapter: Any) -> dict[str, Any]:
    key = f"state_projection.adapter_health.{adapter.__class__.__module__}.{adapter.__class__.__name__}"
    return get_live_probe_cache(
        key,
        ttl_seconds=LIVE_HEALTH_TTL_SECONDS,
        loader=lambda: adapter_health_snapshot(adapter),
    )


def _parse_timestamp(value: Any) -> datetime | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        try:
            parsed = datetime.strptime(text, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _format_timestamp(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.astimezone(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def compute_staleness(
    observed_at: Any,
    *,
    stale_after_seconds: int | None = DEFAULT_STALE_AFTER_SECONDS,
    now: datetime | None = None,
) -> dict[str, Any]:
    observed = _parse_timestamp(observed_at)
    if observed is None or stale_after_seconds is None:
        return {"stale": False, "stale_after": None, "age_seconds": None}
    stale_after = observed + timedelta(seconds=stale_after_seconds)
    current = (now or datetime.now(UTC)).astimezone(UTC)
    return {
        "stale": current > stale_after,
        "stale_after": _format_timestamp(stale_after),
        "age_seconds": max(0, int((current - observed).total_seconds())),
    }


def _execution_state(legacy_apply_state: str | None, *, error_code: str | None = None) -> str:
    state = str(legacy_apply_state or "").strip().lower()
    if state in {"pending", "applying", "running"}:
        return "running" if state == "applying" else "pending"
    if state == "failed" or error_code:
        return "failed"
    if state in {"clean", "success", "idle", "active"}:
        return "idle"
    return "unknown"


def _module_execution_state(module_name: Any, legacy_apply_state: str | None, *, error_code: str | None = None) -> str:
    if str(module_name or "") == "watchdog" and str(error_code or "") in NONBLOCKING_WATCHDOG_ERROR_CODES:
        return _execution_state(legacy_apply_state)
    return _execution_state(legacy_apply_state, error_code=error_code)


def _is_nonblocking_watchdog_error(module_name: Any, error_code: Any) -> bool:
    return str(module_name or "") == "watchdog" and str(error_code or "") in NONBLOCKING_WATCHDOG_ERROR_CODES


def compute_reconcile_state(
    *,
    intent_state: str | None = None,
    execution_state: str | None = None,
    observation_state: str | None = None,
    intent_mode: str | None = None,
    live_mode: str | None = None,
    runtime_error: str | None = None,
    inactive: bool = False,
    disabled: bool = False,
    stale: bool = False,
    active_required: bool = False,
    scoped_status: str | None = None,
    legacy_ambiguity: str | None = None,
    drift_reason: str | None = None,
    details: dict[str, Any] | None = None,
) -> StateReconcileDTO:
    resolved_details = dict(details or {})
    if inactive:
        return StateReconcileDTO(state="not_applicable", reason_code="ENTITY_INACTIVE", details=resolved_details)
    if disabled and observation_state not in RUNNING_OBSERVATION_STATES:
        return StateReconcileDTO(state="not_applicable", reason_code="INTENT_DISABLED", details=resolved_details)
    if runtime_error:
        return StateReconcileDTO(state="runtime_drift", reason_code=runtime_error, details=resolved_details)
    if legacy_ambiguity:
        return StateReconcileDTO(state="legacy_ambiguous", reason_code=legacy_ambiguity, details=resolved_details)
    if scoped_status == "applied":
        return StateReconcileDTO(state="in_sync", details=resolved_details)
    if scoped_status and scoped_status.startswith("pending_"):
        return StateReconcileDTO(
            state="intent_newer_than_runtime",
            reason_code=scoped_status.upper(),
            details=resolved_details,
        )
    if execution_state in ACTIVE_EXECUTION_STATES:
        return StateReconcileDTO(state="intent_newer_than_runtime", details=resolved_details)
    if intent_mode and live_mode and intent_mode != live_mode:
        return StateReconcileDTO(
            state="runtime_drift",
            reason_code=drift_reason or "INTENT_RUNTIME_MODE_MISMATCH",
            details=resolved_details,
        )
    if stale:
        return StateReconcileDTO(state="observation_stale", reason_code="OBSERVATION_STALE", details=resolved_details)
    if active_required and observation_state not in RUNNING_OBSERVATION_STATES:
        return StateReconcileDTO(
            state="observation_stale",
            reason_code="RUNTIME_NOT_CONFIRMED",
            details=resolved_details,
        )
    return StateReconcileDTO(state="in_sync", details=resolved_details)


def compute_health_level(
    *,
    execution: StateExecutionDTO,
    observation: StateObservationDTO,
    reconcile: StateReconcileDTO,
    inactive: bool = False,
    disabled: bool = False,
) -> StateProjectionDTO:
    if disabled:
        return StateProjectionDTO(state="disabled", severity="none", message_key="state.disabled")
    if inactive:
        return StateProjectionDTO(state="inactive", severity="info", message_key="state.inactive")
    if execution.state == "failed" or observation.state in ERROR_OBSERVATION_STATES:
        return StateProjectionDTO(state="failed", severity="error", message_key="state.failed")
    if reconcile.state == "runtime_drift":
        return StateProjectionDTO(
            state="degraded",
            severity="warning",
            message_key="state.runtime_drift",
            recommended_actions=["reconcile"],
        )
    if reconcile.state == "unknown":
        return StateProjectionDTO(state="unknown", severity="warning", message_key="state.unknown")
    if (
        execution.state in ACTIVE_EXECUTION_STATES
        or observation.stale
        or observation.state in WARNING_OBSERVATION_STATES
        or reconcile.state not in {"in_sync", "not_applicable"}
    ):
        return StateProjectionDTO(state="warning", severity="warning", message_key="state.warning")
    return StateProjectionDTO(state="healthy", severity="none", message_key="state.healthy")


def _basic_projection(
    *,
    execution: StateExecutionDTO,
    observation: StateObservationDTO,
    reconcile: StateReconcileDTO,
    inactive: bool = False,
    disabled: bool = False,
) -> StateProjectionDTO:
    return compute_health_level(
        execution=execution,
        observation=observation,
        reconcile=reconcile,
        inactive=inactive,
        disabled=disabled,
    )


def _read_routing_global_state_readonly() -> dict[str, Any] | None:
    with db_session() as connection:
        row = connection.execute(
            """
            SELECT
                id,
                desired_mode,
                applied_mode,
                selective_default,
                server_mode,
                desired_fixed_server_id,
                applied_fixed_server_id,
                fixed_server_until,
                active_auto_server_id,
                apply_state,
                error_code,
                error_message,
                updated_at
            FROM routing_global_state
            WHERE id = 1
            """
        ).fetchone()
    return dict(row) if row is not None else None


def _routing_snapshot_readonly() -> dict[str, Any]:
    return _read_routing_global_state_readonly() or {
        "desired_mode": "direct",
        "applied_mode": None,
        "selective_default": "direct",
        "server_mode": "auto",
        "desired_fixed_server_id": None,
        "applied_fixed_server_id": None,
        "fixed_server_until": None,
        "active_auto_server_id": None,
        "apply_state": "pending",
        "error_code": None,
        "error_message": None,
        "updated_at": None,
    }


def _read_active_user_overrides_readonly(subject_ids: list[str]) -> dict[str, dict[str, Any]]:
    normalized = [str(subject_id).strip() for subject_id in subject_ids if str(subject_id).strip()]
    if not normalized:
        return {}
    placeholders = ", ".join("?" for _ in normalized)
    with db_session() as connection:
        rows = connection.execute(
            f"""
            SELECT subject_id, override_mode, override_until, created_by, updated_at
            FROM subject_user_overrides
            WHERE subject_id IN ({placeholders})
              AND override_mode IS NOT NULL
              AND override_until > CURRENT_TIMESTAMP
            """,
            tuple(normalized),
        ).fetchall()
    return {str(row["subject_id"]): dict(row) for row in rows}


def _read_active_server_overrides_readonly(subject_ids: list[str]) -> dict[str, dict[str, Any]]:
    normalized = [str(subject_id).strip() for subject_id in subject_ids if str(subject_id).strip()]
    if not normalized:
        return {}
    placeholders = ", ".join("?" for _ in normalized)
    with db_session() as connection:
        rows = connection.execute(
            f"""
            SELECT subject_id, selected_server_id, selected_target_kind, selected_until, apply_state, error_code, error_message, updated_at
            FROM subject_server_overrides
            WHERE subject_id IN ({placeholders})
              AND (selected_target_kind = 'vpn_auto' OR selected_server_id IS NOT NULL)
              AND selected_until > CURRENT_TIMESTAMP
            """,
            tuple(normalized),
        ).fetchall()
    return {
        str(row["subject_id"]): project_row(row)
        for row in rows
        if project_row(row) is not None
    }


def _read_server_runtime_summary_readonly(server_id: str | None) -> dict[str, Any] | None:
    if not server_id:
        return None
    with db_session() as connection:
        row = connection.execute(
            """
            SELECT
                s.server_id,
                s.server_name,
                s.inventory_state,
                s.updated_at,
                p.vpn_auto,
                p.vpn_auto_priority,
                p.vpn_auto_priority_origin,
                p.global_list,
                ping.status AS health_status,
                ping.last_ping_ms,
                ping.checked_at,
                ping.error_code AS health_error_code,
                ping.error_message AS health_error_message
            FROM servers s
            LEFT JOIN server_preferences p ON p.server_id = s.server_id
            LEFT JOIN server_ping_state ping ON ping.server_id = s.server_id
            WHERE s.server_id = ?
            """,
            (server_id,),
        ).fetchone()
    return dict(row) if row is not None else None


def _module_observation(module: dict[str, Any], runtime_context: dict[str, Any] | None = None) -> StateObservationDTO:
    name = str(module.get("module_name") or "")
    state_source = str(module.get("state_source") or "database")
    runtime = (runtime_context or {}).get(name) if isinstance(runtime_context, dict) else None
    if isinstance(runtime, dict):
        observed_at = runtime.get("observed_at") or module.get("updated_at")
        staleness = compute_staleness(
            observed_at,
            stale_after_seconds=runtime.get("stale_after_seconds", LIVE_PROBE_STALE_AFTER_SECONDS),
        )
        return StateObservationDTO(
            state=str(runtime.get("observed_state") or module.get("runtime_state") or "unknown"),
            source=str(runtime.get("source") or "runtime_probe"),
            observed_at=observed_at,
            stale_after=staleness["stale_after"],
            stale=bool(staleness["stale"]),
            evidence={
                "lifecycle_mode": module.get("lifecycle_mode"),
                "installed": bool(module.get("installed")),
                "state_source": state_source,
                "module_name": name,
                "intent_state": module.get("desired_state"),
                "observed_state": runtime.get("observed_state"),
                "stale_after": staleness["stale_after"],
                "age_seconds": staleness["age_seconds"],
                **(runtime.get("evidence") if isinstance(runtime.get("evidence"), dict) else {}),
            },
        )
    staleness = compute_staleness(module.get("updated_at"))
    return StateObservationDTO(
        state=str(module.get("runtime_state") or "unknown"),
        source="live_projection" if state_source == "runtime_projection" else "database",
        observed_at=module.get("updated_at"),
        stale_after=staleness["stale_after"],
        stale=bool(staleness["stale"]),
        evidence={
            "lifecycle_mode": module.get("lifecycle_mode"),
            "installed": bool(module.get("installed")),
            "state_source": state_source,
            "module_name": name,
            "intent_state": module.get("desired_state"),
            "observed_state": module.get("runtime_state"),
            "stale_after": staleness["stale_after"],
            "age_seconds": staleness["age_seconds"],
        },
    )


def _project_module(module: dict[str, Any], runtime_context: dict[str, Any] | None = None) -> EntityStateProjectionDTO:
    desired_state = str(module.get("desired_state") or "disabled")
    execution = StateExecutionDTO(
        state=_module_execution_state(
            module.get("module_name"),
            module.get("apply_state"),
            error_code=module.get("error_code"),
        ),
        legacy_apply_state=module.get("apply_state"),
        error_code=module.get("error_code"),
        error_message=module.get("error_message"),
        updated_at=module.get("updated_at"),
    )
    observation = _module_observation(module, runtime_context)
    disabled = desired_state == "disabled"
    if _is_nonblocking_watchdog_error(module.get("module_name"), module.get("error_code")):
        reconcile = StateReconcileDTO(
            state="observation_stale",
            reason_code=str(module.get("error_code")),
        )
    elif desired_state == "enabled" and observation.state in RUNNING_OBSERVATION_STATES and execution.state != "failed":
        reconcile = StateReconcileDTO(state="in_sync")
    elif desired_state == "disabled" and observation.state in RUNNING_OBSERVATION_STATES:
        reconcile = StateReconcileDTO(
            state="legacy_ambiguous",
            reason_code="MODULE_DISABLED_BUT_RUNTIME_RUNNING",
        )
    elif execution.state in ACTIVE_EXECUTION_STATES:
        reconcile = StateReconcileDTO(state="intent_newer_than_runtime")
    elif disabled:
        reconcile = StateReconcileDTO(state="not_applicable")
    else:
        reconcile = StateReconcileDTO(state="observation_stale", reason_code="MODULE_RUNTIME_NOT_CONFIRMED")
    return EntityStateProjectionDTO(
        entity={
            "type": "module",
            "id": module.get("module_name"),
            "role": module.get("module_name"),
            "label": module.get("module_name"),
        },
        identity={
            "module_name": module.get("module_name"),
            "stable_key": module.get("module_name"),
            "display_name": module.get("module_name"),
        },
        intent=StateIntentDTO(
            state=desired_state,
            source="database",
            updated_at=module.get("updated_at"),
            details={"lifecycle_mode": module.get("lifecycle_mode")},
        ),
        execution=execution,
        observation=observation,
        reconcile=reconcile,
        projection=_basic_projection(
            execution=execution,
            observation=observation,
            reconcile=reconcile,
            disabled=disabled,
        ),
        effective={
            "intent_state": desired_state,
            "observed_state": observation.state,
            "reconcile_state": reconcile.state,
            "stale_after": observation.stale_after,
        },
        reason={"code": reconcile.reason_code, "source": observation.source},
        legacy={"raw": module},
    )


def _module_runtime_context(snapshot: StateSnapshot | None = None) -> dict[str, dict[str, Any]]:
    vpn_snapshot = snapshot or StateSnapshot()
    vpn_not_configured = (
        vpn_snapshot.vpn_not_configured()
    )
    runtime_enforcement = (
        snapshot.runtime_enforcement()
        if snapshot
        else build_runtime_enforcement_state(
            mihomo_health=vpn_snapshot.mihomo_health_model(),
        )
    )
    bypass = snapshot.bypass_state() if snapshot else get_core_bypass_state()
    mihomo_health = (
        vpn_snapshot.mihomo_health()
    )
    if snapshot:
        xray_health = snapshot.xray_health()
    else:
        from fwrouter_api.services.xray_runtime_state import (
            _load_xray_bindings_state,
            _module_state,
            xray_runtime_not_configured,
        )

        xray_module = _module_state("xray")
        xray_unconfigured = bool(
            xray_module is None
            and xray_runtime_not_configured(
                module=None,
                subjects=list_subjects(include_deleted=False, limit=1000),
                bindings=_load_xray_bindings_state(),
                adapter=xray_adapter_module.DEFAULT_XRAY_ADAPTER,
            )
        )
        xray_health = (
            {
                "runtime_state": "not_configured",
                "message": "Xray runtime is not configured.",
                "checked_at": None,
                "details": {},
            }
            if xray_unconfigured
            else _safe_health(xray_adapter_module.DEFAULT_XRAY_ADAPTER)
        )
    watchdog_runtime = snapshot.watchdog_runtime() if snapshot else _read_watchdog_runtime_state()
    core_state = (
        "paused"
        if bool(bypass.get("enabled"))
        else "running"
        if bool(runtime_enforcement.get("traffic_enforcement_guaranteed"))
        else "degraded"
        if runtime_enforcement.get("enforcement_level") != "owned_table_missing"
        else "stopped"
    )
    return {
        "core": {
            "observed_state": core_state,
            "source": "dataplane_probe",
            "observed_at": runtime_enforcement.get("checked_at"),
            "evidence": {"runtime_enforcement": runtime_enforcement, "bypass": bypass},
        },
        "vpn": {
            "observed_state": str(mihomo_health.get("runtime_state") or "unknown"),
            "source": str(mihomo_health.get("source") or ("configuration" if vpn_not_configured else "vpn_adapter")),
            "observed_at": mihomo_health.get("checked_at"),
            "evidence": {"health": mihomo_health},
        },
        "xray": {
            "observed_state": str(xray_health.get("runtime_state") or "unknown"),
            "source": "xray_adapter",
            "observed_at": xray_health.get("checked_at"),
            "evidence": {"health": xray_health},
        },
        "watchdog": {
            "observed_state": "running" if bool(watchdog_runtime.get("present")) else "unknown",
            "source": "watchdog_state",
            "observed_at": watchdog_runtime.get("updated_at"),
            "evidence": watchdog_runtime,
        },
    }


def build_module_state_projection(*, snapshot: StateSnapshot | None = None) -> dict[str, Any]:
    try:
        runtime_context = _module_runtime_context(snapshot)
    except TypeError as exc:
        if snapshot is not None or "positional" not in str(exc):
            raise
        runtime_context = _module_runtime_context()
    modules = snapshot.modules() if snapshot else fetch_modules()
    items = [_dump(_project_module(module, runtime_context)) for module in modules]
    return {"items": items, "summary": _summary(items)}


def _subject_observation(
    subject: dict[str, Any],
    scoped_runtime: dict[str, Any] | None,
    *,
    external_observation: Any = None,
) -> StateObservationDTO:
    if external_observation is None:
        external_observation = subject.get("_external_source_observation")
    runtime_state = str(subject.get("runtime_state") or "unknown")
    is_active = bool(subject.get("is_active"))
    state = "active" if is_active and runtime_state in {"active", "running"} else runtime_state
    evidence = {"is_active": is_active, "is_deleted": bool(subject.get("is_deleted"))}
    if scoped_runtime:
        evidence["scoped_runtime"] = scoped_runtime
    if isinstance(external_observation, dict):
        evidence["external_source_observation"] = external_observation
        presence = str(external_observation.get("presence") or external_observation.get("runtime_state") or "unknown")
        observed_at = external_observation.get("observed_at")
        staleness = compute_staleness(observed_at, stale_after_seconds=LIVE_PROBE_STALE_AFTER_SECONDS)
        if presence not in {"online", "offline", "missing"} or staleness["age_seconds"] is None or staleness["stale"]:
            state = "unknown"
        elif presence == "online":
            state = "active" if is_active else "inactive"
        elif presence == "missing":
            state = "missing"
        else:
            state = "offline"
        return StateObservationDTO(
            state=state,
            source="external_source_observation+database",
            observed_at=observed_at,
            stale_after=staleness["stale_after"],
            stale=bool(staleness["stale"]) if is_active else False,
            evidence=evidence,
        )
    metadata = subject.get("metadata") if isinstance(subject.get("metadata"), dict) else {}
    inventory_source = str(metadata.get("source") or "")
    lan_inventory_backed = (
        str(subject.get("subject_type") or "") == "lan"
        and inventory_source == "dnsmasq_leases"
    )
    stale_after_seconds = DEFAULT_STALE_AFTER_SECONDS
    if lan_inventory_backed:
        try:
            inventory_interval = int(get_settings().subject_inventory_interval_seconds)
        except (AttributeError, TypeError, ValueError):
            inventory_interval = 3600
        stale_after_seconds = max(30, inventory_interval) + LAN_INVENTORY_STALE_GRACE_SECONDS
    observed_at = subject.get("last_seen_at")
    if (
        lan_inventory_backed and is_active and state == "active"
        and (scoped_runtime or {}).get("status") != "applied"
    ):
        now = datetime.now(UTC)
        try:
            lease_seen_at = _parse_timestamp(observed_at)
        except OverflowError:
            lease_seen_at = None
        if lease_seen_at is None or lease_seen_at > now:
            # An inventory edit cannot replace missing or invalid lease evidence.
            observed_at = None
            state = "unknown"
        staleness = compute_staleness(observed_at, stale_after_seconds=stale_after_seconds, now=now)
    else:
        observed_at = observed_at or subject.get("updated_at")
        staleness = compute_staleness(observed_at, stale_after_seconds=stale_after_seconds)
    if lan_inventory_backed:
        evidence["inventory_observation_source"] = inventory_source
    if lan_inventory_backed and staleness["stale"] and is_active:
        state = "unknown"
    return StateObservationDTO(
        state=state,
        source="database+scoped_runtime" if scoped_runtime else "database",
        observed_at=observed_at,
        stale_after=staleness["stale_after"],
        stale=bool(staleness["stale"]) if is_active else False,
        evidence=evidence,
    )


def _project_subject(
    subject: dict[str, Any], *, include_legacy: bool = True, external_observation_unconfirmed: bool = False,
) -> EntityStateProjectionDTO:
    effective = subject.get("effective_state") if isinstance(subject.get("effective_state"), dict) else {}
    scoped_runtime = effective.get("scoped_runtime") if isinstance(effective.get("scoped_runtime"), dict) else None
    desired_mode = str(subject.get("desired_mode") or "global")
    apply_state = str(subject.get("apply_state") or "clean")
    execution = StateExecutionDTO(
        state=_execution_state(apply_state),
        legacy_apply_state=apply_state,
        applied_mode=subject.get("applied_mode"),
        updated_at=subject.get("updated_at"),
        details={
            "effective_mode": effective.get("effective_mode"),
            "dataplane_path": effective.get("dataplane_path"),
            "server_override": effective.get("server_override"),
        },
    )
    external_observation = (
        {"presence": "unknown"} if external_observation_unconfirmed else subject.get("_external_source_observation")
    )
    observation = _subject_observation(subject, scoped_runtime, external_observation=external_observation)
    external_presence = str((external_observation or {}).get("presence") or "")
    external_missing_active = (
        isinstance(external_observation, dict)
        and external_presence == "missing"
        and bool(subject.get("is_active"))
    )
    external_online_active = (
        isinstance(external_observation, dict)
        and external_presence == "online"
        and bool(subject.get("is_active"))
    )
    external_unavailable_active = (
        isinstance(external_observation, dict)
        and external_presence in {"offline", "missing", "unknown"}
        and bool(subject.get("is_active"))
    )
    external_observation_unconfirmed = (
        isinstance(external_observation, dict)
        and bool(subject.get("is_active"))
        and observation.state == "unknown"
    )
    explicit_xray_client = (
        str(subject.get("subject_type") or "").strip().lower() == "explicit_external_client"
        and str(subject.get("implementation_kind") or "").strip().lower() == "xray"
    )
    inactive = bool(subject.get("is_deleted")) or not bool(subject.get("is_active")) or observation.state == "inactive"
    scoped_status = str((scoped_runtime or {}).get("status") or "")
    if inactive:
        reconcile = StateReconcileDTO(
            state="not_applicable",
            reason_code="SUBJECT_INACTIVE",
            details={"scoped_runtime_status": scoped_status or None},
        )
    elif (
        (isinstance(external_observation, dict) or explicit_xray_client)
        and execution.state == "failed"
    ):
        reconcile = StateReconcileDTO(state="runtime_drift", reason_code="SUBJECT_APPLY_FAILED")
    elif scoped_status in {"failed", "drift", "runtime_drift"}:
        reconcile = StateReconcileDTO(
            state="runtime_drift" if scoped_status != "failed" else "failed",
            reason_code=str((scoped_runtime or {}).get("reason_code") or scoped_status.upper()),
            details={"scoped_runtime_status": scoped_status},
        )
    elif external_observation_unconfirmed:
        reconcile = StateReconcileDTO(
            state="unknown",
            reason_code="EXTERNAL_SOURCE_OBSERVATION_UNCONFIRMED",
            details={
                "presence": external_presence or "unknown",
                "observed_at": observation.observed_at,
                "stale_after": observation.stale_after,
            },
        )
    elif external_unavailable_active:
        reconcile = StateReconcileDTO(
            state="observation_stale",
            reason_code="EXTERNAL_SOURCE_MISSING" if external_missing_active else "EXTERNAL_SOURCE_OFFLINE",
            details={
                "provider": external_observation.get("provider") if isinstance(external_observation, dict) else None,
                "provider_connection_id": external_observation.get("provider_connection_id") if isinstance(external_observation, dict) else None,
                "external_id": external_observation.get("external_id") if isinstance(external_observation, dict) else None,
                "live_status_observed_at": observation.observed_at,
            },
        )
    elif scoped_status == "applied" and execution.state not in ACTIVE_EXECUTION_STATES:
        reconcile = compute_reconcile_state(
            scoped_status=scoped_status,
            details={"scoped_runtime_status": scoped_status or None},
        )
    elif scoped_status.startswith("pending_"):
        reconcile = StateReconcileDTO(
            state="intent_newer_than_runtime",
            reason_code=scoped_status.upper(),
        )
    elif execution.state in ACTIVE_EXECUTION_STATES:
        reconcile = StateReconcileDTO(state="intent_newer_than_runtime")
    elif external_online_active:
        reconcile = StateReconcileDTO(
            state="in_sync",
            details={
                "provider": external_observation.get("provider") if isinstance(external_observation, dict) else None,
                "provider_connection_id": external_observation.get("provider_connection_id") if isinstance(external_observation, dict) else None,
                "external_id": external_observation.get("external_id") if isinstance(external_observation, dict) else None,
                "live_status_observed_at": observation.observed_at,
            },
        )
    elif subject.get("applied_mode") is None and desired_mode not in {"enabled", "direct"}:
        reconcile = StateReconcileDTO(
            state="legacy_ambiguous",
            reason_code="SUBJECT_APPLIED_MODE_MISSING",
        )
    elif (
        observation.state == "unknown"
        and observation.observed_at is None
        and (observation.evidence or {}).get("inventory_observation_source") == "dnsmasq_leases"
    ):
        reconcile = StateReconcileDTO(state="unknown", reason_code="RUNTIME_NOT_CONFIRMED")
    else:
        reconcile = StateReconcileDTO(state="in_sync")
    projection = _basic_projection(
        execution=execution,
        observation=observation,
        reconcile=reconcile,
        inactive=inactive,
        disabled=desired_mode == "disabled",
    )
    # The resolver describes expected policy, not proof of execution or egress.
    if execution.state != "idle" or not execution.applied_mode or reconcile.state != "in_sync":
        execution.details["effective_mode"] = None
        execution.details["dataplane_path"] = None
    if not inactive and desired_mode != "disabled" and is_unconfirmed_stale_explicit_xray(
        subject_role=subject.get("subject_role"),
        subject_type=subject.get("subject_type"),
        implementation_kind=subject.get("implementation_kind"),
        observation_stale=observation.stale,
        reconcile_state=reconcile.state,
        projection_state=projection.state,
    ):
        projection = StateProjectionDTO(
            state="unknown",
            severity="info",
            message_key="state.unknown",
        )
    observation_evidence = observation.evidence if isinstance(observation.evidence, dict) else {}
    if (
        observation_evidence.get("inventory_observation_source") == "dnsmasq_leases"
        and observation.stale
        and not inactive
        and desired_mode != "disabled"
        and reconcile.state in {"in_sync", "observation_stale"}
        and execution.state != "failed"
    ):
        projection = StateProjectionDTO(
            state="unknown",
            severity="info",
            message_key="state.unknown",
        )
    return EntityStateProjectionDTO(
        entity={
            "type": "subject",
            "id": subject.get("subject_id"),
            "role": subject.get("subject_role"),
            "label": subject.get("alias") or subject.get("display_name") or subject.get("subject_id"),
        },
        identity={
            "subject_id": subject.get("subject_id"),
            "stable_key": subject.get("stable_key"),
            "display_name": subject.get("alias") or subject.get("display_name") or subject.get("subject_id"),
        },
        intent=StateIntentDTO(
            state="deleted" if bool(subject.get("is_deleted")) else "configured",
            mode=desired_mode,
            source="database",
            updated_at=subject.get("updated_at"),
            details={
                "subject_type": subject.get("subject_type"),
                "implementation_kind": subject.get("implementation_kind"),
                "effective_mode": effective.get("effective_mode"),
            },
        ),
        execution=execution,
        observation=observation,
        reconcile=reconcile,
        projection=projection,
        effective={
            "mode": effective.get("effective_mode"),
            "mode_source": effective.get("mode_source"),
            "dataplane_path": effective.get("dataplane_path"),
            "selected_server_id": effective.get("selected_server_id"),
            "selected_server_source": effective.get("selected_server_source"),
            "scoped_runtime_status": scoped_status or None,
            "control_plane_direct_safe": (scoped_runtime or {}).get("control_plane_direct_safe"),
            "inventory_classification": (scoped_runtime or {}).get("inventory_classification"),
        },
        reason={
            "code": (scoped_runtime or {}).get("resolution_reason") or reconcile.reason_code,
            "mode_source": effective.get("mode_source"),
            "source": observation.source,
        },
        legacy={"raw": subject} if include_legacy else {},
    )


def subject_projection_covers(projection: dict[str, Any], expected_ids: list[str]) -> bool:
    """Check the inventory boundary and both directions of the typed ID join."""
    items = projection.get("items")
    summary = projection.get("summary", {})
    if not isinstance(items, list) or not isinstance(summary, dict):
        return False
    if summary.get("inventory_complete", len(items) < SUBJECT_PAGE_LIMIT) is not True:
        return False
    if summary.get("total_count", len(items)) != len(items) or len(expected_ids) != len(items):
        return False
    projected_ids = {
        str(item["entity"]["id"])
        for item in items
        if isinstance(item, dict) and isinstance(item.get("entity"), dict) and item["entity"].get("id")
        and isinstance(item.get("observation"), dict)
        and isinstance(item["observation"].get("evidence"), dict)
        and isinstance(item["observation"]["evidence"].get("is_active"), bool)
    }
    return len(projected_ids) == len(items) and projected_ids == set(expected_ids)


def subject_state_confirmed(item: dict[str, Any]) -> bool:
    observation = item.get("observation") or {}
    return bool(
        (item.get("projection") or {}).get("state") in {"healthy", "inactive", "disabled"}
        and (item.get("reconcile") or {}).get("state") in {"in_sync", "not_applicable"}
        and (item.get("execution") or {}).get("state") == "idle"
        and not observation.get("stale")
        and observation.get("state") not in {None, "unknown", "unavailable"}
    )


def build_subject_state_projection(
    *,
    subject_id: str | None = None,
    include_deleted: bool = False,
    limit: int = SUBJECT_PAGE_LIMIT,
    include_legacy: bool = True,
    snapshot: StateSnapshot | None = None,
) -> dict[str, Any]:
    if subject_id:
        raw = snapshot.subject(subject_id, include_deleted=include_deleted) if snapshot else get_subject(subject_id)
        if raw is None or (bool(raw.get("is_deleted")) and not include_deleted):
            return {"subject": None}
        subjects = [raw]
    else:
        subjects, inventory_complete = (
            snapshot.subject_page(include_deleted=include_deleted, limit=limit)
            if snapshot
            else list_subjects_page(include_deleted=include_deleted, limit=limit)
        )

    routing = (snapshot.routing_global_state() if snapshot else _read_routing_global_state_readonly()) or _routing_snapshot_readonly()
    runtime_enforcement = snapshot.runtime_enforcement() if snapshot else build_runtime_enforcement_state()
    bypass = snapshot.bypass_state() if snapshot else get_core_bypass_state()
    subject_ids = [str(subject["subject_id"]) for subject in subjects]
    user_overrides = snapshot.user_overrides(subject_ids) if snapshot else _read_active_user_overrides_readonly(subject_ids)
    server_overrides = snapshot.server_overrides(subject_ids) if snapshot else _read_active_server_overrides_readonly(subject_ids)
    external_source_providers = sorted(
        {
            str(subject.get("implementation_kind") or "").strip().lower()
            for subject in subjects
            if str(subject.get("subject_role") or "").strip().lower() == "external_network_source"
            and external_ingress_contract(str(subject.get("implementation_kind") or "").strip().lower()) is not None
        }
    )
    external_source_states = {
        provider: (
            snapshot.external_source_observations(provider)
            if snapshot
            else cached_external_source_observations(provider)
        )
        for provider in external_source_providers
    }

    enriched = []
    unconfirmed_subject_ids: set[str] = set()
    for subject in subjects:
        enriched_subject = enrich_subject_with_effective_state(
            subject,
            routing=routing,
            user_override=user_overrides.get(str(subject["subject_id"])),
            server_override=server_overrides.get(str(subject["subject_id"])),
            runtime_enforcement=runtime_enforcement,
            bypass_state=bypass,
        )
        implementation_kind = str(enriched_subject.get("implementation_kind") or "").strip().lower()
        subject_key = str(enriched_subject.get("subject_id") or "")
        if str(enriched_subject.get("subject_role") or "").strip().lower() == "external_network_source":
            provider_state = external_source_states.get(implementation_kind)
            metadata = enriched_subject.get("metadata")
            live_observation, resolution = resolve_unscoped_subject_observation(
                implementation_kind,
                subject_key,
                metadata.get("connection_id") if isinstance(metadata, dict) else None,
                provider_state,
            )
            if resolution in {"unconfirmed", "unavailable"}:
                unconfirmed_subject_ids.add(subject_key)
            elif resolution == "missing" and isinstance(provider_state, dict):
                live_observation = {
                    "provider": implementation_kind,
                    "provider_connection_id": provider_state.get("provider_connection_id"),
                    "external_id": subject_key,
                    "subject_id": subject_key,
                    "presence": "missing",
                    "runtime_state": "missing",
                    "observed_at": provider_state.get("observed_at"),
                    "is_local_identity": False,
                    "metadata": {"subject_id": subject_key},
                }
            if isinstance(live_observation, dict):
                enriched_subject["_external_source_observation"] = live_observation
        enriched.append(enriched_subject)
    enriched_by_id = {str(item.get("subject_id")): item for item in enriched}
    items = []
    for item in subjects:
        subject_key = str(item["subject_id"])
        projected = _dump(
            _project_subject(
                enriched_by_id.get(subject_key, item),
                include_legacy=include_legacy,
                external_observation_unconfirmed=subject_key in unconfirmed_subject_ids,
            )
        )
        if not include_legacy:
            projected.pop("legacy", None)
        items.append(projected)
    if subject_id:
        return {"subject": items[0] if items else None}
    summary = _summary(items)
    summary["inventory_complete"] = inventory_complete
    if not summary["drift_count"] and (not inventory_complete or not all(map(subject_state_confirmed, items))):
        summary["drift_count"] = None
    return {"items": items, "summary": summary}


def build_routing_state_projection(*, snapshot: StateSnapshot | None = None) -> dict[str, Any]:
    routing = snapshot.routing_global_state() if snapshot else _read_routing_global_state_readonly()
    live_payload = snapshot.live_dataplane_payload() if snapshot else read_live_dataplane_payload()
    runtime = snapshot.runtime_enforcement() if snapshot else build_runtime_enforcement_state()
    applied_manifest = snapshot.applied_manifest() if snapshot else read_applied_manifest()
    rules_state = snapshot.rules_state() if snapshot else get_rules_state()
    rules_metadata = snapshot.rules_metadata() if snapshot else list_rules_metadata()
    profile = runtime.get("profile") if isinstance(runtime.get("profile"), dict) else {}
    selective_rules = runtime.get("selective_rules")
    if not isinstance(selective_rules, dict):
        selective_rules = {}
    desired_mode = str((routing or {}).get("desired_mode") or "direct")
    emergency = emergency_override()
    applied_mode = (routing or {}).get("applied_mode")
    apply_state = (routing or {}).get("apply_state")
    execution = StateExecutionDTO(
        state=_execution_state(apply_state, error_code=(routing or {}).get("error_code")),
        legacy_apply_state=apply_state,
        applied_mode=applied_mode,
        error_code=(routing or {}).get("error_code"),
        error_message=(routing or {}).get("error_message"),
        updated_at=(routing or {}).get("updated_at"),
        details={
            "server_mode": (routing or {}).get("server_mode"),
            "active_auto_server_id": (routing or {}).get("active_auto_server_id"),
            "selected_server_id": (routing or {}).get("desired_fixed_server_id") or (routing or {}).get("active_auto_server_id"),
        },
    )
    live_mode = runtime.get("live_global_mode")
    emergency_direct_verified = bool(
        emergency
        and str(live_mode or "").lower() == "direct"
        and runtime.get("traffic_enforcement_guaranteed")
    )
    observation_state = (
        "running"
        if runtime.get("traffic_enforcement_guaranteed")
        else "degraded"
        if runtime.get("enforcement_level") != "owned_table_missing"
        else "missing"
    )
    observation = StateObservationDTO(
        state=observation_state,
        source="live_dataplane",
        observed_at=(live_payload or {}).get("checked_at") or (routing or {}).get("updated_at"),
        evidence={
            "enforcement_level": runtime.get("enforcement_level"),
            "live_global_mode": live_mode,
            "live_selective_default": runtime.get("live_selective_default"),
            "traffic_enforcement_guaranteed": runtime.get("traffic_enforcement_guaranteed"),
            "applied_manifest_present": isinstance(applied_manifest, dict),
            "dataplane_status": {
                "supported_modes": runtime.get("supported_modes"),
                "missing_runtime_requirements": runtime.get("missing_runtime_requirements"),
                "bypass_active": runtime.get("bypass_active"),
            },
            "selective_rules": selective_rules,
            "direct_exceptions": {
                "selective_default": (routing or {}).get("selective_default"),
                "protected_ipv4_count": len(profile.get("protected_ipv4") or []),
                "protected_ipv6_count": len(profile.get("protected_ipv6") or []),
            },
            "forced_vpn_bindings": {
                "subject_scoped_count": selective_rules.get("subject_scoped_count"),
                "xray_forced_vpn": False if emergency_direct_verified else None if emergency else True,
            },
        },
    )
    if emergency:
        live_direct_verified = emergency_direct_verified
        reconcile = StateReconcileDTO(
            state="in_sync" if live_direct_verified else "runtime_drift",
            reason_code="PROVIDER_EMERGENCY_DIRECT",
            details={
                "desired_mode": desired_mode,
                "effective_mode": "direct",
                "effective_override": "emergency_direct",
                "live_mode": live_mode,
            },
        )
    elif not routing:
        reconcile = StateReconcileDTO(state="unknown", reason_code="ROUTING_STATE_MISSING")
    elif runtime.get("active_mode_matches_intent"):
        reconcile = StateReconcileDTO(state="in_sync")
    elif execution.state in ACTIVE_EXECUTION_STATES:
        reconcile = StateReconcileDTO(state="intent_newer_than_runtime")
    else:
        reconcile = StateReconcileDTO(
            state="runtime_drift",
            reason_code="ROUTING_LIVE_MODE_MISMATCH",
            details={"desired_mode": desired_mode, "applied_mode": applied_mode, "live_mode": live_mode},
        )
    item = EntityStateProjectionDTO(
        entity={"type": "routing", "id": "global", "role": "routing_core", "label": "Global routing"},
        intent=StateIntentDTO(
            state="configured",
            mode=desired_mode,
            target_id=(routing or {}).get("desired_fixed_server_id") or (routing or {}).get("active_auto_server_id"),
            source="database",
            updated_at=(routing or {}).get("updated_at"),
            details={
                "selective_default": (routing or {}).get("selective_default"),
                "server_mode": (routing or {}).get("server_mode"),
                "global_mode": desired_mode,
                "selective_rules": {
                    "status": rules_state.get("status"),
                    "metadata_count": len(rules_metadata),
                    "counts": selective_rules,
                },
                "direct_exceptions": {
                    "source": "dataplane_profile",
                    "selective_default": (routing or {}).get("selective_default"),
                },
                "forced_vpn_bindings": {"xray_clients": "runtime_binding_required"},
            },
        ),
        execution=execution,
        observation=observation,
        reconcile=reconcile,
        projection=(
            StateProjectionDTO(
                state="warning" if reconcile.state == "in_sync" else "degraded",
                severity="warning" if reconcile.state == "in_sync" else "error",
                message_key="provider_emergency_direct",
                recommended_actions=["check_provider"],
            )
            if emergency
            else _basic_projection(execution=execution, observation=observation, reconcile=reconcile)
        ),
        effective={
            "global_mode": live_mode,
            "desired_global_mode": desired_mode,
            "effective_override": "emergency_direct" if emergency else None,
            "selective_default": runtime.get("live_selective_default") or (routing or {}).get("selective_default"),
            "dataplane_status": observation.state,
            "rules_runtime_confirmed": bool(runtime.get("traffic_enforcement_guaranteed")),
        },
        reason={
            "code": "provider_emergency_direct" if emergency else reconcile.reason_code,
            "source": observation.source,
            **({"message_key": "provider_emergency_direct"} if emergency else {}),
        },
        legacy={"raw": routing or {}, "runtime_enforcement": runtime},
    )
    return {"routing": _dump(item)}


def build_watchdog_state_projection(*, snapshot: StateSnapshot | None = None) -> dict[str, Any]:
    module = snapshot.watchdog_module() if snapshot else (load_watchdog_module() or {})
    runtime = snapshot.watchdog_runtime() if snapshot else _read_watchdog_runtime_state()
    desired_state = str(module.get("desired_state") or "disabled")
    nonblocking_error = _is_nonblocking_watchdog_error("watchdog", module.get("error_code"))
    execution = StateExecutionDTO(
        state=_module_execution_state(
            "watchdog",
            module.get("apply_state"),
            error_code=module.get("error_code"),
        ),
        legacy_apply_state=module.get("apply_state"),
        error_code=module.get("error_code"),
        error_message=module.get("error_message"),
        updated_at=module.get("updated_at"),
    )
    observation_state = (
        "running"
        if nonblocking_error and bool(runtime.get("present"))
        else str(module.get("runtime_state") or "unknown")
    )
    observation = StateObservationDTO(
        state=observation_state,
        source="database+watchdog_state",
        observed_at=runtime.get("updated_at") or module.get("updated_at"),
        evidence=runtime,
    )
    if desired_state == "disabled":
        reconcile = StateReconcileDTO(state="not_applicable")
    elif nonblocking_error:
        reconcile = StateReconcileDTO(
            state="observation_stale",
            reason_code=str(module.get("error_code")),
        )
    elif observation.state in {"running", "paused"} and execution.state != "failed":
        reconcile = StateReconcileDTO(state="in_sync")
    elif observation.state == "degraded":
        reconcile = StateReconcileDTO(state="runtime_drift", reason_code=module.get("error_code"))
    else:
        reconcile = StateReconcileDTO(state="observation_stale", reason_code="WATCHDOG_RUNTIME_NOT_CONFIRMED")
    item = EntityStateProjectionDTO(
        entity={"type": "watchdog", "id": "watchdog", "role": "automation", "label": "Watchdog"},
        intent=StateIntentDTO(state=desired_state, source="database", updated_at=module.get("updated_at")),
        execution=execution,
        observation=observation,
        reconcile=reconcile,
        projection=_basic_projection(
            execution=execution,
            observation=observation,
            reconcile=reconcile,
            disabled=desired_state == "disabled",
        ),
        reason={"code": reconcile.reason_code, "source": observation.source},
        legacy={"raw": {"module": module, "watchdog_state": runtime}},
    )
    return {"watchdog": _dump(item)}


def _read_watchdog_runtime_state() -> dict[str, Any]:
    with db_session() as connection:
        row = connection.execute(
            """
            SELECT
                id,
                path_key,
                failure_candidate_json,
                last_processed_decision_id,
                last_successful_failover_at,
                failover_path_key,
                previous_target_id,
                selected_target_id,
                cooldown_until,
                updated_at
            FROM watchdog_state
            WHERE id = 1
            """
        ).fetchone()
    if row is None:
        return {
            "id": 1,
            "path_key": None,
            "failure_candidate": None,
            "last_processed_decision_id": None,
            "last_successful_failover_at": None,
            "failover_path_key": None,
            "previous_target_id": None,
            "selected_target_id": None,
            "cooldown_until": None,
            "updated_at": None,
            "present": False,
        }
    try:
        candidate = json.loads(row["failure_candidate_json"]) if row["failure_candidate_json"] else None
    except json.JSONDecodeError:
        candidate = None
    return {
        "id": row["id"],
        "path_key": row["path_key"],
        "failure_candidate": candidate if isinstance(candidate, dict) else None,
        "last_processed_decision_id": row["last_processed_decision_id"],
        "last_successful_failover_at": row["last_successful_failover_at"],
        "failover_path_key": row["failover_path_key"],
        "previous_target_id": row["previous_target_id"],
        "selected_target_id": row["selected_target_id"],
        "cooldown_until": row["cooldown_until"],
        "updated_at": row["updated_at"],
        "present": True,
    }


def build_rules_state_projection(*, snapshot: StateSnapshot | None = None) -> dict[str, Any]:
    state = snapshot.rules_state() if snapshot else get_rules_state()
    metadata = snapshot.rules_metadata() if snapshot else list_rules_metadata()
    paths = {
        key: value
        for key, value in state.items()
        if key.endswith("_path") and isinstance(value, str) and value
    }
    missing = [key for key, value in paths.items() if not Path(value).exists()]
    error_code = state.get("error_code")
    execution = StateExecutionDTO(
        state=_execution_state(state.get("status"), error_code=error_code),
        legacy_apply_state=state.get("status"),
        job_id=state.get("last_apply_job_id") or state.get("last_update_job_id"),
        error_code=error_code,
        error_message=state.get("error_message"),
        updated_at=state.get("updated_at"),
    )
    observation_state = "running" if state.get("status") in {"clean", "success", "idle"} and not missing else "missing" if missing else "unknown"
    observation = StateObservationDTO(
        state=observation_state,
        source="database+artifact_paths",
        observed_at=state.get("updated_at"),
        evidence={"missing_paths": missing, "metadata_count": len(metadata)},
    )
    if error_code:
        reconcile = StateReconcileDTO(state="runtime_drift", reason_code=error_code)
    elif missing:
        reconcile = StateReconcileDTO(state="observation_stale", reason_code="RULES_ARTIFACTS_MISSING")
    elif state.get("status") in {"clean", "success", "idle"}:
        reconcile = StateReconcileDTO(state="in_sync")
    else:
        reconcile = StateReconcileDTO(state="intent_newer_than_runtime")
    item = EntityStateProjectionDTO(
        entity={"type": "rules", "id": "rules", "role": "routing_rules", "label": "Routing rules"},
        intent=StateIntentDTO(
            state="configured" if state.get("status") != "not_configured" else "not_configured",
            mode=state.get("selective_default"),
            source="database+artifacts",
            updated_at=state.get("updated_at"),
        ),
        execution=execution,
        observation=observation,
        reconcile=reconcile,
        projection=_basic_projection(execution=execution, observation=observation, reconcile=reconcile),
        legacy={"raw": {"state": state, "metadata": metadata}},
    )
    return {"rules": _dump(item)}


def build_xray_state_projection(*, snapshot: StateSnapshot | None = None) -> dict[str, Any]:
    module = snapshot.module("xray") if snapshot else next((item for item in fetch_modules() if item.get("module_name") == "xray"), {})
    bindings = snapshot.xray_bindings() if snapshot else _load_xray_bindings_state()
    all_subjects = snapshot.active_subjects() if snapshot else list_subjects(include_deleted=False, limit=1000)
    from fwrouter_api.services.xray_runtime_state import xray_runtime_not_configured

    if xray_runtime_not_configured(
        module=module or None,
        subjects=all_subjects,
        bindings=bindings,
        adapter=xray_adapter_module.DEFAULT_XRAY_ADAPTER,
    ):
        item = EntityStateProjectionDTO(
            entity={"type": "xray", "id": "xray", "role": "explicit_client_runtime", "label": "Xray"},
            identity={"stable_key": "module:xray", "display_name": "Xray"},
            intent=StateIntentDTO(state="not_configured", source="database"),
            execution=StateExecutionDTO(state="idle"),
            observation=StateObservationDTO(state="not_configured", source="configuration"),
            reconcile=StateReconcileDTO(state="not_applicable", reason_code="XRAY_NOT_CONFIGURED"),
            projection=StateProjectionDTO(state="unknown", severity="none"),
            effective={
                "active_clients_count": 0,
                "runtime_bindings_count": 0,
                "applied_bindings_count": 0,
                "stale_bindings_count": 0,
                "pending_apply_count": 0,
                "failed_apply_count": 0,
            },
            reason={"code": "XRAY_NOT_CONFIGURED", "source": "configuration"},
            legacy={"raw": {"module": {}, "bindings": bindings}},
        )
        return {"xray": _dump(item)}

    health = snapshot.xray_health() if snapshot else _safe_health(xray_adapter_module.DEFAULT_XRAY_ADAPTER)
    runtime_enforcement = snapshot.runtime_enforcement() if snapshot else build_runtime_enforcement_state()
    bypass = snapshot.bypass_state() if snapshot else get_core_bypass_state()
    routing = (snapshot.routing_global_state() if snapshot else _read_routing_global_state_readonly()) or _routing_snapshot_readonly()
    xray_subjects = [
        subject
        for subject in all_subjects
        if bool(subject.get("is_active"))
        and str(subject.get("implementation_kind") or "") == "xray"
    ]
    recent_xray_subject_ids = _xray_subject_recent_activity_ids()
    xray_subjects = [
        subject
        for subject in xray_subjects
        if str(subject.get("subject_id") or "") in recent_xray_subject_ids
    ]
    xray_subject_ids = [str(subject["subject_id"]) for subject in xray_subjects]
    server_overrides = snapshot.server_overrides(xray_subject_ids) if snapshot else _read_active_server_overrides_readonly(xray_subject_ids)
    active_xray_subjects = [
        enrich_subject_with_effective_state(
            subject,
            routing=routing,
            user_override=None,
            server_override=server_overrides.get(str(subject["subject_id"])),
            runtime_enforcement=runtime_enforcement,
            bypass_state=bypass,
        )
        for subject in xray_subjects
    ]
    binding_items = bindings.get("bindings") if isinstance(bindings.get("bindings"), list) else []
    client_mode_items = bindings.get("client_modes") if isinstance(bindings.get("client_modes"), list) else []
    binding_subject_ids = {
        str(binding.get("subject_id"))
        for binding in binding_items
        if isinstance(binding, dict) and binding.get("subject_id") is not None
    }
    active_subject_ids = {str(subject.get("subject_id")) for subject in active_xray_subjects}
    applied_binding_subject_ids = {
        str(binding.get("subject_id"))
        for binding in binding_items
        if isinstance(binding, dict) and str(binding.get("status") or "") == "applied"
    }
    applied_binding_subject_ids.update(
        str(item.get("subject_id"))
        for item in client_mode_items
        if isinstance(item, dict)
        and str(item.get("status") or "") == "applied"
        and item.get("subject_id") is not None
    )
    pending_subject_ids = [
        str(subject.get("subject_id"))
        for subject in active_xray_subjects
        if str((((subject.get("effective_state") or {}).get("scoped_runtime") or {}).get("status") or "")).startswith("pending_")
    ]
    failed_binding_ids = [
        str(binding.get("subject_id"))
        for binding in binding_items
        if isinstance(binding, dict) and str(binding.get("status") or "") == "failed"
    ]
    stale_binding_ids = sorted(binding_subject_ids - active_subject_ids)
    missing_binding_ids = sorted(active_subject_ids - applied_binding_subject_ids)
    active_bound_count = len(active_subject_ids & applied_binding_subject_ids)
    execution = StateExecutionDTO(
        state=_execution_state(module.get("apply_state"), error_code=module.get("error_code")),
        legacy_apply_state=module.get("apply_state"),
        error_code=module.get("error_code") or bindings.get("error_code"),
        error_message=module.get("error_message") or health.get("message"),
        updated_at=module.get("updated_at"),
        details={
            "pending_subject_ids": pending_subject_ids,
            "failed_binding_ids": failed_binding_ids,
            "applied_mode_subject_ids": sorted(
                str(item.get("subject_id")) for item in client_mode_items
                if isinstance(item, dict) and str(item.get("status") or "") == "applied" and item.get("subject_id") is not None
            ),
        },
    )
    runtime_state = str(health.get("runtime_state") or "unknown")
    observed_at = health.get("checked_at") or bindings.get("generated_at") or module.get("updated_at")
    staleness = compute_staleness(observed_at)
    observation = StateObservationDTO(
        state=runtime_state,
        source="xray_adapter+xray_bindings",
        observed_at=observed_at,
        stale_after=staleness["stale_after"],
        stale=bool(staleness["stale"]),
        evidence={
            "bindings_count": bindings.get("bindings_count", 0),
            "applied_count": bindings.get("applied_count", 0),
            "active_clients_count": len(active_xray_subjects),
            "active_bound_count": active_bound_count,
            "missing_binding_ids": missing_binding_ids,
            "stale_binding_ids": stale_binding_ids,
            "pending_subject_ids": pending_subject_ids,
            "failed_binding_ids": failed_binding_ids,
            "health": health,
        },
    )
    if execution.error_code:
        reconcile = StateReconcileDTO(state="runtime_drift", reason_code=execution.error_code)
    elif runtime_state == "running" and not missing_binding_ids and not failed_binding_ids:
        reconcile = StateReconcileDTO(state="in_sync")
    elif runtime_state == "failed":
        reconcile = StateReconcileDTO(state="runtime_drift", reason_code="XRAY_RUNTIME_FAILED")
    elif missing_binding_ids:
        reconcile = StateReconcileDTO(
            state="intent_newer_than_runtime",
            reason_code="XRAY_ACTIVE_CLIENT_BINDING_MISSING",
            details={"missing_binding_ids": missing_binding_ids},
        )
    else:
        reconcile = StateReconcileDTO(state="observation_stale", reason_code="XRAY_RUNTIME_NOT_CONFIRMED")
    item = EntityStateProjectionDTO(
        entity={"type": "xray", "id": "xray", "role": "explicit_client_runtime", "label": "Xray"},
        identity={"stable_key": "module:xray", "display_name": "Xray"},
        intent=StateIntentDTO(
            state=str(module.get("desired_state") or "disabled"),
            source="database",
            updated_at=module.get("updated_at"),
            details={"active_clients_count": len(active_xray_subjects), "forced_vpn": True},
        ),
        execution=execution,
        observation=observation,
        reconcile=reconcile,
        projection=_basic_projection(execution=execution, observation=observation, reconcile=reconcile),
        effective={
            "active_clients_count": len(active_xray_subjects),
            "runtime_bindings_count": len(binding_subject_ids),
            "applied_bindings_count": len(applied_binding_subject_ids),
            "stale_bindings_count": len(stale_binding_ids),
            "pending_apply_count": len(pending_subject_ids),
            "failed_apply_count": len(failed_binding_ids),
        },
        reason={"code": reconcile.reason_code, "source": observation.source},
        legacy={"raw": {"module": module, "bindings": bindings}},
    )
    return {"xray": _dump(item)}


def build_vpn_state_projection(*, snapshot: StateSnapshot | None = None) -> dict[str, Any]:
    vpn_snapshot = snapshot or StateSnapshot()
    module = snapshot.module("vpn") if snapshot else next((item for item in fetch_modules() if item.get("module_name") == "vpn"), {})
    routing_source = snapshot.routing_global_state() if snapshot else _read_routing_global_state_readonly()
    routing = routing_source or _routing_snapshot_readonly()
    vpn_not_configured = (
        snapshot.vpn_not_configured()
        if snapshot
        else not module and vpn_runtime_not_configured(routing_source)
    )
    health = (
        vpn_snapshot.mihomo_health()
    )
    runtime_state = str(health.get("runtime_state") or "unknown")
    selected_server_id = routing.get("desired_fixed_server_id") or routing.get("active_auto_server_id")
    intended_server_id = (
        routing.get("desired_fixed_server_id")
        if routing.get("server_mode") == "fixed"
        else routing.get("active_auto_server_id")
    )
    active_server_id = health.get("active_server_id")
    active_server_canonical_id = (
        _server_id_for_runtime_target(str(active_server_id))
        if active_server_id
        and health.get("server_id_normalization", "mihomo") == "mihomo"
        else active_server_id
    )
    selected_server = _read_server_runtime_summary_readonly(selected_server_id)
    active_server = _read_server_runtime_summary_readonly(active_server_canonical_id)
    server_health = {
        "selected": selected_server,
        "active": active_server,
        "active_matches_selected": bool(
            active_server_canonical_id
            and selected_server_id
            and active_server_canonical_id == selected_server_id
        ),
    }
    managed_mihomo_selected = health.get("server_id_normalization") == "mihomo"
    module_execution_relevant = managed_mihomo_selected
    execution = StateExecutionDTO(
        state=(
            "not_configured"
            if vpn_not_configured and not module
            else _execution_state(module.get("apply_state"), error_code=module.get("error_code"))
            if module_execution_relevant
            else "unknown"
        ),
        legacy_apply_state=module.get("apply_state") if module_execution_relevant else None,
        error_code=module.get("error_code") if module_execution_relevant else None,
        error_message=(module.get("error_message") if module_execution_relevant else None) or health.get("message"),
        updated_at=module.get("updated_at") if module_execution_relevant else None,
        details={
            "active_server_id": active_server_id,
            "selected_server_id": selected_server_id,
            "server_mode": routing.get("server_mode"),
            "fallback_state": {
                "auto_server_id": routing.get("active_auto_server_id"),
                "fixed_server_until": routing.get("fixed_server_until"),
            },
        },
    )
    observation = StateObservationDTO(
        state=runtime_state,
        source=str(health.get("source") or ("configuration" if vpn_not_configured else "vpn_adapter")),
        observed_at=(None if vpn_not_configured else health.get("checked_at")),
        evidence={"health": health, "routing": routing, "server_health": server_health},
    )
    routing_mode = str(routing.get("desired_mode") or "direct")
    if vpn_not_configured:
        reconcile = StateReconcileDTO(state="not_applicable", reason_code="VPN_NOT_CONFIGURED")
    elif (
        snapshot.vpn_policy_requires_runtime()
        if snapshot
        else vpn_policy_requires_runtime(routing_source)
    ) and runtime_state != "running":
        reconcile = StateReconcileDTO(state="runtime_drift", reason_code="VPN_ADAPTER_UNAVAILABLE")
    elif (
        runtime_state == "running"
        and selected_server_id
        and not active_server_id
        and health.get("server_id_normalization") is None
    ):
        reconcile = StateReconcileDTO(state="unknown", reason_code="RUNTIME_SELECTOR_UNVERIFIED")
    elif (
        runtime_state == "running"
        and selected_server_id
        and active_server_id
        and health.get("server_id_normalization") is None
        and active_server_id != selected_server_id
    ):
        reconcile = StateReconcileDTO(state="runtime_drift", reason_code="VPN_SELECTED_SERVER_MISMATCH")
    elif runtime_state == "running":
        reconcile = StateReconcileDTO(state="in_sync")
    else:
        reconcile = StateReconcileDTO(state="not_applicable")
    item = EntityStateProjectionDTO(
        entity={"type": "vpn", "id": "vpn", "role": "vpn_dataplane", "label": "VPN dataplane"},
        identity={"stable_key": "module:vpn", "display_name": "VPN dataplane"},
        intent=StateIntentDTO(
            state=("not_configured" if vpn_not_configured and not module else str(module.get("desired_state") or "disabled")),
            mode=(None if vpn_not_configured and routing_source is None else routing_mode),
            target_id=intended_server_id,
            source="configuration" if vpn_not_configured and not module and routing_source is None else "database",
            updated_at=module.get("updated_at"),
            details={
                "selected_server_id": intended_server_id,
                "server_mode": None if vpn_not_configured and routing_source is None else routing.get("server_mode"),
                "policy_owner": "fwrouter",
                "adapter_role": "egress_adapter",
            },
        ),
        execution=execution,
        observation=observation,
        reconcile=reconcile,
        projection=(
            StateProjectionDTO(state="unknown", severity="none", message_key="state.unknown")
            if vpn_not_configured
            else _basic_projection(execution=execution, observation=observation, reconcile=reconcile)
        ),
        effective={
            "adapter_state": runtime_state,
            "active_server_id": active_server_id,
            "selected_server_id": selected_server_id,
            "server_health": server_health,
            "fallback_state": execution.details["fallback_state"],
        },
        reason={"code": reconcile.reason_code, "source": observation.source},
        legacy={"raw": {"module": module, "routing": routing_source if vpn_not_configured else routing}},
    )
    return {"vpn": _dump(item)}


def _summary(items: list[dict[str, Any]]) -> dict[str, Any]:
    counts: dict[str, int] = {}
    reconcile_counts: dict[str, int] = {}
    for item in items:
        state = str(((item.get("projection") or {}).get("state")) or "unknown")
        counts[state] = counts.get(state, 0) + 1
        reconcile_state = str(((item.get("reconcile") or {}).get("state")) or "unknown")
        reconcile_counts[reconcile_state] = reconcile_counts.get(reconcile_state, 0) + 1
    return {
        "total_count": len(items),
        "projection_counts": counts,
        "reconcile_counts": reconcile_counts,
        "healthy_count": counts.get("healthy", 0),
        "warning_count": counts.get("warning", 0),
        "degraded_count": counts.get("degraded", 0),
        "failed_count": counts.get("failed", 0),
        "error_count": counts.get("failed", 0),
        "inactive_count": counts.get("inactive", 0),
        "disabled_count": counts.get("disabled", 0),
        "unknown_count": counts.get("unknown", 0),
        "drift_count": reconcile_counts.get("runtime_drift", 0),
    }


def _read_db_table_counts() -> dict[str, int]:
    with db_session() as connection:
        rows = connection.execute(
            """
            SELECT name
            FROM sqlite_master
            WHERE type = 'table'
              AND name NOT LIKE 'sqlite_%'
            ORDER BY name
            """
        ).fetchall()
        result: dict[str, int] = {}
        for row in rows:
            table = str(row["name"])
            count_row = connection.execute(f"SELECT COUNT(*) AS count FROM {table}").fetchone()
            result[table] = int(count_row["count"] if count_row else 0)
    return result


def build_system_state_projection(*, snapshot: StateSnapshot | None = None) -> dict[str, Any]:
    snapshot = snapshot or StateSnapshot()
    modules = snapshot.projection("modules", lambda snap: build_module_state_projection(snapshot=snap))
    subjects = snapshot.projection("subjects", lambda snap: build_subject_state_projection(snapshot=snap))
    routing = snapshot.projection("routing", lambda snap: build_routing_state_projection(snapshot=snap))
    watchdog = snapshot.projection("watchdog", lambda snap: build_watchdog_state_projection(snapshot=snap))
    rules = snapshot.projection("rules", lambda snap: build_rules_state_projection(snapshot=snap))
    xray = snapshot.projection("xray", lambda snap: build_xray_state_projection(snapshot=snap))
    vpn = snapshot.projection("vpn", lambda snap: build_vpn_state_projection(snapshot=snap))
    items = [
        *modules["items"],
        *subjects["items"],
        routing["routing"],
        watchdog["watchdog"],
        rules["rules"],
        xray["xray"],
        vpn["vpn"],
    ]
    summary = _summary(items)
    if not summary["drift_count"] and (subjects.get("summary") or {}).get("drift_count") is None:
        summary["drift_count"] = None
    return {
        "summary": summary,
        "modules": modules,
        "subjects": subjects,
        "routing": routing["routing"],
        "watchdog": watchdog["watchdog"],
        "rules": rules["rules"],
        "xray": xray["xray"],
        "vpn": vpn["vpn"],
        "diagnostics": {
            "db_table_counts": _read_db_table_counts(),
            "contract": "read_only_state_projection_v1",
        },
    }
