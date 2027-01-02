from __future__ import annotations

import sqlite3
from typing import Any

from fwrouter_api.services.subject_taxonomy import subject_follows_global_mode

from fwrouter_api.services.apply_orchestrator_commits import (
    _clear_subject_user_mode as _clear_subject_user_mode,
    _commit_subject_admin_mode as _commit_subject_admin_mode,
    _commit_subject_user_mode as _commit_subject_user_mode,
    _stage_subject_admin_mode as _stage_subject_admin_mode,
    _validate_subject_admin_mode as _validate_subject_admin_mode,
    _validate_subject_user_mode as _validate_subject_user_mode,
)
from fwrouter_api.services.apply_orchestrator_constants import (
    INTENT_CLEAR_SUBJECT_USER_MODE as INTENT_CLEAR_SUBJECT_USER_MODE,
    INTENT_RESTORE_SCOPED_RULES,
    INTENT_SET_SUBJECT_ADMIN_MODE as INTENT_SET_SUBJECT_ADMIN_MODE,
    INTENT_SET_SUBJECT_USER_MODE as INTENT_SET_SUBJECT_USER_MODE,
)
from fwrouter_api.services.apply_orchestrator_pipeline import (
    _run_pipeline_for_state as _run_pipeline_for_state,
)
from fwrouter_api.services.apply_orchestrator_results import (
    _build_failure_result as _build_failure_result,
    _build_success_result as _build_success_result,
)
from fwrouter_api.services.apply_orchestrator_state import (
    _load_server_override_map as _load_server_override_map,
    _project_future_subjects,
    _load_user_override_map as _load_user_override_map,
    _persist_subject_failure as _persist_subject_failure,
    _sync_subject_server_override_statuses as _sync_subject_server_override_statuses,
)
from fwrouter_api.services.core_bypass import (
    get_core_bypass_state as get_core_bypass_state,
)
from fwrouter_api.services.dataplane_status import (
    build_runtime_enforcement_state as build_runtime_enforcement_state,
)
from fwrouter_api.services.subject_policy import (
    enrich_subject_with_effective_state as enrich_subject_with_effective_state,
    get_routing_snapshot as get_routing_snapshot,
    get_subject_with_effective_state as get_subject_with_effective_state,
)
from fwrouter_api.services.subjects import (
    get_subject as get_subject,
    list_subjects as list_subjects,
)


def _project_mode_change(
    *,
    routing: dict[str, Any],
    user_overrides: dict[str, dict[str, Any]],
    server_overrides: dict[str, dict[str, Any]],
    desired_mode_updates: dict[str, str] | None = None,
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
        desired_mode_updates=desired_mode_updates,
    )


