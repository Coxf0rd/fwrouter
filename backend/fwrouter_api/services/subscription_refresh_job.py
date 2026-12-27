from __future__ import annotations

import re
from typing import Any, Literal

from fwrouter_api.db.connection import db_session
from fwrouter_api.jobs.manager import JobManager
from fwrouter_api.services.jobs import update_job_running_result
from fwrouter_api.services.subscription import (
    DELETE_JOB_ID,
    compact_subscription_metadata,
    delete_subscription_source_intent,
    redact_subscription_public_value,
    resume_subscription_source_delete,
)
from fwrouter_api.services.subscription_pipeline import (
    apply_subscription_import_result,
    apply_subscription_refresh,
)
from fwrouter_api.services.events import write_operational_event


SUBSCRIPTION_REFRESH_OPERATION = "subscription_refresh"
SUBSCRIPTION_REFRESH_LOCK_KEY = "subscription_refresh"
SUBSCRIPTION_SOURCE_DELETE_OPERATION = "subscription_source_delete"
SUBSCRIPTION_REFRESH_STAGES = [
    "download",
    "parse",
    "persist",
    "prepare",
    "validate",
    "apply_runtime",
    "verify",
]


def _redact_subscription_state(state: dict[str, Any] | None) -> dict[str, Any] | None:
    if state is None:
        return None

    public = dict(state)
    public["url_saved"] = bool(public.get("url"))
    public.pop("url", None)

    metadata = public.get("metadata")
    if isinstance(metadata, dict):
        public["metadata"] = compact_subscription_metadata(metadata, redact_urls=True)

    return redact_subscription_public_value(public)


def _redact_validation(validation: dict[str, Any] | None) -> dict[str, Any] | None:
    if validation is None:
        return None

    public = dict(validation)
    public["url_saved"] = bool(public.get("normalized_url"))
    public.pop("normalized_url", None)
    return redact_subscription_public_value(public)


def _redact_adapter_refresh(refresh: dict[str, Any] | None) -> dict[str, Any] | None:
    if refresh is None:
        return None

    public = dict(refresh)
    servers = public.pop("servers", []) or []
    public["servers_count"] = len(servers)

    metadata = public.get("metadata")
    if isinstance(metadata, dict):
        metadata_public = dict(metadata)
        metadata_public.pop("url", None)
        public["metadata"] = metadata_public

    return redact_subscription_public_value(public)


def _redact_subscription_refresh_result(result: dict[str, Any]) -> dict[str, Any]:
    public = dict(result)
    refresh = dict(public.get("refresh") or {})

    refresh["validation"] = _redact_validation(refresh.get("validation"))
    refresh["state"] = _redact_subscription_state(refresh.get("state"))
    refresh["refresh"] = _redact_adapter_refresh(refresh.get("refresh"))

    batch = refresh.get("batch")
    if isinstance(batch, dict):
        compact_items = []
        for item in batch.get("items") or []:
            if not isinstance(item, dict):
                continue
            item_public = dict(item)
            item_public["refresh"] = _redact_adapter_refresh(item_public.get("refresh"))
            compact_items.append(item_public)
        refresh["batch"] = {**batch, "items": compact_items}

    public["refresh"] = refresh
    prepared_metadata = public.get("prepared_candidate_metadata")
    if isinstance(prepared_metadata, dict):
        public["prepared_candidate_metadata"] = {
            key: value
            for key, value in prepared_metadata.items()
            if not str(key).startswith("_")
        }
    candidate = public.get("candidate")
    if isinstance(candidate, dict):
        candidate_public = dict(candidate)
        candidate_public.pop("config", None)
        candidate_public.pop("_candidate_config", None)
        rules = candidate_public.pop("rules", None)
        handoff = candidate_public.pop("handoff_assignments", None)
        candidate_public.setdefault("rules_count", len(rules or []))
        candidate_public.setdefault("handoff_assignments_count", len(handoff or []))
        public["candidate"] = candidate_public
    return redact_subscription_public_value(public)


