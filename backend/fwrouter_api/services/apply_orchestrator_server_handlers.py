from __future__ import annotations

from typing import Any

from fwrouter_api.services.apply_orchestrator_handler_common import (
    _reconcile_vpn_runtime_for_apply,
    _subject_needs_mihomo_selector_from_committed,
    _switch_subject_mihomo_selector,
)
from fwrouter_api.services.subject_taxonomy import is_explicit_external_client_subject_type

from fwrouter_api.services.apply_orchestrator_commits import (
    _validate_subject_server_override_request as _validate_subject_server_override_request,
)
from fwrouter_api.services.apply_orchestrator_constants import (
    INTENT_CLEAR_SUBJECT_SERVER_OVERRIDE as INTENT_CLEAR_SUBJECT_SERVER_OVERRIDE,
    INTENT_SET_SUBJECT_SERVER_OVERRIDE as INTENT_SET_SUBJECT_SERVER_OVERRIDE,
)
from fwrouter_api.services.apply_orchestrator_pipeline import (
    materialize_explicit_external_client_runtime_bindings as materialize_explicit_external_client_runtime_bindings,
)
from fwrouter_api.services.apply_orchestrator_results import (
    _build_failure_result as _build_failure_result,
    _build_success_result as _build_success_result,
    _scoped_runtime_error_code as _scoped_runtime_error_code,
    _scoped_runtime_message as _scoped_runtime_message,
)
from fwrouter_api.services.apply_orchestrator_state import (
    _load_server_override_map as _load_server_override_map,
    _load_subjects_with_overrides as _load_subjects_with_overrides,
    _load_user_override_map as _load_user_override_map,
    _sync_subject_server_override_statuses as _sync_subject_server_override_statuses,
)
from fwrouter_api.services.servers import (
    clear_subject_server_override as clear_subject_server_override,
    get_subject_server_override as get_subject_server_override,
    set_subject_server_override as set_subject_server_override,
    update_subject_server_override_apply_status as update_subject_server_override_apply_status,
)
from fwrouter_api.services.subject_policy import (
    get_routing_snapshot as get_routing_snapshot,
    get_subject_with_effective_state as get_subject_with_effective_state,
)
from fwrouter_api.services.subjects import (
    get_subject as get_subject,
)




def _with_assignment_audit_context(
    result: dict[str, Any],
    *,
    subject_id: str,
    previous_server_id: str | None,
    new_server_id: str | None,
) -> dict[str, Any]:
    if previous_server_id == new_server_id:
        return result
    result["audit_context"] = {
        "action": "server_assignment_changed",
        "entity_type": "subject",
        "entity_id": subject_id,
        "previous_value": {"server_id": previous_server_id},
        "new_value": {"server_id": new_server_id},
    }
    return result


def _missing_client_adapter(subject: dict[str, Any]) -> bool:
    from fwrouter_api.adapters.external_services.catalog import client_adapter_for
    from fwrouter_api.services.subject_taxonomy import explicit_external_client_contract_for_subject

    kind = str(subject.get("subject_type") or "")
    if not is_explicit_external_client_subject_type(kind):
        return False
    return client_adapter_for(explicit_external_client_contract_for_subject(
        kind, subject.get("implementation_kind"),
    )) is None


