from __future__ import annotations

import hashlib
from typing import Any
from uuid import uuid4

from fwrouter_api.adapters.xray import XrayAdapterError, XrayApplyResult, XrayClient
from fwrouter_api.adapters.xray_common import xray_writer_guarded
from fwrouter_api.jobs.manager import get_default_job_manager
from fwrouter_api.services.jobs import JobLockConflictError, get_active_lock_lease, get_job_without_cleanup
from fwrouter_api.services.logs import write_operational_log, write_technical_log
from fwrouter_api.services.events import safe_human_label, write_audit_event
from fwrouter_api.services.event_contract import current_event_context
from fwrouter_api.services.subscription_profiles import ensure_subscription_identity
from fwrouter_api.services.xray_client_state import (
    _client_alias_map,
    _serialize_client,
    _set_local_alias,
    _sync_xray_inventory,
    _tombstone_local_xray_subject,
    cleanup_xray_client_projection,
)
from fwrouter_api.services.xray_common import (
    _materialize_xray_runtime_bindings,
    _strip_raw_payload,
    _xray_adapter,
    _xray_client_create_preflight,
    _xray_managed_runtime_blocked,
)
from fwrouter_api.services.xray_materialize import verify_xray_client_runtime_convergence
from fwrouter_api.services.xray_profile_owner import (
    ProfileOwnerConflict, bind_created_profile_client, owned_profile_client, unlink_deleted_client,
)


XRAY_CLIENT_CREATE_JOB_TYPE = "xray_client_create"
XRAY_CLIENT_DELETE_JOB_TYPE = "xray_client_delete"
XRAY_CLIENT_CREATE_OPERATION = "vless_client_create"
XRAY_CLIENT_DELETE_OPERATION = "vless_client_delete"


def _normalize_xray_create_identity(*, alias: str | None, email: str | None) -> str:
    normalized_email = str(email or "").strip().lower()
    if normalized_email:
        return f"email:{normalized_email}"
    normalized_alias = str(alias or "").strip().lower()
    return f"alias:{normalized_alias}" if normalized_alias else "anonymous"


def _existing_xray_client_by_email(email: str | None) -> dict[str, Any] | None:
    normalized = str(email or "").strip().lower()
    if not normalized:
        return None
    client = owned_profile_client(normalized, list(_xray_adapter().list_clients()))
    if client is None:
        return None
    aliases = _client_alias_map()
    payload = _serialize_client(client, alias_override=aliases.get(client.client_id))
    payload.pop("raw", None)
    return payload


def _profile_available(token: str) -> bool:
    from fwrouter_api.services.xray_subscription_service import export_subscription_profile_text

    profile = export_subscription_profile_text(token, user_agent=None, requested_format="raw-vless")
    return profile.get("ok") is True and bool(profile.get("uris"))


def _profile_publication_failure() -> dict[str, Any]:
    return _xray_lifecycle_failure(
        operation=XRAY_CLIENT_CREATE_OPERATION, stage="verify_profile_publication",
        code="XRAY_SUBSCRIPTION_PROFILE_UNAVAILABLE",
        message="The subscription has no verified public nodes.",
    )


def _profile_owner_failure() -> dict[str, Any]:
    return _xray_lifecycle_failure(
        operation=XRAY_CLIENT_CREATE_OPERATION, stage="verify_profile_owner",
        code="SUBSCRIPTION_PROFILE_CLIENT_OWNER_UNPROVEN",
        message="Subscription client ownership could not be verified.",
    )


def _xray_lifecycle_failure(
    *,
    operation: str,
    stage: str,
    code: str,
    message: str,
    client_id: str | None = None,
    email: str | None = None,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "ok": False,
        "status": "failed",
        "operation": operation,
        "stage": stage,
        "client_id": client_id,
        "email": email,
        "result": {
            "message": message,
            "error_code": code,
            "details": details or {},
        },
    }