def subscription_refresh_stage(result: dict[str, Any]) -> str:
    """Map Phase 2 refresh internals to the long-operation stage contract."""

    if result.get("ok"):
        return "verify"

    stage = str(result.get("stage") or "").strip()
    error = result.get("error") if isinstance(result.get("error"), dict) else {}
    error_code = str(error.get("code") or result.get("error_code") or "").upper()

    if stage == "download_parse":
        if "PARSE" in error_code or "FORMAT" in error_code:
            return "parse"
        return "download"
    if stage == "config_validation":
        return "validate"
    if stage in {"candidate_validated", "prepare"}:
        return "prepare"
    if stage in {"applied", "already_current"}:
        return "verify"
    if stage in SUBSCRIPTION_REFRESH_STAGES:
        return stage
    return stage or "verify"


def _subscription_refresh_failure(
    *,
    job_id: str,
    stage: str,
    result: dict[str, Any],
) -> dict[str, Any]:
    error = result.get("error") if isinstance(result.get("error"), dict) else {}
    refresh = result.get("refresh") if isinstance(result.get("refresh"), dict) else {}
    refresh_error = refresh.get("error") if isinstance(refresh.get("error"), dict) else {}
    code = str(
        error.get("code")
        or refresh_error.get("code")
        or result.get("error_code")
        or "SUBSCRIPTION_REFRESH_FAILED"
    )
    message = str(
        error.get("message")
        or refresh_error.get("message")
        or result.get("error_message")
        or "Subscription refresh failed."
    )
    source = None
    validation = refresh.get("validation") if isinstance(refresh.get("validation"), dict) else {}
    if isinstance(validation, dict):
        source = {
            "url_saved": bool(validation.get("url_saved") or validation.get("normalized_url")),
        }

    outcome = str(result.get("outcome") or "failed")
    source_outcomes = result.get("source_outcomes") or []
    return redact_subscription_public_value({
        "job_status": "failed",
        "outcome": outcome,
        "completion": result.get("completion") or "FAILED",
        "inventory_synced": bool(result.get("inventory_synced")),
        "runtime_outcome": result.get("runtime_outcome") or "unverified",
        "recovery_pending": bool(result.get("recovery_pending")),
        "reconcile_pending": bool(result.get("reconcile_pending") or result.get("recovery_pending")),
        "selection_diagnostic": result.get("selection_diagnostic"),
        "job_id": job_id,
        "operation": SUBSCRIPTION_REFRESH_OPERATION,
        "stages": SUBSCRIPTION_REFRESH_STAGES,
        "stage": stage,
        "error_code": code,
        "generation_recovery_reason": result.get("generation_recovery_reason"),
        "error_message": message,
        "message": message,
        "runtime_verified": bool(result.get("runtime_verified")),
        "intent_saved": bool(result.get("intent_saved", False)),
        "last_good_retained": bool(result.get("last_good_retained", False)),
        "source_outcomes": source_outcomes,
        "source": source,
        "subscription": _redact_subscription_refresh_result(result),
    })


def _is_scheduled_subscription_refresh(job: dict[str, Any]) -> bool:
    input_data = job.get("input") if isinstance(job.get("input"), dict) else {}
    return (
        str(job.get("requested_by") or "") == "systemd_timer"
        or str(input_data.get("reason") or "") == "periodic_subscription_refresh"
    )


def _scheduled_refresh_module_state() -> tuple[bool, str]:
    """Read only the persisted automation flag; do not enrich or probe modules."""

    with db_session() as connection:
        row = connection.execute(
            "SELECT desired_state, lifecycle_mode FROM modules WHERE module_name = ?",
            ("subscription",),
        ).fetchone()

    if row is None:
        return False, "subscription_module_missing"
    if str(row["lifecycle_mode"] or "") != "managed":
        return False, "subscription_module_not_managed"
    if str(row["desired_state"] or "") != "enabled":
        return False, "subscription_automation_disabled"
    return True, "enabled"


