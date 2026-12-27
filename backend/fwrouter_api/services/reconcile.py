from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable
from datetime import UTC, datetime, timedelta
import inspect
import json
from typing import Any, Literal

from pydantic import BaseModel, Field

from fwrouter_api.adapters import xray as xray_adapter_module
from fwrouter_api.db.connection import db_session
from fwrouter_api.services.dataplane_status import (
    build_runtime_enforcement_state,
    read_live_dataplane_payload,
)
from fwrouter_api.services.modules import fetch_modules
from fwrouter_api.services.server_ping import _server_id_for_runtime_target
from fwrouter_api.services.state_projection import (
    build_module_state_projection,
    build_routing_state_projection,
    build_subject_state_projection,
    build_vpn_state_projection,
    build_watchdog_state_projection,
    build_xray_state_projection,
    subject_projection_covers,
)
from fwrouter_api.services.state_snapshot import StateSnapshot
from fwrouter_api.services.xray_runtime_state import (
    _load_xray_bindings_state, xray_ownership_released, xray_runtime_not_configured,
)
from fwrouter_api.services.runtime_adapters import (
    vpn_policy_requires_runtime,
    vpn_runtime_not_configured,
)
from fwrouter_api.services.subject_server_override_codec import project_row


ReconcileState = Literal["in_sync", "drift", "stale", "failed", "unknown"]
ACTIVE_OBSERVED_STATES = {"active", "running", "paused"}
ACTIVE_INTENT_MODES = {"enabled", "vpn", "selective", "forced_vpn"}
STALE_AFTER_SECONDS = 300


class ReconcileResult(BaseModel):
    entity_type: str
    entity_id: str
    intent_state: dict[str, Any] = Field(default_factory=dict)
    execution_state: dict[str, Any] = Field(default_factory=dict)
    observed_state: dict[str, Any] = Field(default_factory=dict)
    projection_state: dict[str, Any] = Field(default_factory=dict)
    reconcile_state: ReconcileState
    reason: str | None = None
    details: dict[str, Any] = Field(default_factory=dict)


class ReconcileResponse(BaseModel):
    entities: list[ReconcileResult]
    summary: dict[str, int]


class Reconciler(ABC):
    @abstractmethod
    def check(self, entity: Any = None) -> ReconcileResult:
        raise NotImplementedError


def _json_loads(value: Any) -> Any:
    if not value:
        return None
    try:
        return json.loads(str(value))
    except json.JSONDecodeError:
        return None


def _safe_health(adapter: Any) -> dict[str, Any]:
    try:
        health = adapter.health()
    except Exception as exc:
        return {
            "runtime_state": "failed",
            "message": str(exc),
            "error_code": "RUNTIME_HEALTH_PROBE_FAILED",
            "details": {},
        }
    runtime_state = getattr(health, "runtime_state", "unknown")
    return {
        "runtime_state": str(getattr(runtime_state, "value", runtime_state)),
        "active_server_id": getattr(health, "active_server_id", None),
        "message": getattr(health, "message", None),
        "details": (
            getattr(health, "details", {})
            if isinstance(getattr(health, "details", {}), dict)
            else {}
        ),
    }