def _xray_lifecycle_job_failure(
    payload: dict[str, Any],
    *,
    fallback_code: str,
    fallback_message: str,
) -> dict[str, Any]:
    result = payload.get("result") if isinstance(payload.get("result"), dict) else {}
    return {
        "job_status": "failed",
        "status": "failed",
        "operation": payload.get("operation"),
        "stage": payload.get("stage"),
        "client_id": payload.get("client_id"),
        "email": payload.get("email"),
        "error_code": result.get("error_code") or fallback_code,
        "error_message": result.get("message") or fallback_message,
        "message": result.get("message") or fallback_message,
    }


def list_xray_clients() -> list[dict[str, Any]]:
    aliases = _client_alias_map()
    return [
        _serialize_client(client, alias_override=aliases.get(client.client_id) or aliases.get(client.client_uuid))
        for client in _xray_adapter().list_clients()
    ]


def _xray_create_event_details(value: Any) -> Any:
    """Drop email from create-event payloads because it is also a subscription link token."""
    if isinstance(value, dict):
        return {
            key: _xray_create_event_details(item)
            for key, item in value.items()
            if str(key).lower() != "email"
        }
    if isinstance(value, list):
        return [_xray_create_event_details(item) for item in value]
    return value


def _xray_audit_entity_ref(client_id: str) -> str:
    """Return a stable non-credential reference for an Xray client audit row."""
    digest = hashlib.sha256(str(client_id or "").encode("utf-8")).hexdigest()[:20]
    return f"xray-client:{digest}"


