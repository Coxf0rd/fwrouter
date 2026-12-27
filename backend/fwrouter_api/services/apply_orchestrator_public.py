from __future__ import annotations

from contextlib import nullcontext
from typing import Any

from fwrouter_api.adapters.xray_common import xray_writer_guard
from fwrouter_api.services.apply_orchestrator_constants import (
    INTENT_APPLY_MANUAL_RULES,
    INTENT_CLEAR_SUBJECT_USER_MODE,
    INTENT_REPAIR_GLOBAL_DIRECT_RUNTIME,
    INTENT_SET_GLOBAL_MODE,
    INTENT_SET_SELECTIVE_DEFAULT,
    INTENT_SET_SUBJECT_ADMIN_MODE,
    INTENT_SET_SUBJECT_USER_MODE,
    JOB_TYPE_APPLY_MUTATION,
)
from fwrouter_api.services.apply_orchestrator_jobs import _lock_for_intent
from fwrouter_api.services.rules_state_files import ManualDraftConflict, _read_manual_pair
from fwrouter_api.services.rules_state_store import get_rules_state
from fwrouter_api.services.apply_orchestrator_drift import (
    _current_routing_drift as _current_routing_drift,
)
from fwrouter_api.services.apply_orchestrator_results import (
    _build_failure_result as _build_failure_result,
)
from fwrouter_api.services.servers import (
    ensure_routing_global_state as ensure_routing_global_state,
)
from fwrouter_api.services.subject_policy import (
    get_routing_snapshot as get_routing_snapshot,
)

from fwrouter_api.jobs.manager import (
    get_default_job_manager as get_default_job_manager,
)




def _job_manager() -> Any:

    return get_default_job_manager()




class ApplyOrchestrator:
    """Thin facade around Wave 1 transactional mutation orchestration."""

    @staticmethod
    def submit(
        *,
        intent: str,
        payload: dict[str, Any],
        requested_by: str = "api",
        run_now: bool = True,
    ) -> dict[str, Any]:
        return submit_apply_mutation(
            intent=intent,
            payload=payload,
            requested_by=requested_by,
            run_now=run_now,
        )

    @staticmethod
    def run(
        *,
        intent: str,
        payload: dict[str, Any],
        requested_by: str = "api",
    ) -> dict[str, Any]:
        return run_apply_mutation(
            intent=intent,
            payload=payload,
            requested_by=requested_by,
        )


def submit_apply_mutation(
    *,
    intent: str,
    payload: dict[str, Any],
    requested_by: str = "api",
    run_now: bool = True,
) -> dict[str, Any]:
    manager = _job_manager()
    manual = intent == INTENT_APPLY_MANUAL_RULES
    with xray_writer_guard() if manual else nullcontext():
        if manual:
            current = _read_manual_pair(get_rules_state())
            if "expected_draft_version" in payload and (
                not current["draft_present"] or payload["expected_draft_version"] != current["draft_version"]
            ):
                raise ManualDraftConflict
            # Legacy omission can still select a missing draft (the empty candidate).
            payload = {"draft_version": current["draft_version"]}
        job = manager.create(
            JOB_TYPE_APPLY_MUTATION,
            lock_key=_lock_for_intent(intent),
            requested_by=requested_by,
            input_data={
                "intent": intent,
                "payload": payload,
            },
        )

    if run_now:
        job = manager.start_job_and_wait(job["job_id"]) or job
    else:
        job = manager.start_job(job["job_id"]) or job
    return job


def run_apply_mutation(
    *,
    intent: str,
    payload: dict[str, Any],
    requested_by: str = "api",
) -> dict[str, Any]:
    job = submit_apply_mutation(
        intent=intent,
        payload=payload,
        requested_by=requested_by,
        run_now=True,
    )
    result = job.get("result") if isinstance(job.get("result"), dict) else {}
    mutation = result.get("mutation") if isinstance(result, dict) else None
    if isinstance(mutation, dict):
        return mutation
    if job.get("status") == "running":
        return _build_failure_result(
            intent=intent,
            job_id=str(job["job_id"]),
            requested_by=requested_by,
            stage="job",
            code="JOB_RUNNING",
            message="Mutation job is still running; poll job status for completion.",
        )

    return _build_failure_result(
        intent=intent,
        job_id=str(job["job_id"]),
        requested_by=requested_by,
        stage="job",
        code=job.get("error_code") or "JOB_FAILED",
        message=job.get("error_message") or "Mutation job failed.",
    )