def _parse_timestamp(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    for parser in (datetime.fromisoformat,):
        try:
            parsed = parser(text)
            break
        except ValueError:
            parsed = None
    if parsed is None:
        try:
            parsed = datetime.strptime(text, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _is_stale(value: Any, *, stale_after_seconds: int = STALE_AFTER_SECONDS) -> bool:
    observed = _parse_timestamp(value)
    if observed is None:
        return False
    return datetime.now(UTC) > observed + timedelta(seconds=stale_after_seconds)


def _summarize(results: Iterable[ReconcileResult]) -> dict[str, int]:
    summary = {"healthy": 0, "drift": 0, "stale": 0, "failed": 0}
    for result in results:
        if result.reconcile_state == "in_sync":
            summary["healthy"] += 1
        elif result.reconcile_state == "drift":
            summary["drift"] += 1
        elif result.reconcile_state == "stale":
            summary["stale"] += 1
        elif result.reconcile_state == "failed":
            summary["failed"] += 1
    return summary


def _state_from_projection(
    reconcile_state: str | None,
    projection_state: str | None = None,
) -> ReconcileState:
    if reconcile_state == "in_sync":
        return "in_sync"
    if reconcile_state in {"runtime_drift", "legacy_ambiguous"}:
        return "drift"
    if reconcile_state in {"observation_stale", "intent_newer_than_runtime"}:
        return "stale"
    if projection_state == "failed":
        return "failed"
    if reconcile_state in {"not_applicable"}:
        return "in_sync"
    return "unknown"


def _read_routing_state() -> dict[str, Any] | None:
    with db_session() as connection:
        row = connection.execute(
            """
            SELECT id, desired_mode, applied_mode, selective_default, server_mode,
                   desired_fixed_server_id, applied_fixed_server_id, fixed_server_until,
                   active_auto_server_id, apply_state, error_code, error_message, updated_at
            FROM routing_global_state
            WHERE id = 1
            """
        ).fetchone()
    return dict(row) if row is not None else None


def _read_active_subjects() -> list[dict[str, Any]]:
    with db_session() as connection:
        rows = connection.execute(
            """
            SELECT subject_id, subject_type, subject_role, implementation_kind, stable_key,
                   display_name, alias, desired_mode, applied_mode, apply_state,
                   runtime_state, is_active, is_deleted, last_seen_at, last_traffic_at,
                   metadata_json, updated_at
            FROM subjects
            WHERE is_deleted = 0
            ORDER BY subject_id
            """
        ).fetchall()
    return [dict(row) for row in rows]


def _read_subject_server_overrides(subject_ids: list[str]) -> dict[str, dict[str, Any]]:
    if not subject_ids:
        return {}
    placeholders = ", ".join("?" for _ in subject_ids)
    with db_session() as connection:
        rows = connection.execute(
            f"""
            SELECT subject_id, selected_server_id, selected_target_kind, selected_until, apply_state,
                   error_code, error_message, updated_at
            FROM subject_server_overrides
            WHERE subject_id IN ({placeholders})
            """,
            tuple(subject_ids),
        ).fetchall()
    return {
        str(row["subject_id"]): project_row(row)
        for row in rows
        if project_row(row) is not None
    }


def _read_watchdog_state() -> dict[str, Any] | None:
    with db_session() as connection:
        row = connection.execute(
            """
            SELECT id, path_key, failure_candidate_json, last_processed_decision_id,
                   last_successful_failover_at, failover_path_key, previous_target_id,
                   selected_target_id, cooldown_until, updated_at
            FROM watchdog_state
            WHERE id = 1
            """
        ).fetchone()
    if row is None:
        return None
    state = dict(row)
    state["failure_candidate"] = _json_loads(state.pop("failure_candidate_json", None))
    return state


class ModuleReconciler(Reconciler):
    def __init__(
        self,
        *,
        projection_loader: Callable[[], dict[str, Any]] = build_module_state_projection,
        projection_index: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        self._projection_loader = projection_loader
        self._projection_index = projection_index

    def check(self, entity: Any = None) -> ReconcileResult:
        module = dict(entity or {})
        module_id = str(module.get("module_name") or "unknown")
        projections = self._projection_index
        if projections is None:
            projections = {
                str(item.get("entity", {}).get("id")): item
                for item in self._projection_loader().get("items", [])
                if isinstance(item, dict)
            }
        projection = projections.get(module_id, {})
        projection_reconcile = (projection.get("reconcile") or {}).get("state")
        projection_reconcile_reason = (projection.get("reconcile") or {}).get("reason_code")
        projection_state = (projection.get("projection") or {}).get("state")
        desired = str(module.get("desired_state") or "disabled")
        runtime = str(module.get("runtime_state") or "not_configured")
        apply_state = str(module.get("apply_state") or "clean")
        error_code = module.get("error_code")
        state = _state_from_projection(projection_reconcile, projection_state)
        reason = projection_reconcile_reason or (projection.get("reason") or {}).get("code")
        if error_code or apply_state == "failed" or runtime == "failed":
            state = "failed"
            reason = str(error_code or "MODULE_FAILED")
        elif desired == "enabled" and runtime not in ACTIVE_OBSERVED_STATES and state == "in_sync":
            state = "drift"
            reason = "module_runtime_missing"
        return ReconcileResult(
            entity_type="module",
            entity_id=module_id,
            intent_state={"source": "database.modules", "desired_state": desired},
            execution_state={"source": "database.modules", "apply_state": apply_state},
            observed_state={"source": "runtime_probe+database.modules", "runtime_state": runtime},
            projection_state=projection,
            reconcile_state=state,
            reason=reason,
            details={"lifecycle_mode": module.get("lifecycle_mode")},
        )


class SubjectReconciler(Reconciler):
    def __init__(
        self,
        *,
        projection_loader: Callable[..., dict[str, Any]] = build_subject_state_projection,
        projection_index: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        self._projection_loader = projection_loader
        self._projection_index = projection_index

    def check(self, entity: Any = None) -> ReconcileResult:
        subject = dict(entity or {})
        subject_id = str(subject.get("subject_id") or "unknown")
        projection = (
            (self._projection_index or {}).get(subject_id)
            if self._projection_index is not None
            else self._projection_loader(subject_id=subject_id, include_deleted=False).get("subject")
        ) or {}
        projection_reconcile = (projection.get("reconcile") or {}).get("state")
        projection_reconcile_reason = (projection.get("reconcile") or {}).get("reason_code")
        projection_state = (projection.get("projection") or {}).get("state")
        projection_observation = projection.get("observation") if isinstance(projection.get("observation"), dict) else {}
        observation_source = str(projection_observation.get("source") or "").strip()
        external_observation = observation_source.startswith("external_source_observation")
        desired_mode = str(subject.get("desired_mode") or "global")
        runtime_state = str(subject.get("runtime_state") or "not_configured")
        apply_state = str(subject.get("apply_state") or "clean")
        is_active = bool(subject.get("is_active"))
        state = _state_from_projection(projection_reconcile, projection_state)
        reason = projection_reconcile_reason or (projection.get("reason") or {}).get("code")
        if projection_reconcile == "legacy_ambiguous":
            state = "unknown"
        if apply_state == "failed" or runtime_state == "failed":
            state = "failed"
            reason = "subject_failed"
        elif projection_reconcile == "failed" or projection_state == "failed":
            state = "failed"
        elif (
            not external_observation
            and projection_reconcile_reason != "EXTERNAL_SOURCE_OBSERVATION_UNCONFIRMED"
            and state in {"in_sync", "unknown"}
            and is_active
        ):
            observed_state = str(projection_observation.get("state") or "")
            observed_at = _parse_timestamp(projection_observation.get("observed_at"))
            stale_after = _parse_timestamp(projection_observation.get("stale_after"))
            now = datetime.now(UTC)
            stale = projection_observation.get("stale") is True or (
                now > stale_after if stale_after is not None
                else observed_at is not None and now - observed_at > timedelta(seconds=STALE_AFTER_SECONDS)
            )
            negative_states = {"missing", "not_configured", "offline", "inactive", "stopped", "exited", "disabled"}
            # An inventory row's updated_at is not a runtime observation.
            has_runtime_stamp = (
                observed_at is not None and observed_at <= now
                and (
                    observation_source not in {"database", "database+scoped_runtime"}
                    or _parse_timestamp(subject.get("last_seen_at")) == observed_at
                )
            )
            if observation_source and has_runtime_stamp and stale:
                state = "stale"
                reason = "observation_stale"
            elif desired_mode in ACTIVE_INTENT_MODES and (
                observed_state in negative_states
                or (runtime_state in negative_states and observed_state not in ACTIVE_OBSERVED_STATES)
            ):
                if (
                    observation_source and has_runtime_stamp
                    and observed_state in negative_states
                    and projection_observation.get("stale") is False
                ):
                    state = "drift"
                    reason = "runtime_missing"
                else:
                    state = "unknown"
                    reason = reason or "RUNTIME_NOT_CONFIRMED"
        return ReconcileResult(
            entity_type="subject",
            entity_id=subject_id,
            intent_state={
                "source": "database.subjects",
                "desired_mode": desired_mode,
                "is_active": is_active,
            },
            execution_state={
                "source": "database.subjects",
                "apply_state": apply_state,
                "applied_mode": subject.get("applied_mode"),
            },
            observed_state={
                "source": projection_observation.get("source") or "database.subjects+runtime_activity",
                "runtime_state": projection_observation.get("state") or ("unknown" if external_observation else runtime_state),
                "last_seen_at": projection_observation.get("observed_at") or (
                    None if external_observation else subject.get("last_seen_at")
                ),
            },
            projection_state=projection,
            reconcile_state=state,
            reason=reason,
            details={"implementation_kind": subject.get("implementation_kind")},
        )


class XrayReconciler(Reconciler):
    def __init__(
        self,
        *,
        bindings_loader: Callable[[], dict[str, Any]] = _load_xray_bindings_state,
        projection_loader: Callable[[], dict[str, Any]] = build_xray_state_projection,
        health_loader: Callable[[], dict[str, Any]] | None = None,
        snapshot: StateSnapshot | None = None,
        projection: dict[str, Any] | None = None,
    ) -> None:
        self._bindings_loader = bindings_loader
        self._projection_loader = projection_loader
        self._health_loader = health_loader or (
            lambda: _safe_health(xray_adapter_module.DEFAULT_XRAY_ADAPTER)
        )
        self._snapshot = snapshot
        self._projection = projection

    def check(self, entity: Any = None) -> ReconcileResult:
        all_subjects = self._snapshot.active_subjects() if self._snapshot else _read_active_subjects()
        module = (
            self._snapshot.module("xray")
            if self._snapshot
            else next((item for item in fetch_modules() if item.get("module_name") == "xray"), {})
        )
        bindings = self._snapshot.xray_bindings() if self._snapshot else self._bindings_loader()
        if not module and xray_runtime_not_configured(
            module=module or None,
            subjects=all_subjects,
            bindings=bindings,
        ):
            return ReconcileResult(
                entity_type="xray",
                entity_id="xray",
                intent_state={"source": "database", "state": "not_configured"},
                execution_state={"source": "database", "state": "not_configured"},
                observed_state={"source": "configuration", "runtime_state": "not_configured"},
                projection_state=self._projection or {"state": "unknown", "severity": "none"},
                reconcile_state="unknown",
                reason="not_configured",
            )
        subjects = [
            subject
            for subject in all_subjects
            if bool(subject.get("is_active"))
            and str(subject.get("implementation_kind") or "") == "xray"
        ]
        subject_ids = [str(subject["subject_id"]) for subject in subjects]
        overrides = self._snapshot.server_overrides(subject_ids) if self._snapshot else _read_subject_server_overrides(subject_ids)
        binding_items = (
            bindings.get("bindings")
            if isinstance(bindings.get("bindings"), list)
            else []
        )
        client_mode_items = (
            bindings.get("client_modes")
            if isinstance(bindings.get("client_modes"), list)
            else []
        )
        applied_subject_ids = {
            str(binding.get("subject_id"))
            for binding in binding_items
            if isinstance(binding, dict) and str(binding.get("status") or "") == "applied"
        }
        applied_subject_ids.update(
            str(item.get("subject_id"))
            for item in client_mode_items
            if isinstance(item, dict)
            and str(item.get("status") or "") == "applied"
            and item.get("subject_id") is not None
        )
        binding_subject_ids = {
            str(binding.get("subject_id"))
            for binding in binding_items
            if isinstance(binding, dict) and binding.get("subject_id") is not None
        }
        pending_subject_ids = sorted(
            subject_id
            for subject_id, override in overrides.items()
            if str(override.get("apply_state") or "") in {"pending", "applying"}
        )
        missing_subject_ids = sorted(set(subject_ids) - applied_subject_ids)
        stale_subject_ids = sorted(binding_subject_ids - set(subject_ids))
        health = self._snapshot.xray_health() if self._snapshot else self._health_loader()
        runtime_state = str(health.get("runtime_state") or "unknown")
        projection = self._projection or self._projection_loader().get("xray") or {}
        if bindings.get("error_code"):
            state: ReconcileState = "failed"
            reason = str(bindings.get("error_code"))
        elif runtime_state == "failed":
            state = "failed"
            reason = "runtime_unavailable"
        elif xray_ownership_released(module):
            state = "unknown"
            reason = "xray_not_managed"
        elif missing_subject_ids:
            state = "drift"
            reason = "binding_missing"
        elif stale_subject_ids:
            state = "stale"
            reason = "stale_binding"
        elif pending_subject_ids and set(pending_subject_ids).issubset(applied_subject_ids):
            state = "in_sync"
            reason = "runtime_confirmed"
        else:
            state = "in_sync"
            reason = None
        return ReconcileResult(
            entity_type="xray",
            entity_id="xray",
            intent_state={"source": "database.subjects", "active_subject_ids": subject_ids},
            execution_state={
                "source": "database.subject_server_overrides",
                "pending_subject_ids": pending_subject_ids,
            },
            observed_state={
                "source": "fwrouter-bindings.json+xray_adapter",
                "applied_subject_ids": sorted(applied_subject_ids),
                "runtime_state": runtime_state,
            },
            projection_state=projection,
            reconcile_state=state,
            reason=reason,
            details={
                "missing_subject_ids": missing_subject_ids,
                "stale_subject_ids": stale_subject_ids,
            },
        )


class RoutingReconciler(Reconciler):
    def __init__(
        self,
        *,
        runtime_loader: Callable[[], dict[str, Any]] = build_runtime_enforcement_state,
        live_payload_loader: Callable[[], dict[str, Any] | None] = read_live_dataplane_payload,
        projection_loader: Callable[[], dict[str, Any]] = build_routing_state_projection,
        snapshot: StateSnapshot | None = None,
        projection: dict[str, Any] | None = None,
    ) -> None:
        self._runtime_loader = runtime_loader
        self._live_payload_loader = live_payload_loader
        self._projection_loader = projection_loader
        self._snapshot = snapshot
        self._projection = projection

    def check(self, entity: Any = None) -> ReconcileResult:
        routing = (self._snapshot.routing_global_state() if self._snapshot else _read_routing_state()) or {}
        live_payload = self._snapshot.live_dataplane_payload() if self._snapshot else self._live_payload_loader()
        runtime = self._snapshot.runtime_enforcement() if self._snapshot else self._runtime_loader()
        projection = self._projection or self._projection_loader().get("routing") or {}
        desired_mode = str(routing.get("desired_mode") or "direct")
        apply_state = str(routing.get("apply_state") or "unknown")
        if (
            routing.get("error_code")
            or apply_state == "failed"
            or (isinstance(live_payload, dict) and live_payload.get("ok") is False)
        ):
            state: ReconcileState = "failed"
            reason = str(
                routing.get("error_code")
                or (live_payload or {}).get("error_code")
                or "routing_probe_failed"
            )
        elif not routing:
            state = "unknown"
            reason = "routing_state_missing"
        elif not bool(runtime.get("traffic_enforcement_guaranteed")):
            state = "drift"
            reason = "dataplane_not_enforced"
        elif not bool(runtime.get("active_mode_matches_intent")):
            state = "drift"
            reason = "mode_mismatch"
        elif apply_state in {"pending", "applying"}:
            state = "stale"
            reason = "execution_pending"
        else:
            state = "in_sync"
            reason = None
        return ReconcileResult(
            entity_type="routing",
            entity_id="global",
            intent_state={
                "source": "database.routing_global_state",
                "desired_mode": desired_mode,
                "selective_default": routing.get("selective_default"),
            },
            execution_state={
                "source": "database.routing_global_state",
                "apply_state": apply_state,
                "applied_mode": routing.get("applied_mode"),
            },
            observed_state={
                "source": "dataplane observation",
                "live_global_mode": runtime.get("live_global_mode"),
                "traffic_enforcement_guaranteed": runtime.get(
                    "traffic_enforcement_guaranteed"
                ),
            },
            projection_state=projection,
            reconcile_state=state,
            reason=reason,
            details={"enforcement_level": runtime.get("enforcement_level")},
        )


class VpnReconciler(Reconciler):
    def __init__(
        self,
        *,
        health_loader: Callable[[], dict[str, Any]] | None = None,
        projection_loader: Callable[[], dict[str, Any]] = build_vpn_state_projection,
        snapshot: StateSnapshot | None = None,
        projection: dict[str, Any] | None = None,
    ) -> None:
        self._health_loader = health_loader
        self._projection_loader = projection_loader
        self._snapshot = snapshot
        self._projection = projection

    def check(self, entity: Any = None) -> ReconcileResult:
        module = self._snapshot.module("vpn") if self._snapshot else next((item for item in fetch_modules() if item.get("module_name") == "vpn"), {})
        routing_source = self._snapshot.routing_global_state() if self._snapshot else _read_routing_state()
        routing = routing_source or {}
        vpn_not_configured = (
            self._snapshot.vpn_not_configured()
            if self._snapshot
            else not module and vpn_runtime_not_configured(routing_source)
        )
        if vpn_not_configured:
            return ReconcileResult(
                entity_type="vpn",
                entity_id="vpn",
                intent_state={
                    "source": "configuration" if routing_source is None else "database.routing_global_state",
                    "desired_mode": routing_source.get("desired_mode") if routing_source else None,
                },
                execution_state={"source": "configuration", "apply_state": "not_configured"},
                observed_state={"source": "configuration", "runtime_state": "not_configured"},
                projection_state={"state": "unknown", "severity": "none"},
                reconcile_state="unknown",
                reason="not_configured",
            )
        health = (
            self._snapshot.mihomo_health()
            if self._snapshot
            else StateSnapshot().mihomo_health()
            if self._health_loader is None
            else self._health_loader()
        )
        projection = self._projection or self._projection_loader().get("vpn") or {}
        desired_mode = str(routing.get("desired_mode") or "direct")
        runtime_state = str(health.get("runtime_state") or "unknown")
        selected_server_id = routing.get("desired_fixed_server_id") or routing.get(
            "active_auto_server_id"
        )
        active_server_target = health.get("active_server_id")
        active_server_id = (
            _server_id_for_runtime_target(str(active_server_target))
            if active_server_target and health.get("server_id_normalization", "mihomo") == "mihomo"
            else str(active_server_target)
            if active_server_target
            else None
        )
        module_failure = health.get("server_id_normalization", "mihomo") == "mihomo" and (
            module.get("error_code") or module.get("apply_state") == "failed"
        )
        if module_failure or runtime_state == "failed":
            state: ReconcileState = "failed"
            reason = str(
                module.get("error_code")
                or health.get("error_code")
                or "vpn_runtime_failed"
            )
        elif runtime_state in {"unknown", "not_configured", ""}:
            state = "unknown"
            reason = "runtime_unverified"
        elif (
            self._snapshot.vpn_policy_requires_runtime()
            if self._snapshot
            else vpn_policy_requires_runtime(routing_source)
        ) and runtime_state != "running":
            state = "drift"
            reason = "adapter_unavailable"
        elif (
            runtime_state == "running"
            and selected_server_id
            and not active_server_id
            and health.get("server_id_normalization") is None
        ):
            state = "unknown"
            reason = "runtime_selector_unverified"
        elif selected_server_id and active_server_id and selected_server_id != active_server_id:
            state = "drift"
            reason = "selected_server_mismatch"
        else:
            state = "in_sync"
            reason = None
        return ReconcileResult(
            entity_type="vpn",
            entity_id="vpn",
            intent_state={
                "source": "database.routing_global_state",
                "desired_mode": desired_mode,
                "selected_server_id": selected_server_id,
            },
            execution_state={
                "source": "database.modules",
                "apply_state": module.get("apply_state"),
                "module_runtime_state": module.get("runtime_state"),
            },
            observed_state={
                "source": str(health.get("source") or "vpn adapter health"),
                "runtime_state": runtime_state,
                "active_server_id": active_server_id,
            },
            projection_state=projection,
            reconcile_state=state,
            reason=reason,
            details={"server_mode": routing.get("server_mode")},
        )


class WatchdogReconciler(Reconciler):
    def __init__(
        self,
        *,
        projection_loader: Callable[[], dict[str, Any]] = build_watchdog_state_projection,
        snapshot: StateSnapshot | None = None,
        projection: dict[str, Any] | None = None,
    ) -> None:
        self._projection_loader = projection_loader
        self._snapshot = snapshot
        self._projection = projection

    def check(self, entity: Any = None) -> ReconcileResult:
        module = self._snapshot.module("watchdog") if self._snapshot else next(
            (item for item in fetch_modules() if item.get("module_name") == "watchdog"),
            {},
        )
        runtime = self._snapshot.watchdog_runtime() if self._snapshot else _read_watchdog_state()
        if isinstance(runtime, dict) and runtime.get("present") is False:
            runtime = None
        projection = self._projection or self._projection_loader().get("watchdog") or {}
        desired_state = str(module.get("desired_state") or "disabled")
        apply_state = str(module.get("apply_state") or "unknown")
        module_runtime_state = str(module.get("runtime_state") or "unknown")
        if module.get("error_code") or apply_state == "failed" or module_runtime_state == "failed":
            state: ReconcileState = "failed"
            reason = str(module.get("error_code") or "watchdog_failed")
        elif desired_state == "enabled" and runtime is None:
            state = "stale"
            reason = "last_successful_check_missing"
        elif desired_state == "enabled" and module_runtime_state not in ACTIVE_OBSERVED_STATES:
            state = "drift"
            reason = "module_not_running"
        elif runtime is not None and _is_stale(runtime.get("updated_at")):
            state = "stale"
            reason = "last_check_stale"
        else:
            state = "in_sync"
            reason = None
        return ReconcileResult(
            entity_type="watchdog",
            entity_id="watchdog",
            intent_state={"source": "database.modules", "desired_state": desired_state},
            execution_state={"source": "database.modules", "apply_state": apply_state},
            observed_state={
                "source": "database.watchdog_state",
                "module_runtime_state": module_runtime_state,
                "last_successful_check": (runtime or {}).get("updated_at"),
            },
            projection_state=projection,
            reconcile_state=state,
            reason=reason,
            details={"decision_state": runtime or {}},
        )


def _projection_index(items: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {
        str(item.get("entity", {}).get("id")): item
        for item in items
        if isinstance(item, dict) and isinstance(item.get("entity"), dict)
    }


def _supported_kwargs(loader: Callable[..., dict[str, Any]], kwargs: dict[str, Any]) -> dict[str, Any]:
    try:
        signature = inspect.signature(loader)
    except (TypeError, ValueError):
        return kwargs
    params = signature.parameters
    if any(param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values()):
        return kwargs
    return {key: value for key, value in kwargs.items() if key in params}


def _call_projection_loader(loader: Callable[..., dict[str, Any]], *, snapshot: StateSnapshot, **kwargs: Any) -> dict[str, Any]:
    return loader(**_supported_kwargs(loader, {"snapshot": snapshot, **kwargs}))


def build_reconcile_response(*, snapshot: StateSnapshot | None = None) -> ReconcileResponse:
    snapshot = snapshot or StateSnapshot()
    module_projection = snapshot.projection("modules", lambda snap: _call_projection_loader(build_module_state_projection, snapshot=snap))
    subject_projection = snapshot.projection(
        "subjects",
        lambda snap: _call_projection_loader(build_subject_state_projection, snapshot=snap),
    )
    xray_projection = snapshot.projection("xray", lambda snap: _call_projection_loader(build_xray_state_projection, snapshot=snap))
    routing_projection = snapshot.projection("routing", lambda snap: _call_projection_loader(build_routing_state_projection, snapshot=snap))
    vpn_projection = snapshot.projection("vpn", lambda snap: _call_projection_loader(build_vpn_state_projection, snapshot=snap))
    watchdog_projection = snapshot.projection("watchdog", lambda snap: _call_projection_loader(build_watchdog_state_projection, snapshot=snap))
    results: list[ReconcileResult] = []
    module_reconciler = ModuleReconciler(projection_index=_projection_index(module_projection.get("items", [])))
    if not isinstance(subject_projection, dict):
        subject_projection = {}
    subject_items = subject_projection.get("items")
    subject_reconciler = SubjectReconciler(
        projection_index=_projection_index(subject_items if isinstance(subject_items, list) else []),
    )
    for module in snapshot.modules():
        results.append(module_reconciler.check(module))
    subjects = snapshot.active_subjects()
    for subject in subjects:
        results.append(subject_reconciler.check(subject))
    if not subject_projection_covers(subject_projection, [str(subject["subject_id"]) for subject in subjects]):
        # Keep the integer counters factual, without inventing a drifted device.
        results.append(ReconcileResult(
            entity_type="subject_inventory",
            entity_id="subjects",
            reconcile_state="stale",
            reason="SUBJECT_INVENTORY_INCOMPLETE",
        ))
    for reconciler in (
        XrayReconciler(snapshot=snapshot, projection=xray_projection.get("xray") or {}),
        RoutingReconciler(snapshot=snapshot, projection=routing_projection.get("routing") or {}),
        VpnReconciler(snapshot=snapshot, projection=vpn_projection.get("vpn") or {}),
        WatchdogReconciler(snapshot=snapshot, projection=watchdog_projection.get("watchdog") or {}),
    ):
        results.append(reconciler.check())
    return ReconcileResponse(entities=results, summary=_summarize(results))