@xray_writer_guarded
def create_xray_client(
    *,
    alias: str | None = None,
    email: str | None = None,
    requested_by: str = "api",
    allow_blocked_egress: bool = False,
) -> dict[str, Any]:
    workflow_id = str(uuid4())
    causation_id = current_event_context().get("request_id") or workflow_id
    blocked = _xray_managed_runtime_blocked("xray_client_create")
    if blocked is not None:
        return blocked

    from fwrouter_api.services.xray_subscription_service import subscription_inventory_checkpoint_write_gate

    checkpoint_gate = subscription_inventory_checkpoint_write_gate()
    if checkpoint_gate.get("ok") is not True:
        code = str(
            checkpoint_gate.get("error_code")
            or "XRAY_GENERATION_CHECKPOINT_RECOVERY_REQUIRED"
        )
        message = "A verified Xray generation recovery is required before creating clients."
        preflight = {
            "ok": False,
            "code": code,
            "message": message,
            "stage": str(checkpoint_gate.get("stage") or "generation_recovery"),
            "last_good_retained": checkpoint_gate.get("last_good_retained") is True,
            "checkpoint": checkpoint_gate,
        }
    else:
        preflight = _xray_client_create_preflight(allow_blocked_egress=allow_blocked_egress)
    if not preflight["ok"]:
        payload = {
            "ok": False,
            "status": "blocked",
            "stage": str(preflight.get("stage") or "preflight"),
            "client": None,
            "subscription_uri": None,
            "preflight": preflight,
            "result": {
                "message": preflight["message"],
                "error_code": preflight["code"],
                "details": preflight,
            },
        }
        write_operational_log(
            event_type="xray_client_create_blocked",
            level="warning",
            message=preflight["message"],
            details={**payload, "requested_by": requested_by, "workflow_id": workflow_id, "causation_id": causation_id},
        )
        return payload

    result = _xray_adapter().create_client(alias=alias, email=email)
    client_payload = dict(result.details.get("client") or {})
    client_id = str(client_payload.get("client_id") or "")

    if result.ok and (not client_id or not client_payload.get("client_uuid")):
        return _profile_owner_failure()
    if not result.ok:
        subscription = {"ok": False, "subscription_uri": None}
    else:
        if client_id:
            _sync_xray_inventory(requested_by)
            if alias is not None:
                _set_local_alias(client_id, alias)

            link_token = str(email or "").strip().lower()
            if link_token:
                identity = ensure_subscription_identity(link_token, display_name=alias)
                try:
                    bind_created_profile_client(link_token, identity, client_payload)
                except ProfileOwnerConflict:
                    return _profile_owner_failure()
                from fwrouter_api.services.xray_subscription_service import reconcile_xray_subscription_profile_nodes

                profile_reconcile = reconcile_xray_subscription_profile_nodes(
                    requested_by=requested_by,
                    token_or_slug=link_token,
                    materialize=True,
                )
                if not profile_reconcile.get("ok"):
                    payload = {
                        "ok": False,
                        "status": "failed",
                        "stage": "subscription_profile_reconcile",
                        "client": None,
                        "subscription_uri": None,
                        "subscription_url": f"/s/{link_token}",
                        "result": {
                            "message": profile_reconcile.get("error_message")
                            or "Xray subscription profile reconcile failed.",
                            "error_code": profile_reconcile.get("error_code")
                            or "XRAY_SUBSCRIPTION_PROFILE_RECONCILE_FAILED",
                            "details": _strip_raw_payload(profile_reconcile),
                        },
                    }
                    write_operational_log(
                        event_type="xray_client_create_failed",
                        level="warning",
                        subject_id=f"xray:{client_id}" if client_id else None,
                        message=payload["result"]["message"],
                        details=_xray_create_event_details({**payload, "requested_by": requested_by, "workflow_id": workflow_id, "causation_id": causation_id}),
                    )
                    write_operational_log(
                        event_type="external_client.create_failed",
                        level="warning",
                        subject_id=f"xray:{client_id}" if client_id else None,
                        message="External client create failed.",
                        details=_xray_create_event_details({
                            "client_id": client_id,
                            "alias": alias,
                            "requested_by": requested_by,
                            "result": "failed",
                            "xray_result": payload["result"],
                            "workflow_id": workflow_id,
                            "causation_id": causation_id,
                        }),
                    )
                    return payload
                if not _profile_available(link_token):
                    return _profile_publication_failure()
            else:
                materialize = _materialize_xray_runtime_bindings(requested_by=requested_by)
                if not materialize.get("ok"):
                    return _xray_lifecycle_failure(
                        operation=XRAY_CLIENT_CREATE_OPERATION,
                        stage=str(materialize.get("stage") or "apply_runtime"),
                        code=str(
                            materialize.get("error_code")
                            or (materialize.get("result") or {}).get("error_code")
                            or "XRAY_CLIENT_CREATE_MATERIALIZE_FAILED"
                        ),
                        message=str(
                            materialize.get("error_message")
                            or (materialize.get("result") or {}).get("message")
                            or "Xray client was created, but runtime bindings did not materialize."
                        ),
                        client_id=client_id,
                        email=client_payload.get("email") or email,
                        details={"materialize": _strip_raw_payload(materialize)},
                    )

            convergence = verify_xray_client_runtime_convergence(
                client_id=client_id,
                email=client_payload.get("email") or email,
                expect_present=True,
            )
            if not convergence.get("ok"):
                return _xray_lifecycle_failure(
                    operation=XRAY_CLIENT_CREATE_OPERATION,
                    stage="verify",
                    code="XRAY_CLIENT_RUNTIME_CONVERGENCE_FAILED",
                    message="Xray client create did not converge in effective runtime.",
                    client_id=client_id,
                    email=client_payload.get("email") or email,
                    details={"convergence": convergence},
                )

        from fwrouter_api.services.xray_subscription_service import export_xray_subscription

        try:
            subscription = (
                export_xray_subscription(client_id)
                if result.details.get("client") and client_id
                else {"ok": False, "subscription_uri": None}
            )
        except Exception as exc:
            write_technical_log(
                component="xray",
                level="warning",
                event_type="xray_client_subscription_export_failed",
                message="Xray client was created, but subscription export failed.",
                details={"client_id": client_id, "error": str(exc), "requested_by": requested_by, "workflow_id": workflow_id, "causation_id": causation_id},
            )
            subscription = {"ok": False, "subscription_uri": None}

    payload = {
        "ok": result.ok,
        "status": "success" if result.ok else "failed",
        "operation": XRAY_CLIENT_CREATE_OPERATION,
        "stage": str(result.details.get("stage") or ("completed" if result.ok else "reload")),
        "client": (
            _serialize_client(
                XrayClient(
                    client_id=client_payload.get("client_id", client_id),
                    client_uuid=client_payload.get("client_uuid") or "",
                    email=client_payload.get("email"),
                    alias=alias,
                    enabled=bool(client_payload.get("enabled", True)),
                    raw=dict(client_payload.get("raw") or {}),
                ),
                alias_override=alias,
            )
            if client_payload
            else None
        ),
        "subscription_uri": subscription.get("subscription_uri"),
        "subscription_url": f"/s/{str(email or '').strip().lower()}" if str(email or "").strip() else None,
        "result": {
            "message": result.message,
            "error_code": result.error_code,
            "details": _strip_raw_payload(result.details),
        },
    }

    if isinstance(payload.get("client"), dict):
        payload["client"].pop("raw", None)

    log_payload = _strip_raw_payload(payload)
    if isinstance(log_payload, dict):
        log_payload.pop("subscription_uri", None)
        log_payload["workflow_id"] = workflow_id
        log_payload["causation_id"] = causation_id
    log_payload = _xray_create_event_details(log_payload)
    write_operational_log(
        event_type="xray_client_created" if result.ok else "xray_client_create_failed",
        level="info" if result.ok else "warning",
        subject_id=f"xray:{client_id}" if client_id else None,
        message=result.message,
        details=log_payload,
    )
    if result.ok:
        write_audit_event(
            actor=requested_by,
            actor_attribution="caller_supplied",
            source="api",
            action="client_created",
            event_code="client.created",
            legacy_event_type="external_client.created",
            entity_type="external_client",
            entity_id=_xray_audit_entity_ref(client_id),
            new_value={"exists": True, "alias_present": bool(str(alias or "").strip())},
            details={
                "workflow_id": workflow_id,
                "causation_id": causation_id,
                "entity_label": safe_human_label(alias, entity_id=_xray_audit_entity_ref(client_id)),
            },
        )
    else:
        write_operational_log(
            event_type="external_client.create_failed",
            event_code="client.create_failed",
            level="warning",
            message="External client create failed.",
            details={
                "requested_by": requested_by,
                "result": "failed",
                "workflow_id": workflow_id,
                "causation_id": causation_id,
            },
        )
    return payload