def set_subject_mode(
    subject_id: str,
    mode: str,
    *,
    actor_scope: str = "admin",
    requested_by: str = "api",
) -> dict[str, Any]:
    intent = (
        INTENT_SET_SUBJECT_USER_MODE
        if actor_scope == "user"
        else INTENT_SET_SUBJECT_ADMIN_MODE
    )
    return run_apply_mutation(
        intent=intent,
        payload={"subject_id": subject_id, "mode": mode},
        requested_by=requested_by,
    )


def set_subject_admin_mode(
    subject_id: str,
    mode: str,
    *,
    requested_by: str = "api",
) -> dict[str, Any]:
    return run_apply_mutation(
        intent=INTENT_SET_SUBJECT_ADMIN_MODE,
        payload={"subject_id": subject_id, "mode": mode},
        requested_by=requested_by,
    )


def set_subject_user_mode(
    subject_id: str,
    mode: str,
    *,
    requested_by: str = "api",
) -> dict[str, Any]:
    return run_apply_mutation(
        intent=INTENT_SET_SUBJECT_USER_MODE,
        payload={"subject_id": subject_id, "mode": mode},
        requested_by=requested_by,
    )


def clear_subject_user_mode(
    subject_id: str,
    *,
    requested_by: str = "api",
) -> dict[str, Any]:
    return run_apply_mutation(
        intent=INTENT_CLEAR_SUBJECT_USER_MODE,
        payload={"subject_id": subject_id},
        requested_by=requested_by,
    )


def set_global_mode(
    mode: str,
    *,
    requested_by: str = "api",
    expected_selection_revision: int | None = None,
    expected_core_revision: int | None = None,
    expected_core_snapshot: list[str] | tuple[str, ...] | None = None,
    check_policy_readiness: bool = False,
) -> dict[str, Any]:
    return run_apply_mutation(
        intent=INTENT_SET_GLOBAL_MODE,
        payload={
            "mode": mode,
            **({"check_policy_readiness": True} if check_policy_readiness is True else {}),
            "expected_selection_revision": expected_selection_revision,
            "expected_core_revision": expected_core_revision,
            "expected_core_snapshot": list(expected_core_snapshot) if expected_core_snapshot is not None else None,
        },
        requested_by=requested_by,
    )


def reconcile_current_routing_if_drift(
    *,
    requested_by: str = "api",
) -> dict[str, Any]:
    """Reapply the persisted routing intent only when live dataplane drift exists."""

    routing = get_routing_snapshot() or ensure_routing_global_state()
    # Runtime convergence owns fresh readiness probes; API mutations run their own preflight.
    drift = _current_routing_drift(routing=routing, check_policy_readiness=True)
    if not drift.get("detected"):
        return {
            "ok": True,
            "action": "none",
            "drift_detected": False,
            "drift": drift,
            "routing": routing,
            "message": "Live dataplane matches persisted routing intent.",
        }

    from fwrouter_api.services.provider_recovery import emergency_override, _apply_override
    if emergency_override():
        from fwrouter_api.adapters.xray_common import xray_writer_guard
        with xray_writer_guard():
            applied = _apply_override(reentry=False)
        return {"ok": bool(applied.get("ok")), "action": "reapply_global_mode", "drift_detected": True,
                "drift": drift, "routing": routing, "effective_override": "emergency_direct",
                "mutation": applied, "error_code": applied.get("error_code")}

    mode = str(
        (routing or {}).get("desired_mode")
        or (routing or {}).get("applied_mode")
        or "direct"
    ).strip().lower()
    policy = drift.get("policy_readiness_drift") or {}
    if policy.get("detected") is True:
        if not isinstance(policy.get("current_ready"), bool):
            message = "Selective VPN policy readiness is unavailable; routing was not reapplied."
            return {
                "ok": False, "action": "none", "drift_detected": True,
                "drift": drift, "routing": routing, "message": message,
                "error_code": "SELECTIVE_ENFORCEMENT_NOT_READY", "error_message": message,
            }
        mutation = set_global_mode(mode, requested_by=requested_by, check_policy_readiness=True)
    else:
        mutation = set_global_mode(mode, requested_by=requested_by)

    unchanged = mutation.get("runtime_state_unchanged") is True and not mutation.get("apply_id")
    if not mutation.get("ok"):
        message = "Live dataplane drift detected, but reapply failed."
    elif unchanged:
        message = "Drift cleared before apply; routing was not reapplied."
    else:
        message = "Live dataplane drift detected; persisted routing intent was reapplied."
    return {
        "ok": bool(mutation.get("ok")),
        "action": "none" if unchanged else "reapply_global_mode",
        "drift_detected": True,
        "drift": drift,
        "routing": routing,
        "mutation": mutation,
        "message": message,
        "error_code": None if mutation.get("ok") else mutation.get("code"),
        "error_message": None if mutation.get("ok") else mutation.get("message"),
    }