def _scheduled_refresh_skipped(*, job_id: str, reason: str) -> dict[str, Any]:
    return {
        "job_status": "success",
        "outcome": "skipped",
        "completion": "SKIPPED",
        "job_id": job_id,
        "operation": SUBSCRIPTION_REFRESH_OPERATION,
        "stages": SUBSCRIPTION_REFRESH_STAGES,
        "stage": "preflight",
        "message": "Automatic subscription refresh was skipped by module state.",
        "skip_reason": reason,
        "runtime_outcome": "skipped",
        "inventory_synced": False,
        "runtime_verified": False,
        "intent_saved": False,
        "last_good_retained": False,
        "reconcile_pending": False,
        "promoted": False,
        "applied": False,
        "container_restarted": False,
    }


def run_subscription_refresh_job(job: dict[str, Any]) -> dict[str, Any]:
    """Run full job-backed subscription refresh through runtime verification."""

    job_id = str(job["job_id"])
    input_data = job.get("input") if isinstance(job.get("input"), dict) else {}
    if input_data.get("reason") == "vpn_module_enable":
        from fwrouter_api.adapters.managed_components import managed_component_available

        with db_session() as connection:
            current = connection.execute(
                "SELECT lifecycle_mode, desired_state FROM modules WHERE module_name='vpn'"
            ).fetchone()
        if (not managed_component_available("vpn") or current is None
                or tuple(current) != ("managed", "enabled")):
            return _subscription_refresh_failure(
                job_id=job_id, stage="preflight",
                result={"error_code": "VPN_MODULE_ENABLE_SUPERSEDED", "last_good_retained": True,
                        "error_message": "Managed VPN enable no longer owns this refresh."},
            )
    if _is_scheduled_subscription_refresh(job):
        enabled, reason = _scheduled_refresh_module_state()
        if not enabled:
            return _scheduled_refresh_skipped(job_id=job_id, reason=reason)

    update_job_running_result(
        job_id,
        result={
            "job_status": "running",
            "job_id": job_id,
            "operation": SUBSCRIPTION_REFRESH_OPERATION,
            "stages": SUBSCRIPTION_REFRESH_STAGES,
            "stage": "download",
            "message": "Downloading subscription sources.",
        },
    )
    source_ref = str(input_data.get("source_ref") or "").strip() or None
    if source_ref is not None and re.fullmatch(r"src:[0-9a-f]{64}", source_ref) is None:
        return _subscription_refresh_failure(
            job_id=job_id,
            stage="validate",
            result={"error": {"code": "SUBSCRIPTION_SOURCE_REF_INVALID", "message": "Subscription source reference is invalid."}},
        )
    result = (
        apply_subscription_refresh(source_ref=source_ref)
        if source_ref is not None
        else apply_subscription_refresh()
    )
    stage = subscription_refresh_stage(result)

    if not result.get("ok"):
        return _subscription_refresh_failure(job_id=job_id, stage=stage, result=result)

    public = _redact_subscription_refresh_result(result)
    return {
        "job_status": "failed" if result.get("outcome") == "partial" else "success",
        "outcome": result.get("outcome") or "success",
        "completion": result.get("completion") or ("PARTIAL/DEGRADED" if result.get("outcome") == "partial" else "SUCCESS"),
        "inventory_synced": bool(result.get("inventory_synced")),
        "runtime_outcome": result.get("runtime_outcome") or "verified",
        "job_id": job_id,
        "operation": SUBSCRIPTION_REFRESH_OPERATION,
        "stages": SUBSCRIPTION_REFRESH_STAGES,
        "stage": "verify",
        "message": "Subscription refresh completed after Mihomo runtime verification.",
        "runtime_verified": bool(result.get("runtime_verified", True)),
        "intent_saved": bool(result.get("intent_saved", True)),
        "last_good_retained": bool(result.get("last_good_retained", False)),
        "source_outcomes": result.get("source_outcomes") or [],
        "error_code": "SUBSCRIPTION_REFRESH_PARTIAL" if result.get("outcome") == "partial" else None,
        "error_message": "One or more subscription sources failed; see source_outcomes." if result.get("outcome") == "partial" else None,
        "subscription": public,
        "candidate": public.get("candidate"),
        "config_validation": public.get("config_validation"),
        "promoted": bool(public.get("promoted")),
        "container_restarted": bool(public.get("container_restarted")),
        "applied": bool(public.get("applied")),
        "reconcile_action": public.get("reconcile_action"),
        "reconcile_reason": public.get("reconcile_reason"),
    }