def submit_xray_client_create(
    *,
    alias: str | None = None,
    email: str | None = None,
    requested_by: str = "api",
    allow_blocked_egress: bool = False,
) -> dict[str, Any]:
    manager = get_default_job_manager()
    lock_key = f"xray-client-create:{_normalize_xray_create_identity(alias=alias, email=email)}"
    active_lease = get_active_lock_lease(lock_key)
    if active_lease is not None:
        active_job = get_job_without_cleanup(str(active_lease["owner_job_id"])) or active_lease
        return {
            "ok": True,
            "status": "accepted",
            "stage": "existing_job",
            "job": active_job,
            "result": {
                "message": "Xray client create job is already running.",
                "error_code": None,
                "details": {"lock_key": lock_key},
            },
        }

    try:
        existing = _existing_xray_client_by_email(email)
    except ProfileOwnerConflict:
        return _profile_owner_failure()
    if existing is not None:
        if not _profile_available(str(email).strip().lower()):
            return _profile_publication_failure()
        return {
            "ok": True,
            "status": "success",
            "stage": "existing",
            "client": existing,
            "subscription_uri": None,
            "subscription_url": f"/s/{str(email or '').strip().lower()}",
            "result": {
                "message": "Xray client already exists.",
                "error_code": None,
                "details": {"client": existing},
            },
        }

    input_data = {
        "alias": alias,
        "email": email,
        "requested_by": requested_by,
        "allow_blocked_egress": allow_blocked_egress,
    }
    try:
        job = manager.create(
            XRAY_CLIENT_CREATE_JOB_TYPE,
            lock_key=lock_key,
            requested_by=requested_by,
            input_data=input_data,
        )
    except JobLockConflictError as exc:
        return {
            "ok": True,
            "status": "accepted",
            "stage": "existing_job",
            "job": exc.active_job,
            "result": {
                "message": "Xray client create job is already running.",
                "error_code": None,
                "details": {"lock_key": lock_key},
            },
        }
    job = manager.start_job_and_wait(job["job_id"], timeout_seconds=1) or job
    return {
        "ok": True,
        "status": "accepted",
        "stage": "queued" if str(job.get("status")) == "queued" else "running",
        "job": job,
        "result": {
            "message": "Xray client create accepted.",
            "error_code": None,
            "details": {"lock_key": lock_key},
        },
    }