def _restore_scoped_rules(job: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    """Rebuild the existing policy without staging or committing a subject edit."""
    from fwrouter_api.adapters.xray_common import xray_writer_guard
    from fwrouter_api.db.connection import db_session
    from fwrouter_api.services.apply_orchestrator_commits import _recovery_snapshot
    from fwrouter_api.services.apply_orchestrator_state import read_scoped_recovery_subjects
    from fwrouter_api.services.dataplane_live import _probe_live_global_mode_uncached, scoped_rule_identities
    from fwrouter_api.services.provider_recovery import emergency_override

    owner = dict(intent=INTENT_RESTORE_SCOPED_RULES, job_id=str(job["job_id"]),
                 requested_by=str(job.get("requested_by") or "startup-scoped-subject-recovery"))
    target = payload.get("subject_id")
    mode = payload.get("mode")

    def refused() -> dict[str, Any]:
        return _build_failure_result(
            **owner, stage="fence", code="SCOPED_RECOVERY_UNPROVEN",
            message="Startup could not establish the current scoped policy owner.",
        )

    def snapshot() -> dict[str, Any]:
        with db_session() as connection:
            connection.execute("BEGIN")
            state = _recovery_snapshot(connection)
            # Do not publish a truncated projection or consume another job's intent.
            counts = connection.execute(
                "SELECT COUNT(*), SUM(apply_state IN ('pending', 'applying')) FROM subjects WHERE is_deleted=0"
            ).fetchone()
            if counts[0] > 1000 or counts[1]:
                raise ValueError("SCOPED_RECOVERY_UNPROVEN")
            return state

    with xray_writer_guard(timeout_seconds=5):
        if not isinstance(target, str) or not isinstance(mode, str) or emergency_override():
            return refused()
        try:
            before = snapshot()
            persisted = read_scoped_recovery_subjects()
            required = {row["subject_id"]: row["desired_mode"] for row in persisted}
            if required.get(target) != mode or any(not row.get("matcher") for row in persisted):
                return refused()
            live = _probe_live_global_mode_uncached()
            if live.get("ok") is not True or not isinstance(live.get("raw_chain"), str):
                return refused()
            routing = before["routing"]
            if set(required.items()) <= scoped_rule_identities(
                live["raw_chain"], selective_default=routing["selective_default"],
                matchers={row["subject_id"]: row["matcher"] for row in persisted},
            ):
                return _build_success_result(**owner, stage="verify", apply_result={}, runtime_state_unchanged=True)
            subjects = _project_mode_change(
                routing=routing, user_overrides=_load_user_override_map(), server_overrides=_load_server_override_map(),
            )
            if (not required.keys() <= {row["subject_id"] for row in subjects}
                    or before != snapshot() or emergency_override()
                    or persisted != read_scoped_recovery_subjects()):
                return refused()
        except (OSError, sqlite3.Error, ValueError):
            return refused()
        applied = _run_pipeline_for_state(
            job_id=owner["job_id"], reason=INTENT_RESTORE_SCOPED_RULES,
            input_data={"intent": INTENT_RESTORE_SCOPED_RULES, "restore_scoped_rules": required},
            routing=routing, subjects=subjects, core_intent_revision=before["core_revision"],
        )
        if applied.get("ok") is not True:
            return _build_failure_result(
                **owner, stage=str(applied.get("stage") or "apply"), code="SCOPED_RECOVERY_FAILED",
                message="Could not restore the existing scoped policy.", apply_id=applied.get("apply_id"),
            )
        return _build_success_result(**owner, stage="verify", apply_result=applied)


def _execute_set_subject_admin_mode(job: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    # Older queued startup jobs used the administrative intent.
    if job.get("requested_by") == "startup-scoped-subject-recovery":
        return _restore_scoped_rules(job, payload)
    subject_id = str(payload.get("subject_id") or "").strip()
    payload_subject_ids = payload.get("subject_ids")
    subject_ids = [
        str(item or "").strip()
        for item in (payload_subject_ids if isinstance(payload_subject_ids, list) else [subject_id])
        if str(item or "").strip()
    ]
    group_action = subject_id.startswith("xray-subscription:")
    explicit_xray_action = group_action or any(
        isinstance(subject, dict)
        and str(subject.get("implementation_kind") or "").lower() == "xray"
        and str(subject.get("subject_type") or "").lower() == "explicit_external_client"
        for subject in (get_subject(item) for item in subject_ids)
    )
    if not explicit_xray_action:
        return _execute_set_subject_admin_mode_impl(job, payload)
    from fwrouter_api.adapters.xray_common import xray_writer_guard

    with xray_writer_guard():
        return _execute_set_subject_admin_mode_impl(job, payload)


def _execute_set_subject_admin_mode_impl(job: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    requested_by = str(job.get("requested_by") or "api")
    subject_id = str(payload.get("subject_id") or "").strip()
    payload_subject_ids = payload.get("subject_ids")
    subject_ids = [
        str(item or "").strip()
        for item in (payload_subject_ids if isinstance(payload_subject_ids, list) else [subject_id])
        if str(item or "").strip()
    ]
    subject_ids = list(dict.fromkeys(subject_ids))
    mode = str(payload.get("mode") or "").strip().lower()
    group_subject_id = subject_id if subject_id.startswith("xray-subscription:") else ""
    if group_subject_id:
        # Synthetic profile rows are aggregate controls, not subject IDs. Resolve
        # their exact persisted owner before touching either intent or runtime.
        from fwrouter_api.services.subject_groups import (
            resolve_xray_subscription_group_account,
            resolve_xray_subscription_group_subject_ids,
        )
        from fwrouter_api.services.subscription_profiles import set_xray_subscription_group_mode_intent
        from fwrouter_api.services.xray_subscription_service import reconcile_xray_subscription_profile_nodes
        from fwrouter_api.adapters.xray_common import xray_writer_guard
        from fwrouter_api.services.live_probe_cache import clear_live_probe_cache

        group_mode = "vpn" if mode == "enabled" else mode
        profile = resolve_xray_subscription_group_account(group_subject_id)
        member_ids = resolve_xray_subscription_group_subject_ids(group_subject_id)
        supplied_members = [item for item in subject_ids if item != group_subject_id]
        if profile is None or group_mode not in {"vpn", "disabled"} or (supplied_members and set(supplied_members) != set(member_ids)):
            return _build_failure_result(
                intent=INTENT_SET_SUBJECT_ADMIN_MODE,
                job_id=str(job["job_id"]),
                requested_by=requested_by,
                stage="validate",
                code="XRAY_SUBSCRIPTION_GROUP_UNSUPPORTED",
                message="Subscription profile mode change is not supported for this profile.",
            )
        with xray_writer_guard():
            committed = set_xray_subscription_group_mode_intent(
                account_id=int(profile["account_id"]),
                slug=str(profile["slug"]),
                subject_ids=member_ids,
                mode=group_mode,
                requested_by=requested_by,
            )
            if not committed.get("ok"):
                reconciled = None
            else:
                clear_live_probe_cache()
                reconciled = reconcile_xray_subscription_profile_nodes(
                    requested_by=requested_by,
                    materialize=True,
                    token_or_slug=str(profile["token"]),
                    cleanup_deleted_projections=False,
                    preserve_existing_overrides=True,
                )
                clear_live_probe_cache()
        if not committed.get("ok"):
            return _build_failure_result(
                intent=INTENT_SET_SUBJECT_ADMIN_MODE,
                job_id=str(job["job_id"]),
                requested_by=requested_by,
                stage="validate",
                code=str(committed.get("error_code") or "XRAY_SUBSCRIPTION_GROUP_UNSUPPORTED"),
                message="Subscription profile mode change could not be validated.",
            )
        assert reconciled is not None
        if not reconciled.get("ok") or reconciled.get("status") != "success" or not (reconciled.get("materialize") or {}).get("ok"):
            for member_id in member_ids:
                _persist_subject_failure(member_id)
            return _build_failure_result(
                intent=INTENT_SET_SUBJECT_ADMIN_MODE,
                job_id=str(job["job_id"]),
                requested_by=requested_by,
                stage=str(reconciled.get("stage") or "apply"),
                code=str(reconciled.get("error_code") or "XRAY_SUBSCRIPTION_GROUP_APPLY_FAILED"),
                message="Subscription profile mode intent was saved, but runtime reconciliation failed.",
                details={"subscription_profile": {"mode": group_mode, "enabled": group_mode == "vpn"}, "reconcile": reconciled},
            )
        from fwrouter_api.db.connection import db_session
        if member_ids:
            with db_session() as connection:
                placeholders = ", ".join("?" for _ in member_ids)
                if group_mode == "vpn":
                    connection.execute(
                        f"UPDATE subjects SET applied_mode = 'vpn', apply_state = 'clean', runtime_state = 'active', is_active = 1, updated_at = CURRENT_TIMESTAMP WHERE subject_id IN ({placeholders})",
                        tuple(member_ids),
                    )
                else:
                    connection.execute(
                        f"UPDATE subjects SET apply_state = 'clean', runtime_state = 'inactive', is_active = 0, updated_at = CURRENT_TIMESTAMP WHERE subject_id IN ({placeholders})",
                        tuple(member_ids),
                    )
        return {
            "ok": True,
            "status": "success",
            "intent": INTENT_SET_SUBJECT_ADMIN_MODE,
            "job_id": str(job["job_id"]),
            "requested_by": requested_by,
            "stage": "commit",
            "subscription_profile": {
                "mode": group_mode,
                "enabled": group_mode == "vpn",
                "account_id": int(profile["account_id"]),
                "subject_ids": member_ids,
            },
            "reconcile": reconciled,
        }
    subjects_by_id = {
        current_subject_id: get_subject(current_subject_id)
        for current_subject_id in subject_ids
    }
    missing_subject_ids = [
        current_subject_id
        for current_subject_id, subject in subjects_by_id.items()
        if subject is None
    ]
    if not subject_ids or missing_subject_ids:
        return _build_failure_result(
            intent=INTENT_SET_SUBJECT_ADMIN_MODE,
            job_id=str(job["job_id"]),
            requested_by=requested_by,
            stage="validate",
            code="SUBJECT_NOT_FOUND",
            message=f"Subject not found: {', '.join(missing_subject_ids or [subject_id])}",
        )

    previous_modes = {
        current_subject_id: str((subject or {}).get("desired_mode") or "global")
        for current_subject_id, subject in subjects_by_id.items()
    }

    validation_failures: list[dict[str, Any]] = []
    for current_subject_id in subject_ids:
        subject = subjects_by_id[current_subject_id]
        validation = _validate_subject_admin_mode(subject, mode)  # type: ignore[arg-type]
        if validation is not None:
            validation_failures.append({"subject_id": current_subject_id, **validation})

    if validation_failures:
        # Reject the job before staging intent. No apply was attempted, so
        # preserve the subject's existing state, including pending recovery.
        first_failure = validation_failures[0]
        return _build_failure_result(
            intent=INTENT_SET_SUBJECT_ADMIN_MODE,
            job_id=str(job["job_id"]),
            requested_by=requested_by,
            stage="validate",
            code=str(first_failure["code"]),
            message=str(first_failure["message"]),
        )

    for current_subject_id in subject_ids:
        _stage_subject_admin_mode(
            subject_id=current_subject_id,
            mode=mode,
            requested_by=requested_by,
            job_id=str(job["job_id"]),
        )
    subject = subjects_by_id[subject_ids[0]]
    subject_type = str((subject or {}).get("subject_type") or "").strip().lower()
    routing = get_routing_snapshot()

    user_overrides = _load_user_override_map()
    if mode != "global":
        for current_subject_id in subject_ids:
            user_overrides.pop(current_subject_id, None)
    server_overrides = _load_server_override_map()

    future_subjects = _project_mode_change(
        routing=routing,
        user_overrides=user_overrides,
        server_overrides=server_overrides,
        desired_mode_updates={current_subject_id: mode for current_subject_id in subject_ids},
    )

    apply_result = _run_pipeline_for_state(
        job_id=str(job["job_id"]),
        reason=INTENT_SET_SUBJECT_ADMIN_MODE,
        input_data={
            "intent": INTENT_SET_SUBJECT_ADMIN_MODE,
            "subject_id": subject_id,
            "subject_ids": subject_ids,
            "mode": mode,
            "fast_subject_apply": {
                "enabled": len(subject_ids) == 1 and subject_follows_global_mode(subject_type) and mode in {"direct", "selective", "vpn"},
                "subject_id": subject_id,
                "subject_type": subject_type,
                "target_mode": mode,
            },
        },
        routing=routing,
        subjects=future_subjects,
    )

    if not apply_result["ok"]:
        result = _build_failure_result(
            intent=INTENT_SET_SUBJECT_ADMIN_MODE,
            job_id=str(job["job_id"]),
            requested_by=requested_by,
            stage=str(apply_result.get("stage") or "apply"),
            code=apply_result["dataplane"]["error_code"] or "SUBJECT_ADMIN_MODE_APPLY_FAILED",
            message=apply_result["dataplane"]["error_message"] or apply_result["dataplane"]["message"],
            apply_id=apply_result["apply_id"],
            details={"apply": apply_result, "subject_id": subject_id, "subject_ids": subject_ids},
        )
        for current_subject_id in subject_ids:
            _persist_subject_failure(current_subject_id)
        return result

    for current_subject_id in subject_ids:
        _commit_subject_admin_mode(subject_id=current_subject_id, mode=mode)
    effective_subjects = [
        enrich_subject_with_effective_state(
            get_subject(current_subject_id) or subjects_by_id[current_subject_id],
            routing=routing,
        )
        for current_subject_id in subject_ids
    ]
    effective = effective_subjects[0]
    effective_by_id = {str(item["subject_id"]): item for item in effective_subjects}
    future_subjects = [
        effective_by_id[str(item["subject_id"])] if str(item["subject_id"]) in effective_by_id else item
        for item in future_subjects
    ]
    sync_subjects = (
        effective_subjects
        if len(subject_ids) == 1 and subject_follows_global_mode(subject_type)
        else future_subjects
    )
    _sync_subject_server_override_statuses(sync_subjects)
    result = _build_success_result(
        intent=INTENT_SET_SUBJECT_ADMIN_MODE,
        job_id=str(job["job_id"]),
        requested_by=requested_by,
        stage="commit",
        apply_result=apply_result,
        details={"subject": effective, "subjects": effective_subjects, "subject_ids": subject_ids},
    )
    if any(previous != mode for previous in previous_modes.values()):
        result["audit_context"] = {
            "action": "mode_changed",
            "entity_type": "subject",
            "entity_id": subject_id,
            "entity_ids": subject_ids,
            "previous_value": {"desired_mode_by_subject": previous_modes},
            "new_value": {"desired_mode": mode},
        }
    return result


def _execute_set_subject_user_mode(job: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    requested_by = str(job.get("requested_by") or "api")
    subject_id = str(payload.get("subject_id") or "").strip()
    mode = str(payload.get("mode") or "").strip().lower()
    subject = get_subject(subject_id)
    if subject is None:
        return _build_failure_result(
            intent=INTENT_SET_SUBJECT_USER_MODE,
            job_id=str(job["job_id"]),
            requested_by=requested_by,
            stage="validate",
            code="SUBJECT_NOT_FOUND",
            message=f"Subject not found: {subject_id}",
        )

    validation = _validate_subject_user_mode(subject, mode)
    if validation is not None:
        # Invalid requests never reached apply. Preserve any pending recovery.
        return _build_failure_result(
            intent=INTENT_SET_SUBJECT_USER_MODE,
            job_id=str(job["job_id"]),
            requested_by=requested_by,
            stage="validate",
            code=validation["code"],
            message=validation["message"],
        )

    subject_type = str(subject.get("subject_type") or "").strip().lower()
    routing = get_routing_snapshot()
    user_overrides = _load_user_override_map()
    user_overrides[subject_id] = {
        "subject_id": subject_id,
        "override_mode": mode,
        "override_until": "pending_commit",
        "created_by": requested_by,
    }
    server_overrides = _load_server_override_map()

    future_subjects = _project_mode_change(
        routing=routing,
        user_overrides=user_overrides,
        server_overrides=server_overrides,
    )

    apply_result = _run_pipeline_for_state(
        job_id=str(job["job_id"]),
        reason=INTENT_SET_SUBJECT_USER_MODE,
        input_data={
            "intent": INTENT_SET_SUBJECT_USER_MODE,
            "subject_id": subject_id,
            "mode": mode,
            "fast_subject_apply": {
                "enabled": subject_follows_global_mode(subject_type) and mode in {"direct", "selective", "vpn"},
                "subject_id": subject_id,
                "subject_type": subject_type,
                "target_mode": mode,
            },
        },
        routing=routing,
        subjects=future_subjects,
    )

    if not apply_result["ok"]:
        result = _build_failure_result(
            intent=INTENT_SET_SUBJECT_USER_MODE,
            job_id=str(job["job_id"]),
            requested_by=requested_by,
            stage=str(apply_result.get("stage") or "apply"),
            code=apply_result["dataplane"]["error_code"] or "SUBJECT_USER_MODE_APPLY_FAILED",
            message=apply_result["dataplane"]["error_message"] or apply_result["dataplane"]["message"],
            apply_id=apply_result["apply_id"],
            details={"apply": apply_result, "subject_id": subject_id},
        )
        _persist_subject_failure(subject_id)
        return result

    _commit_subject_user_mode(subject_id=subject_id, mode=mode, requested_by=requested_by)
    committed_subject = enrich_subject_with_effective_state(get_subject(subject_id) or subject, routing=routing)
    _sync_subject_server_override_statuses([committed_subject])
    return _build_success_result(
        intent=INTENT_SET_SUBJECT_USER_MODE,
        job_id=str(job["job_id"]),
        requested_by=requested_by,
        stage="commit",
        apply_result=apply_result,
        details={"subject": committed_subject},
    )


def _execute_clear_subject_user_mode(job: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    requested_by = str(job.get("requested_by") or "api")
    subject_id = str(payload.get("subject_id") or "").strip()
    subject = get_subject(subject_id)
    if subject is None:
        return _build_failure_result(
            intent=INTENT_CLEAR_SUBJECT_USER_MODE,
            job_id=str(job["job_id"]),
            requested_by=requested_by,
            stage="validate",
            code="SUBJECT_NOT_FOUND",
            message=f"Subject not found: {subject_id}",
        )

    user_overrides = _load_user_override_map()
    existing_override = user_overrides.pop(subject_id, None)
    if existing_override is None:
        return _build_success_result(
            intent=INTENT_CLEAR_SUBJECT_USER_MODE,
            job_id=str(job["job_id"]),
            requested_by=requested_by,
            stage="commit",
            apply_result={"apply_id": None, "ok": True},
            details={"subject": get_subject_with_effective_state(subject_id)},
            runtime_state_unchanged=True,
        )

    subject_type = str(subject.get("subject_type") or "").strip().lower()
    if subject_follows_global_mode(subject_type) and str(subject.get("desired_mode") or "") != "global":
        return _build_failure_result(
            intent=INTENT_CLEAR_SUBJECT_USER_MODE,
            job_id=str(job["job_id"]),
            requested_by=requested_by,
            stage="validate",
            code="SUBJECT_MODE_ADMIN_LOCKED",
            message="User override can be cleared only while admin mode is global.",
        )

    routing = get_routing_snapshot()
    server_overrides = _load_server_override_map()
    future_subjects = _project_mode_change(
        routing=routing,
        user_overrides=user_overrides,
        server_overrides=server_overrides,
    )

    apply_result = _run_pipeline_for_state(
        job_id=str(job["job_id"]),
        reason=INTENT_CLEAR_SUBJECT_USER_MODE,
        input_data={
            "intent": INTENT_CLEAR_SUBJECT_USER_MODE,
            "subject_id": subject_id,
            "fast_subject_apply": {
                "enabled": subject_follows_global_mode(subject_type),
                "subject_id": subject_id,
                "subject_type": subject_type,
                "target_mode": "global",
            },
        },
        routing=routing,
        subjects=future_subjects,
    )

    if not apply_result["ok"]:
        result = _build_failure_result(
            intent=INTENT_CLEAR_SUBJECT_USER_MODE,
            job_id=str(job["job_id"]),
            requested_by=requested_by,
            stage=str(apply_result.get("stage") or "apply"),
            code=apply_result["dataplane"]["error_code"] or "SUBJECT_USER_MODE_CLEAR_FAILED",
            message=apply_result["dataplane"]["error_message"] or apply_result["dataplane"]["message"],
            apply_id=apply_result["apply_id"],
            details={"apply": apply_result, "subject_id": subject_id},
        )
        _persist_subject_failure(subject_id)
        return result

    _clear_subject_user_mode(subject_id=subject_id)
    committed_subject = enrich_subject_with_effective_state(get_subject(subject_id) or subject, routing=routing)
    _sync_subject_server_override_statuses([committed_subject])
    return _build_success_result(
        intent=INTENT_CLEAR_SUBJECT_USER_MODE,
        job_id=str(job["job_id"]),
        requested_by=requested_by,
        stage="commit",
        apply_result=apply_result,
        details={"subject": committed_subject},
    )