def _source_delete_failure(
    *, job_id: str, source_ref: str, stage: str, code: str, message: str,
    result: dict[str, Any] | None = None, affected_server_id: str | None = None,
    reconcile_pending: bool = False,
) -> dict[str, Any]:
    write_operational_event(
        severity="error", event_type="subscription_source_delete_apply_failed",
        event_code="subscription_source_delete_apply_failed",
        message="Saved subscription source deletion did not reach verified runtime state.",
        entity_type="subscription_source", entity_id=source_ref, job_id=job_id,
        details={"operation": SUBSCRIPTION_SOURCE_DELETE_OPERATION, "outcome": "failure", "source_ref": source_ref, "affected_server_id": affected_server_id, "stage": stage, "error_code": code, "error_message": message, "runtime_verified": False},
    )
    return {
        "job_status": "failed", "job_id": job_id,
        "operation": SUBSCRIPTION_SOURCE_DELETE_OPERATION, "stage": stage,
        "source": {"source_ref": source_ref, "deleted": bool(result and result.get("intent_deleted"))},
        "affected_server_id": affected_server_id,
        "runtime_verified": False, "error_code": code, "error_message": message,
        "message": message,
        "reconcile_pending": reconcile_pending,
        "subscription": ({"stage": stage, "ok": False, "error": {"code": code, "message": message}} if result else None),
    }


def _prepare_source_delete(job: dict[str, Any]) -> dict[str, Any]:
    """Commit a deletion or take over its unfinished publication, never both."""
    job_id = str(job["job_id"])
    source_ref = str((job.get("input") or {}).get("source_ref") or "")
    if not source_ref.startswith("src:") or len(source_ref) != 68:
        return _source_delete_failure(job_id=job_id, source_ref=source_ref, stage="intent", code="SUBSCRIPTION_SOURCE_REF_INVALID", message="Subscription source reference is invalid.")

    from fwrouter_api.adapters.xray_common import xray_writer_guard
    from fwrouter_api.services.subscription import SubscriptionInventoryGenerationBlocked
    from fwrouter_api.services.vpn_auto_exclusive import get_vpn_auto_exclusive_source_ref

    with xray_writer_guard():
        if get_vpn_auto_exclusive_source_ref() == source_ref:
            return _source_delete_failure(
                job_id=job_id,
                source_ref=source_ref,
                stage="preflight",
                code="SUBSCRIPTION_SOURCE_IS_VPN_AUTO_EXCLUSIVE",
                message="Disable exclusive vpn-auto for this source before deleting it.",
            )
    try:
        if "resume_job_id" in job["input"]:
            previous = job["input"]["resume_job_id"]
            if not isinstance(previous, str) or not DELETE_JOB_ID.fullmatch(previous):
                return _source_delete_failure(
                    job_id=job_id, source_ref=source_ref, stage="preflight",
                    code="SUBSCRIPTION_DELETE_RESUME_INVALID", message="Expected one deletion job ID.",
                )
            intent = resume_subscription_source_delete(source_ref, job_id=job_id, resume_job_id=previous)
        else:
            intent = delete_subscription_source_intent(source_ref, job_id=job_id)
    except SubscriptionInventoryGenerationBlocked as exc:
        return _source_delete_failure(
            job_id=job_id, source_ref=source_ref, stage="inventory",
            code=str(exc.result.get("error_code") or "SUBSCRIPTION_INVENTORY_GENERATION_UNVERIFIED"),
            message="The source was not removed because its inventory generation could not be saved.",
        )
    if not intent.get("ok"):
        return _source_delete_failure(
            job_id=job_id, source_ref=source_ref, stage="preflight",
            code=str(intent.get("error_code") or "SUBSCRIPTION_SOURCE_DELETE_REJECTED"),
            message=str(intent.get("message") or "Subscription source deletion was rejected."),
            affected_server_id=str(intent.get("current_server_id") or "") or None,
        )
    return intent