def run_xray_client_create_job(job: dict[str, Any]) -> dict[str, Any]:
    input_data = job.get("input") if isinstance(job.get("input"), dict) else {}
    payload = create_xray_client(
        alias=input_data.get("alias"),
        email=input_data.get("email"),
        requested_by=str(input_data.get("requested_by") or job.get("requested_by") or "job"),
        allow_blocked_egress=bool(input_data.get("allow_blocked_egress", False)),
    )
    if not payload.get("ok"):
        error_payload = _xray_lifecycle_job_failure(
            payload,
            fallback_code="XRAY_CREATE_FAILED",
            fallback_message="Xray client create failed.",
        )
        return {
            **error_payload,
            "xray_client": payload,
        }
    client = payload.get("client") if isinstance(payload.get("client"), dict) else {}
    return {
        "job_status": "success",
        "status": "success",
        "operation": XRAY_CLIENT_CREATE_OPERATION,
        "stage": "verify",
        "client_id": client.get("client_id") or payload.get("client_id"),
        "email": client.get("email") or payload.get("email"),
        "runtime_verified": True,
        "xray_client": payload,
    }


@xray_writer_guarded
def delete_xray_client(client_id: str, *, requested_by: str = "api") -> dict[str, Any]:
    blocked = _xray_managed_runtime_blocked("xray_client_delete")
    if blocked is not None:
        return {**blocked, "client_id": client_id}

    from fwrouter_api.services.xray_subscription_service import subscription_inventory_checkpoint_write_gate

    checkpoint_gate = subscription_inventory_checkpoint_write_gate()
    if checkpoint_gate.get("ok") is not True:
        code = str(checkpoint_gate.get("error_code") or "XRAY_GENERATION_CHECKPOINT_RECOVERY_REQUIRED")
        return {
            "ok": False,
            "status": "blocked",
            "stage": str(checkpoint_gate.get("stage") or "generation_recovery"),
            "client_id": client_id,
            "result": {
                "message": "A verified Xray generation recovery is required before deleting clients.",
                "error_code": code,
                "details": {"checkpoint": checkpoint_gate},
            },
        }

    local_cleanup: dict[str, Any] | None = None
    try:
        result = _xray_adapter().delete_client(client_id)
    except XrayAdapterError as exc:
        if exc.code != "XRAY_CLIENT_NOT_FOUND":
            raise
        local_delete = _tombstone_local_xray_subject(client_id)
        if not local_delete["deleted"]:
            result = XrayApplyResult(
                ok=True,
                message="Xray client delete noop.",
                details={
                    "stage": "noop",
                    "client_id": client_id,
                    "adapter_error": {
                        "code": exc.code,
                        "message": exc.message,
                        "details": exc.details,
                    },
                },
            )
        else:
            result = XrayApplyResult(
                ok=True,
                message="Stale Xray client entry deleted from FWRouter inventory.",
                details={
                    "stage": "local_inventory",
                    "client": local_delete["client"],
                    "adapter_error": {
                        "code": exc.code,
                        "message": exc.message,
                        "details": exc.details,
                    },
                },
            )
            local_cleanup = local_delete.get("cleanup")

    cleanup = {
        "subject_ids": [],
        "subjects_deleted": 0,
        "server_overrides_deleted": 0,
        "user_overrides_deleted": 0,
    }
    if result.ok:
        _sync_xray_inventory(requested_by)
        cleanup = cleanup_xray_client_projection(client_id)
        if local_cleanup:
            cleanup = {
                "subject_ids": list(
                    dict.fromkeys(
                        [*local_cleanup.get("subject_ids", []), *cleanup.get("subject_ids", [])]
                    )
                ),
                "subjects_deleted": int(local_cleanup.get("subjects_deleted") or 0)
                + int(cleanup.get("subjects_deleted") or 0),
                "server_overrides_deleted": int(local_cleanup.get("server_overrides_deleted") or 0)
                + int(cleanup.get("server_overrides_deleted") or 0),
                "user_overrides_deleted": int(local_cleanup.get("user_overrides_deleted") or 0)
                + int(cleanup.get("user_overrides_deleted") or 0),
            }
        materialize = _materialize_xray_runtime_bindings(requested_by=requested_by)
        if not materialize.get("ok"):
            payload = _xray_lifecycle_failure(
                operation=XRAY_CLIENT_DELETE_OPERATION,
                stage=str(materialize.get("stage") or "apply_runtime"),
                code=str(
                    materialize.get("error_code")
                    or (materialize.get("result") or {}).get("error_code")
                    or "XRAY_CLIENT_DELETE_MATERIALIZE_FAILED"
                ),
                message=str(
                    materialize.get("error_message")
                    or (materialize.get("result") or {}).get("message")
                    or "Xray client was deleted, but runtime bindings did not converge."
                ),
                client_id=client_id,
                details={"cleanup": cleanup, "materialize": _strip_raw_payload(materialize)},
            )
            write_operational_log(
                event_type="xray_client_delete_failed",
                level="warning",
                subject_id=f"xray:{client_id}",
                message=payload["result"]["message"],
                details=payload,
            )
            return payload
        client_details = result.details.get("client") if isinstance(result.details.get("client"), dict) else {}
        convergence = verify_xray_client_runtime_convergence(
            client_id=client_id,
            email=client_details.get("email"),
            expect_present=False,
        )
        if not convergence.get("ok"):
            payload = _xray_lifecycle_failure(
                operation=XRAY_CLIENT_DELETE_OPERATION,
                stage="verify",
                code="XRAY_CLIENT_DELETE_CONVERGENCE_FAILED",
                message="Xray client delete did not converge in effective runtime.",
                client_id=client_id,
                email=client_details.get("email"),
                details={"cleanup": cleanup, "convergence": convergence},
            )
            write_operational_log(
                event_type="xray_client_delete_failed",
                level="warning",
                subject_id=f"xray:{client_id}",
                message=payload["result"]["message"],
                details=payload,
            )
            return payload
        unlink_deleted_client(client_details)

    payload = {
        "ok": result.ok,
        "status": "success" if result.ok else "failed",
        "operation": XRAY_CLIENT_DELETE_OPERATION,
        "stage": str(result.details.get("stage") or ("completed" if result.ok else "reload")),
        "client_id": client_id,
        "requested_by": requested_by,
        "cleanup": cleanup,
        "result": {
            "message": result.message,
            "error_code": result.error_code,
            "details": _strip_raw_payload(result.details),
        },
    }
    write_operational_log(
        event_type="xray_client_deleted" if result.ok else "xray_client_delete_failed",
        level="info" if result.ok else "warning",
        subject_id=f"xray:{client_id}",
        message=result.message,
        details=payload,
    )
    noop = str(payload.get("stage") or "").lower() == "noop"
    if result.ok and not noop:
        write_audit_event(
            actor=requested_by,
            actor_attribution="caller_supplied",
            source="api",
            action="client_deleted",
            event_code="client.deleted",
            legacy_event_type="external_client.deleted",
            entity_type="external_client",
            entity_id=_xray_audit_entity_ref(client_id),
            previous_value={"exists": True},
            new_value={"exists": False},
            details={"cleanup_performed": bool(cleanup)},
        )
    elif not result.ok:
        write_operational_log(
            event_type="external_client.delete_failed",
            event_code="client.delete_failed",
            level="warning",
            message="External client delete failed.",
            details={"requested_by": requested_by, "result": "failed"},
        )
    return payload