def _execute_set_subject_server_override(job: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    requested_by = str(job.get("requested_by") or "api")
    subject_id = str(payload.get("subject_id") or "").strip()
    server_id = str(payload.get("server_id") or "").strip()
    actor_scope = str(payload.get("actor_scope") or "user").strip().lower()
    prior_override = get_subject_server_override(subject_id)
    previous_server_id = (
        str(prior_override.get("selected_server_id") or "") or None
        if isinstance(prior_override, dict)
        else None
    )
    subject = get_subject(subject_id)
    if subject is None:
        return _build_failure_result(
            intent=INTENT_SET_SUBJECT_SERVER_OVERRIDE,
            job_id=str(job["job_id"]),
            requested_by=requested_by,
            stage="validate",
            code="SUBJECT_NOT_FOUND",
            message=f"Subject not found: {subject_id}",
        )

    desired_mode = str(subject.get("desired_mode") or "").strip().lower()
    if actor_scope == "user" and desired_mode in {"direct", "disabled"}:
        return _build_failure_result(
            intent=INTENT_SET_SUBJECT_SERVER_OVERRIDE,
            job_id=str(job["job_id"]),
            requested_by=requested_by,
            stage="validate",
            code="SUBJECT_SERVER_OVERRIDE_ADMIN_LOCKED",
            message="Subject server override is locked by the admin-selected mode.",
            details={"subject_id": subject_id, "admin_mode": desired_mode},
        )

    validation = _validate_subject_server_override_request(subject, server_id)
    if validation is not None:
        return _build_failure_result(
            intent=INTENT_SET_SUBJECT_SERVER_OVERRIDE,
            job_id=str(job["job_id"]),
            requested_by=requested_by,
            stage="validate",
            code=validation["code"],
            message=validation["message"],
            details={"server": validation.get("server")},
        )

    if _missing_client_adapter(subject):
        return _build_failure_result(
            intent=INTENT_SET_SUBJECT_SERVER_OVERRIDE,
            job_id=str(job["job_id"]), requested_by=requested_by, stage="validate",
            code="EXPLICIT_CLIENT_RUNTIME_BINDING_UNSUPPORTED",
            message="No runtime binding adapter is registered for this explicit client.",
        )

    persisted = set_subject_server_override(
        subject_id,
        server_id,
        requested_by=requested_by,
        job_id=str(job["job_id"]),
    )
    if not persisted["ok"]:
        return _build_failure_result(
            intent=INTENT_SET_SUBJECT_SERVER_OVERRIDE,
            job_id=str(job["job_id"]),
            requested_by=requested_by,
            stage="persist",
            code=str(persisted.get("error_code") or "SUBJECT_SERVER_OVERRIDE_PERSIST_FAILED"),
            message=str(persisted.get("error_message") or "Failed to save subject server override."),
            details=persisted,
        )

    if is_explicit_external_client_subject_type(str(subject.get("subject_type") or "")):
        materialized = materialize_explicit_external_client_runtime_bindings(
            str(subject.get("subject_type") or ""),
            requested_by=requested_by,
            prepare_mihomo_handoff=False,
            implementation_kind=str(subject.get("implementation_kind") or ""),
        )
        if not materialized["ok"]:
            materialize_code = str(
                materialized.get("error", {}).get("code")
                or materialized.get("error_code")
                or "EXPLICIT_CLIENT_RUNTIME_MATERIALIZE_FAILED"
            )
            materialize_message = str(
                materialized.get("error", {}).get("message")
                or materialized.get("error_message")
                or "Failed to materialize explicit client runtime bindings."
            )
            update_subject_server_override_apply_status(
                subject_id,
                apply_state="failed",
                error_code=materialize_code,
                error_message=materialize_message,
            )
            return _with_assignment_audit_context(_build_failure_result(
                intent=INTENT_SET_SUBJECT_SERVER_OVERRIDE,
                job_id=str(job["job_id"]),
                requested_by=requested_by,
                stage="runtime_materialize",
                code=materialize_code,
                message=materialize_message,
                details={
                    "subject": get_subject_with_effective_state(subject_id),
                    "server_override": get_subject_server_override(subject_id),
                    "explicit_client_materialization": materialized,
                },
            ), subject_id=subject_id, previous_server_id=previous_server_id, new_server_id=server_id)

        future_subjects = _load_subjects_with_overrides(
            routing=get_routing_snapshot(),
            user_overrides=_load_user_override_map(),
            server_overrides=_load_server_override_map(),
        )
        _sync_subject_server_override_statuses(future_subjects)
        return _with_assignment_audit_context(_build_success_result(
            intent=INTENT_SET_SUBJECT_SERVER_OVERRIDE,
            job_id=str(job["job_id"]),
            requested_by=requested_by,
            stage="commit",
            apply_result={
                "ok": True,
                "apply_id": None,
                "message": "Explicit external client runtime metadata materialized.",
            },
            details={
                "subject": get_subject_with_effective_state(subject_id),
                "server_override": get_subject_server_override(subject_id),
            },
            runtime_state_unchanged=True,
        ), subject_id=subject_id, previous_server_id=previous_server_id, new_server_id=server_id)

    routing = get_routing_snapshot()
    needs_selector = _subject_needs_mihomo_selector_from_committed(subject, routing=routing)
    mihomo_selector_switch: dict[str, Any] | None = None
    mihomo_reconcile: dict[str, Any] | None = None
    if needs_selector:
        mihomo_selector_switch = _switch_subject_mihomo_selector(subject_id, server_id)
        if not mihomo_selector_switch["ok"] and mihomo_selector_switch.get("error_code") == "MIHOMO_SELECTOR_NOT_FOUND":
            mihomo_reconcile = _reconcile_vpn_runtime_for_apply(
                routing=routing,
                job_id=str(job["job_id"]),
            )
            if mihomo_reconcile["ok"]:
                mihomo_selector_switch = _switch_subject_mihomo_selector(subject_id, server_id)
        if not mihomo_selector_switch["ok"]:
            update_subject_server_override_apply_status(
                subject_id,
                apply_state="failed",
                error_code=str(mihomo_selector_switch.get("error_code") or "MIHOMO_SUBJECT_SELECTOR_SWITCH_FAILED"),
                error_message=str(mihomo_selector_switch.get("error_message") or "Failed to switch subject Mihomo selector."),
            )
            return _with_assignment_audit_context(_build_failure_result(
                intent=INTENT_SET_SUBJECT_SERVER_OVERRIDE,
                job_id=str(job["job_id"]),
                requested_by=requested_by,
                stage="mihomo_selector_switch",
                code=str(mihomo_selector_switch.get("error_code") or "MIHOMO_SUBJECT_SELECTOR_SWITCH_FAILED"),
                message=str(mihomo_selector_switch.get("error_message") or "Failed to switch subject Mihomo selector."),
                details={
                    "mihomo_selector_switch": mihomo_selector_switch,
                    "mihomo_reconcile": mihomo_reconcile,
                    "subject": get_subject_with_effective_state(subject_id),
                    "server_override": get_subject_server_override(subject_id),
                },
            ), subject_id=subject_id, previous_server_id=previous_server_id, new_server_id=server_id)

        update_subject_server_override_apply_status(subject_id, apply_state="clean")
    else:
        update_subject_server_override_apply_status(
            subject_id,
            apply_state="pending",
            error_code=_scoped_runtime_error_code("pending_not_vpn_path"),
            error_message=_scoped_runtime_message("pending_not_vpn_path"),
        )
    override_state = get_subject_server_override(subject_id)
    return _with_assignment_audit_context(_build_success_result(
        intent=INTENT_SET_SUBJECT_SERVER_OVERRIDE,
        job_id=str(job["job_id"]),
        requested_by=requested_by,
        stage="commit",
        apply_result={
            "ok": True,
            "apply_id": None,
            "message": "Subject server selector switched; dataplane unchanged.",
        },
        details={
            "subject": get_subject(subject_id),
            "server_override": override_state,
            "mihomo_selector_switch": mihomo_selector_switch,
            "mihomo_reconcile": mihomo_reconcile,
        },
        runtime_state_unchanged=True,
    ), subject_id=subject_id, previous_server_id=previous_server_id, new_server_id=server_id)


def _execute_clear_subject_server_override(job: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    requested_by = str(job.get("requested_by") or "api")
    subject_id = str(payload.get("subject_id") or "").strip()
    subject = get_subject(subject_id)
    if subject is None:
        return _build_failure_result(
            intent=INTENT_CLEAR_SUBJECT_SERVER_OVERRIDE,
            job_id=str(job["job_id"]),
            requested_by=requested_by,
            stage="validate",
            code="SUBJECT_NOT_FOUND",
            message=f"Subject not found: {subject_id}",
        )

    existing_override = get_subject_server_override(subject_id)
    if existing_override is None:
        return _build_success_result(
            intent=INTENT_CLEAR_SUBJECT_SERVER_OVERRIDE,
            job_id=str(job["job_id"]),
            requested_by=requested_by,
            stage="commit",
            apply_result={"apply_id": None, "ok": True},
            details={"subject": get_subject_with_effective_state(subject_id), "server_override": None},
            runtime_state_unchanged=True,
        )

    if _missing_client_adapter(subject):
        return _build_failure_result(
            intent=INTENT_CLEAR_SUBJECT_SERVER_OVERRIDE,
            job_id=str(job["job_id"]), requested_by=requested_by, stage="validate",
            code="EXPLICIT_CLIENT_RUNTIME_BINDING_UNSUPPORTED",
            message="No runtime binding adapter is registered for this explicit client.",
        )

    if is_explicit_external_client_subject_type(str(subject.get("subject_type") or "")):
        previous_server_id = str(existing_override.get("selected_server_id") or "") or None
        cleared = clear_subject_server_override(
            subject_id,
            requested_by=requested_by,
            job_id=str(job["job_id"]),
        )
        materialized = materialize_explicit_external_client_runtime_bindings(
            str(subject.get("subject_type") or ""),
            requested_by=requested_by,
            prepare_mihomo_handoff=False,
            implementation_kind=str(subject.get("implementation_kind") or ""),
        )
        if not materialized["ok"]:
            materialize_code = str(
                materialized.get("error", {}).get("code")
                or materialized.get("error_code")
                or "EXPLICIT_CLIENT_RUNTIME_MATERIALIZE_FAILED"
            )
            materialize_message = str(
                materialized.get("error", {}).get("message")
                or materialized.get("error_message")
                or "Failed to materialize explicit client runtime bindings."
            )
            return _with_assignment_audit_context(_build_failure_result(
                intent=INTENT_CLEAR_SUBJECT_SERVER_OVERRIDE,
                job_id=str(job["job_id"]),
                requested_by=requested_by,
                stage="runtime_materialize",
                code=materialize_code,
                message=materialize_message,
                details={"server_override": existing_override, "cleared": cleared},
            ), subject_id=subject_id, previous_server_id=previous_server_id, new_server_id=None)

        future_subjects = _load_subjects_with_overrides(
            routing=get_routing_snapshot(),
            user_overrides=_load_user_override_map(),
            server_overrides=_load_server_override_map(),
        )
        _sync_subject_server_override_statuses(future_subjects)
        return _with_assignment_audit_context(_build_success_result(
            intent=INTENT_CLEAR_SUBJECT_SERVER_OVERRIDE,
            job_id=str(job["job_id"]),
            requested_by=requested_by,
            stage="commit",
            apply_result={
                "ok": True,
                "apply_id": None,
                "message": "Explicit external client runtime metadata materialized.",
            },
            details={
                "subject": get_subject_with_effective_state(subject_id),
                "server_override": get_subject_server_override(subject_id),
            },
            runtime_state_unchanged=True,
        ), subject_id=subject_id, previous_server_id=previous_server_id, new_server_id=None)

    routing = get_routing_snapshot()
    mihomo_selector_switch: dict[str, Any] | None = None
    if _subject_needs_mihomo_selector_from_committed(subject, routing=routing):
        mihomo_selector_switch = _switch_subject_mihomo_selector(subject_id, "vpn-global")
        if (
            not mihomo_selector_switch["ok"]
            and mihomo_selector_switch.get("error_code") != "MIHOMO_SELECTOR_NOT_FOUND"
        ):
            return _build_failure_result(
                intent=INTENT_CLEAR_SUBJECT_SERVER_OVERRIDE,
                job_id=str(job["job_id"]),
                requested_by=requested_by,
                stage="mihomo_selector_switch",
                code=str(mihomo_selector_switch.get("error_code") or "MIHOMO_SUBJECT_SELECTOR_SWITCH_FAILED"),
                message=str(mihomo_selector_switch.get("error_message") or "Failed to reset subject Mihomo selector."),
                details={
                    "mihomo_selector_switch": mihomo_selector_switch,
                    "server_override": existing_override,
                },
            )
    cleared = clear_subject_server_override(
        subject_id,
        requested_by=requested_by,
        job_id=str(job["job_id"]),
    )
    previous_server_id = str(existing_override.get("selected_server_id") or "") or None
    no_selector_change_message = (
        "Subject server override cleared; no Mihomo selector change was required."
    )
    result = _build_success_result(
        intent=INTENT_CLEAR_SUBJECT_SERVER_OVERRIDE,
        job_id=str(job["job_id"]),
        requested_by=requested_by,
        stage="commit",
        apply_result={
            "ok": True,
            "apply_id": None,
            "message": (
                no_selector_change_message
                if mihomo_selector_switch is None
                else "Subject server selector reset; dataplane unchanged."
            ),
        },
        details={
            "subject": get_subject(subject_id),
            "server_override": cleared,
            "mihomo_selector_switch": mihomo_selector_switch,
        },
        runtime_state_unchanged=True,
    )
    if mihomo_selector_switch is None:
        # _build_success_result does not expose apply_result.message.
        result["message"] = no_selector_change_message
    return _with_assignment_audit_context(
        result,
        subject_id=subject_id,
        previous_server_id=previous_server_id,
        new_server_id=None,
    )