_DeletePublicationStatus = Literal["published", "pending", "unconfirmed"]


def _delete_publication_status(
    job_id: str, source_ref: str, expected: tuple[str, int] | None,
) -> _DeletePublicationStatus:
    from fwrouter_api.services.subscription import (
        _delete_registry_matches,
        _delete_snapshot_matches,
        _read_subscription_native_generation,
    )

    if expected is None:
        return "unconfirmed"
    try:
        with db_session() as connection:
            # Compare generation, selection and registry from the same snapshot as resume does.
            connection.execute("BEGIN")
            marker = _read_subscription_native_generation(connection)
            if (marker["status"] == "verified" and "delete_owner" not in marker
                    and (marker["verified_digest"], marker["verified_revision"]) == expected):
                return "published"
            if ((marker["candidate_digest"], marker["candidate_revision"]) == expected
                    and _delete_snapshot_matches(connection, marker, source_ref, job_id)
                    and _delete_registry_matches(connection, marker["delete_owner"])):
                return "pending"
    except Exception:
        # An unreadable journal cannot establish that this deletion is still pending.
        return "unconfirmed"
    return "unconfirmed"


def _delete_reconciliation_message(publication: _DeletePublicationStatus) -> str:
    if publication == "pending":
        return "The source was removed, but runtime reconciliation is still pending."
    if publication == "published":
        return "The source was removed and the inventory published, but runtime reconciliation could not be verified."
    return "The source was removed, but runtime reconciliation could not be confirmed."


def _verified_delete_replacement() -> dict[str, Any] | None:
    from fwrouter_api.services.selector import get_vpn_auto_state

    state = get_vpn_auto_state(read_only=True)
    logical = state.get("active_auto_server_id")
    if not logical or state.get("active_auto_server_valid") is not True:
        return None
    ids = state.get("auto_selectable_candidate_ids") or []
    targets = state.get("auto_selectable_candidate_target_names") or []
    if len(ids) != len(targets) or ids.count(logical) != 1:
        return None
    expected = targets[ids.index(logical)]
    effective = str((state.get("selector_runtime") or {}).get("vpn_auto_now") or "").strip()
    if not effective or effective != expected:
        return None
    return {"logical_server_id": logical, "effective_server_target": effective, "verified": True}