def submit_xray_client_delete(client_id: str, *, requested_by: str = "api") -> dict[str, Any]:
    normalized = str(client_id or "").strip()
    manager = get_default_job_manager()
    lock_key = f"xray-client-delete:{normalized}"
    try:
        job = manager.create(
            XRAY_CLIENT_DELETE_JOB_TYPE,
            lock_key=lock_key,
            requested_by=requested_by,
            input_data={"client_id": normalized, "requested_by": requested_by},
        )
    except JobLockConflictError as exc:
        return {
            "ok": True,
            "status": "accepted",
            "stage": "existing_job",
            "job": exc.active_job,
            "result": {
                "message": "Xray client delete job is already running.",
                "error_code": None,
                "details": {"lock_key": lock_key},
            },
        }
    job = manager.start_job_and_wait(job["job_id"], timeout_seconds=1) or job
    return {
        "ok": True,
        "status": "accepted",
        "stage": "queued" if str(job.get("status")) == "queued" else "running",
        "job": job,
        "result": {
            "message": "Xray client delete accepted.",
            "error_code": None,
            "details": {"lock_key": lock_key},
        },
    }


def run_xray_client_delete_job(job: dict[str, Any]) -> dict[str, Any]:
    input_data = job.get("input") if isinstance(job.get("input"), dict) else {}
    payload = delete_xray_client(
        str(input_data.get("client_id") or ""),
        requested_by=str(input_data.get("requested_by") or job.get("requested_by") or "job"),
    )
    if not payload.get("ok"):
        error_payload = _xray_lifecycle_job_failure(
            payload,
            fallback_code="XRAY_DELETE_FAILED",
            fallback_message="Xray client delete failed.",
        )
        return {
            **error_payload,
            "xray_client": payload,
        }
    return {
        "job_status": "success",
        "status": "success",
        "operation": XRAY_CLIENT_DELETE_OPERATION,
        "stage": "verify",
        "client_id": payload.get("client_id"),
        "runtime_verified": True,
        "xray_client": payload,
    }