def apply_global_mode_immediately(
    mode: str,
    *,
    requested_by: str = "api",
    expected_selection_revision: int | None = None,
    expected_core_revision: int | None = None,
    expected_core_snapshot: list[str] | tuple[str, ...] | None = None,
    require_core_only_reapply: bool = False,
    startup_routing: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Apply global mode synchronously for startup/bootstrap recovery.

    Startup recovery must use the same job lifecycle as normal API mutations:
    queued -> running -> success/failed. Otherwise the apply can complete while
    the SQLite jobs row remains queued and keeps the apply lock stale.
    """

    startup_fence = {}
    if startup_routing is not None:
        import sqlite3
        from fwrouter_api.db.connection import db_session
        from fwrouter_api.services.apply_orchestrator_state import startup_routing_digest
        from fwrouter_api.services.core_intent import read_core_intent_revision
        from fwrouter_api.services.vpn_auto_selection_state import read_selection_revision

        try:
            with db_session() as connection:
                connection.execute("BEGIN")
                if expected_core_revision is None:
                    expected_core_revision = read_core_intent_revision(connection)
                if expected_selection_revision is None:
                    expected_selection_revision = read_selection_revision(connection)
                if expected_core_snapshot is None:
                    module = connection.execute(
                        "SELECT desired_state, lifecycle_mode, apply_state FROM modules WHERE module_name='core'",
                    ).fetchone()
                    if module is None:
                        raise ValueError("Core owner unavailable")
                    expected_core_snapshot = list(module)
        except (ValueError, sqlite3.Error):
            return _build_failure_result(
                intent=INTENT_SET_GLOBAL_MODE, job_id="", requested_by=requested_by, stage="fence",
                code="CORE_INTENT_STALE", message="Startup could not establish the persisted routing owner.",
            )
        startup_fence["startup_routing_digest"] = startup_routing_digest(startup_routing)

    return run_apply_mutation(
        intent=INTENT_SET_GLOBAL_MODE,
        payload={
            "mode": mode,
            **startup_fence,
            **({"require_core_only_reapply": True} if require_core_only_reapply else {}),
            "expected_selection_revision": expected_selection_revision,
            "expected_core_revision": expected_core_revision,
            "expected_core_snapshot": list(expected_core_snapshot) if expected_core_snapshot is not None else None,
        },
        requested_by=requested_by,
    )


def set_selective_default(
    selective_default: str,
    *,
    requested_by: str = "api",
) -> dict[str, Any]:
    return run_apply_mutation(
        intent=INTENT_SET_SELECTIVE_DEFAULT,
        payload={"selective_default": selective_default},
        requested_by=requested_by,
    )


def apply_manual_rules(
    *,
    requested_by: str = "api",
) -> dict[str, Any]:
    return run_apply_mutation(
        intent=INTENT_APPLY_MANUAL_RULES,
        payload={},
        requested_by=requested_by,
    )


def repair_global_direct_runtime(
    *,
    requested_by: str = "api",
    run_now: bool = True,
) -> dict[str, Any]:
    return submit_apply_mutation(
        intent=INTENT_REPAIR_GLOBAL_DIRECT_RUNTIME,
        payload={},
        requested_by=requested_by,
        run_now=run_now,
    )


def repair_global_direct_runtime_sync(
    *,
    requested_by: str = "api",
) -> dict[str, Any]:
    return submit_apply_mutation(
        intent=INTENT_REPAIR_GLOBAL_DIRECT_RUNTIME,
        payload={},
        requested_by=requested_by,
        run_now=True,
    )