def _reconcile_source_delete(job_id: str, source_ref: str, intent: dict[str, Any]) -> dict[str, Any]:
    from fwrouter_api.services.subscription import get_subscription_state
    from fwrouter_api.services.jobs import update_job_running_result

    update_job_running_result(job_id, result={
        "job_status": "running", "job_id": job_id,
        "operation": SUBSCRIPTION_SOURCE_DELETE_OPERATION,
        "stage": "inventory", "source": {"source_ref": source_ref, "deleted": True},
        "message": "Reconciling servers after saved subscription removal.",
    })

    refresh_result = {
        "ok": True, "stage": "source_deleted", "state": get_subscription_state(),
        "inventory": intent.get("inventory"), "source": {"source_ref": source_ref, "deleted": True},
        "_delete_generation": intent["_delete_generation"], "_delete_job_id": job_id,
    }
    apply = apply_subscription_import_result(refresh_result)
    promotion = apply.get("inventory_generation_promotion")
    reported_published = (
        apply.get("ok") is True and apply.get("runtime_verified") is True
        and isinstance(promotion, dict) and promotion.get("ok") is True
        and type(promotion.get("revision")) is int
        and (promotion.get("digest"), promotion["revision"]) == intent["_delete_generation"]
    )
    selection = None
    if reported_published and intent["needs_auto_verification"]:
        try:
            selection = _verified_delete_replacement()
        except Exception:
            # A readback error is not an apply failure. Never copy the adapter exception into a job.
            selection = None

    # Confirm the exact durable generation after the unlocked selector read, not only the apply DTO.
    publication = _delete_publication_status(job_id, source_ref, intent["_delete_generation"])
    if not reported_published or publication != "published":
        error = apply.get("error") if isinstance(apply.get("error"), dict) else {}
        stage = str(apply.get("stage") or "apply_runtime")
        code = str(error.get("code") or apply.get("error_code") or "SUBSCRIPTION_SOURCE_DELETE_APPLY_FAILED")
        if apply.get("ok") is True:
            stage = "inventory_generation_promotion"
            code = "SUBSCRIPTION_INVENTORY_GENERATION_PROMOTION_UNVERIFIED"
        return _source_delete_failure(
            job_id=job_id, source_ref=source_ref, stage=stage, code=code,
            message=_delete_reconciliation_message(publication),
            result={"intent_deleted": True}, reconcile_pending=publication == "pending",
        )

    if intent["needs_auto_verification"] and selection is None:
        # Promotion consumed the DELETE owner; there is no interrupted publication to resume.
        return _source_delete_failure(
            job_id=job_id, source_ref=source_ref, stage="verify_selection",
            code="SUBSCRIPTION_DELETE_AUTO_SELECTION_UNVERIFIED",
            message="The source was removed and the inventory published, but the replacement VPN-auto selection could not be verified.",
            result={"intent_deleted": True},
        )

    write_operational_event(
        severity="info", event_type="subscription_source_delete_applied",
        event_code="subscription_source_delete_applied",
        message="Saved subscription source removal completed after runtime verification.",
        entity_type="subscription_source", entity_id=source_ref, job_id=job_id,
        details={"operation": SUBSCRIPTION_SOURCE_DELETE_OPERATION, "outcome": "success", "source_ref": source_ref, "orphaned_servers_count": intent["orphaned_servers_count"], "runtime_verified": True},
    )
    public = {
        "ok": True, "stage": str(apply.get("stage") or "verified"),
        "reconcile_action": apply.get("reconcile_action"),
        "reconcile_reason": apply.get("reconcile_reason"),
    }
    return {
        "job_status": "success", "job_id": job_id,
        "operation": SUBSCRIPTION_SOURCE_DELETE_OPERATION, "stage": "verify",
        "message": "Saved subscription source deleted and runtime state verified.",
        "source": {"source_ref": source_ref, "deleted": True},
        "runtime_verified": True, "reconcile_pending": False,
        "orphaned_servers_count": intent["orphaned_servers_count"],
        "selection": selection, "subscription": public,
    }


def run_subscription_source_delete_job(job: dict[str, Any]) -> dict[str, Any]:
    """Keep unexpected provider/runtime diagnostics out of job DTOs."""
    job_id = str(job.get("job_id") or "")
    source_ref = str((job.get("input") or {}).get("source_ref") or "")
    intent: dict[str, Any] | None = None
    try:
        prepared = _prepare_source_delete(job)
        if prepared.get("ok") is not True:
            return prepared
        intent = prepared
        return _reconcile_source_delete(job_id, source_ref, intent)
    except Exception:
        publication = "unconfirmed"
        stage = "delete"
        if intent is not None:
            publication = _delete_publication_status(job_id, source_ref, intent.get("_delete_generation"))
            stage = "verify" if publication == "published" else "apply_runtime"
        return _source_delete_failure(
            job_id=job_id, source_ref=source_ref, stage=stage,
            code="SUBSCRIPTION_SOURCE_DELETE_INTERNAL_ERROR",
            message=(_delete_reconciliation_message(publication) if intent is not None
                     else "The saved subscription source could not be deleted."),
            result={"intent_deleted": intent is not None}, reconcile_pending=publication == "pending",
        )


def register_subscription_refresh_handler(manager: JobManager) -> None:
    """Register/refresh the tracked subscription refresh job handler."""

    manager.register_handler(SUBSCRIPTION_REFRESH_OPERATION, run_subscription_refresh_job)
    manager.register_handler(SUBSCRIPTION_SOURCE_DELETE_OPERATION, run_subscription_source_delete_job)
    from fwrouter_api.services.subscription_vpn_auto_exclusive_job import register_vpn_auto_exclusive_handler
    register_vpn_auto_exclusive_handler(manager)