@xray_writer_guarded
def update_xray_client_alias(
    client_id: str,
    *,
    alias: str | None,
    requested_by: str = "api",
) -> dict[str, Any]:
    blocked = _xray_managed_runtime_blocked("xray_client_alias_update")
    if blocked is not None:
        return {**blocked, "client_id": client_id}

    previous_alias = _client_alias_map().get(client_id)
    audit_entity_ref = _xray_audit_entity_ref(client_id)
    safe_previous_alias = safe_human_label(previous_alias, entity_id=audit_entity_ref)
    safe_new_alias = safe_human_label(alias, entity_id=audit_entity_ref)
    result = _xray_adapter().update_client_alias(client_id, alias)
    _set_local_alias(client_id, alias)

    payload = {
        "ok": result.ok,
        "status": "success" if result.ok else "failed",
        "client": result.details.get("client"),
        "result": {
            "message": result.message,
            "error_code": result.error_code,
            "details": _strip_raw_payload(result.details),
        },
    }
    if result.ok:
        write_audit_event(
            actor=requested_by,
            actor_attribution="caller_supplied",
            source="api",
            action="alias_changed",
            event_code="client.alias_changed",
            legacy_event_type="xray_client_alias_updated",
            entity_type="external_client",
            entity_id=audit_entity_ref,
            previous_value={
                "alias_present": bool(str(previous_alias or "").strip()),
                **({"alias_label": safe_previous_alias} if safe_previous_alias else {}),
            },
            new_value={
                "alias_present": bool(str(alias or "").strip()),
                **({"alias_label": safe_new_alias} if safe_new_alias else {}),
            },
            details={
                "changed_fields": ["alias"],
                **({"entity_label": safe_new_alias} if safe_new_alias else {}),
            },
        )
    else:
        write_operational_log(
            event_type="xray_client_alias_update_failed",
            event_code="client.alias_update_failed",
            level="warning",
            subject_id=f"xray:{client_id}",
            message=result.message,
            details={**payload, "requested_by": requested_by},
        )
    return payload


@xray_writer_guarded
def reload_xray(*, requested_by: str = "api") -> dict[str, Any]:
    blocked = _xray_managed_runtime_blocked("xray_reload")
    if blocked is not None:
        return blocked

    materialized = _materialize_xray_runtime_bindings(requested_by=requested_by, force_reload=True)
    if not materialized["ok"]:
        return materialized
    payload = {
        "ok": True,
        "status": "success",
        "result": materialized["result"],
        "bindings_state": materialized["bindings_state"],
    }
    write_operational_log(
        event_type="xray_reloaded",
        level="info",
        message=str(materialized["result"]["message"]),
        details={**payload, "requested_by": requested_by},
    )
    return payload


@xray_writer_guarded
def sync_xray_subjects(*, requested_by: str = "api") -> dict[str, Any]:
    blocked = _xray_managed_runtime_blocked("xray_subject_sync")
    if blocked is not None:
        return blocked

    result = _sync_xray_inventory(requested_by)
    if result["ok"]:
        materialized = _materialize_xray_runtime_bindings(requested_by=requested_by)
    else:
        materialized = None
    materialize_ok = materialized is None or materialized.get("ok") is True
    ok = result["ok"] is True and materialize_ok
    payload = {
        "ok": ok,
        "status": "success" if ok else "failed",
        "sync": result,
    }
    if materialized is not None:
        payload["materialize"] = materialized
    if result.get("ok") is not True:
        payload["error_code"] = result.get("error_code") or "XRAY_INVENTORY_SYNC_FAILED"
        payload["error_message"] = result.get("error_message") or "Xray subject inventory sync failed."
    elif not materialize_ok:
        materialize_result = materialized.get("result") if isinstance(materialized.get("result"), dict) else {}
        payload["error_code"] = (
            materialized.get("error_code")
            or materialize_result.get("error_code")
            or "XRAY_BINDINGS_MATERIALIZE_FAILED"
        )
        payload["error_message"] = (
            materialized.get("error_message")
            or materialize_result.get("message")
            or "Xray inventory synced, but runtime bindings did not converge."
        )
    event_id = str(uuid4())
    workflow_id = current_event_context().get("workflow_id") or str(uuid4())
    causation_id = current_event_context().get("request_id") or workflow_id
    paired_details = {**payload, "requested_by": requested_by, "workflow_id": workflow_id, "causation_id": causation_id}
    write_operational_log(
        event_type="xray_subjects_synced" if ok else "xray_subjects_sync_failed",
        level="info" if ok else "warning",
        message="Xray subject sync completed." if ok else "Xray subject sync failed.",
        details=paired_details,
        event_id=event_id,
    )
    write_technical_log(
        component="xray",
        event_type="xray_subjects_synced" if ok else "xray_subjects_sync_failed",
        level="info" if ok else "warning",
        message="Xray subject sync completed." if ok else "Xray subject sync failed.",
        details=paired_details,
        event_id=event_id,
        workflow_id=workflow_id,
        causation_id=causation_id,
    )
    return payload


def xray_service_call(fn: Any, *args: Any, **kwargs: Any) -> tuple[bool, dict[str, Any]]:
    try:
        return True, fn(*args, **kwargs)
    except XrayAdapterError as exc:
        payload = {
            "ok": False,
            "status": "failed",
            "error": {
                "code": exc.code,
                "message": exc.message,
            },
            "details": exc.details,
        }
        write_technical_log(
            component="xray",
            event_type="xray_service_error",
            level="warning",
            message=exc.message,
            details=payload,
        )
        return False, payload
