from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, Field, model_validator

from fwrouter_api.jobs.manager import get_default_job_manager
from fwrouter_api.schemas import ApiResponse
from fwrouter_api.services.action_contract import (
    build_conflict_response,
    build_job_action_response,
)
from fwrouter_api.services.apply_orchestrator import INTENT_CLEAR_SUBJECT_USER_MODE, submit_apply_mutation
from fwrouter_api.services.jobs import JobLockConflictError
from fwrouter_api.services.subject_groups import resolve_xray_subscription_group_subject_ids
from fwrouter_api.services.subject_policy import (
    get_subject_with_effective_state,
    list_subjects_with_effective_state,
)
from fwrouter_api.services.subject_inventory import (
    ExternalSubjectConnectionAssignmentError,
    assign_external_subject_connection,
)
from fwrouter_api.services.subjects import SubjectAliasRejected, find_subject_by_ip, update_subject_alias
from fwrouter_api.services.subject_proxy_get import check_subject_proxy_get


router = APIRouter()


class SetSubjectModeRequest(BaseModel):
    mode: str
    actor_scope: str = "admin"
    requested_by: str | None = "api"
    run_now: bool = True


class SubjectSyncRequest(BaseModel):
    requested_by: str | None = "api"
    run_now: bool = True
    discover_docker: bool = True
    discover_host: bool = False
    discover_external_ingress: bool = False
    discover_external_ingress_providers: list[str] = Field(default_factory=list)
    discover_xray: bool = False
    include_all_external_ingress_peers: bool = False
    lan_clients: list[dict[str, Any]] = Field(default_factory=list)
    external_ingress_nodes: list[dict[str, Any]] = Field(default_factory=list)
    host_services: list[dict[str, Any]] = Field(default_factory=list)


class SetSubjectAliasRequest(BaseModel):
    alias: str | None = None
    requested_by: str | None = "api"
    expected_alias: str | None = None

    @model_validator(mode="before")
    @classmethod
    def validate_protected_alias(cls, values: object) -> object:
        if isinstance(values, dict) and "expected_alias" in values:
            if ("alias" not in values or set(values) - cls.model_fields.keys()
                    or any(values[key] is not None and not isinstance(values[key], str)
                           for key in ("alias", "expected_alias"))):
                raise ValueError("Protected alias changes require an alias and expected alias as strings or null.")
        return values


class SubjectProxyGetRequest(BaseModel):
    url: str | None = None
    timeout_ms: int = Field(default=10000, ge=1000, le=30000)


class ExternalSubjectConnectionAssignmentRequest(BaseModel):
    connection_id: str
    stable_key: str | None = None


def _client_ip_from_request(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for") or request.headers.get("x-real-ip") or ""
    if forwarded:
        return forwarded.split(",", 1)[0].strip()
    client = request.client
    return str(client.host).strip() if client and client.host else ""


@router.get("/subjects", response_model=ApiResponse, summary='List Subjects')
def list_subjects_endpoint(
    subject_type: str | None = None,
    is_active: bool | None = None,
    include_deleted: bool = False,
    limit: int = Query(default=100, ge=1, le=500),
) -> ApiResponse:
    subjects = list_subjects_with_effective_state(
        subject_type=subject_type,
        is_active=is_active,
        include_deleted=include_deleted,
        limit=limit,
    )
    return ApiResponse(ok=True, data={"subjects": subjects})


@router.get("/subjects/{subject_id}", response_model=ApiResponse, summary='Get Subject Details')
def get_subject_endpoint(subject_id: str) -> ApiResponse:
    subject = get_subject_with_effective_state(subject_id)

    if subject is None:
        return ApiResponse(
            ok=False,
            data={},
            error={
                "code": "SUBJECT_NOT_FOUND",
                "message": f"Subject not found: {subject_id}",
            },
        )

    return ApiResponse(ok=True, data={"subject": subject})


@router.put("/subjects/{subject_id}/external-connection", response_model=ApiResponse, summary='Assign External Subject Connection')
def assign_external_subject_connection_endpoint(
    subject_id: str,
    request: ExternalSubjectConnectionAssignmentRequest,
) -> ApiResponse:
    try:
        subject = assign_external_subject_connection(subject_id, request.connection_id, request.stable_key)
    except ExternalSubjectConnectionAssignmentError as exc:
        return ApiResponse(ok=False, data={}, error={
            "code": exc.code,
            "message": "External client connection assignment was not accepted.",
        })
    return ApiResponse(ok=True, data={"subject": subject})


@router.post("/subjects/{subject_id}/proxy-get-check", response_model=ApiResponse, summary='Check Subject Proxy Access')
def subject_proxy_get_check_endpoint(subject_id: str, payload: SubjectProxyGetRequest) -> ApiResponse:
    result = check_subject_proxy_get(subject_id=subject_id, url=payload.url or "https://www.gstatic.com/generate_204", timeout_ms=payload.timeout_ms)
    return ApiResponse(ok=result.get("status") == "success", data={"proxy_get": result})


@router.get("/ui/whoami", response_model=ApiResponse, summary='Identify the UI Client')
def get_ui_whoami_endpoint(request: Request) -> ApiResponse:
    client_ip = _client_ip_from_request(request)
    matched_subject = find_subject_by_ip(client_ip)
    subject = (
        get_subject_with_effective_state(str(matched_subject["subject_id"]))
        if matched_subject is not None
        else None
    )
    return ApiResponse(
        ok=True,
        data={
            "whoami": {
                "client_ip": client_ip,
                "subject": subject,
            }
        },
    )


@router.patch("/subjects/{subject_id}/alias", response_model=ApiResponse, summary='Set Subject Alias')
def set_subject_alias_endpoint(subject_id: str, request: SetSubjectAliasRequest) -> ApiResponse:
    try:
        subject = update_subject_alias(
            subject_id,
            request.alias,
            requested_by=request.requested_by or "api",
            **request.model_dump(include={"expected_alias"}, exclude_unset=True),
        )
    except SubjectAliasRejected as exc:
        return ApiResponse(ok=False, data={}, error={"code": str(exc), "message": "Reload the device before renaming."})
    if subject is None:
        return ApiResponse(
            ok=False,
            data={},
            error={
                "code": "SUBJECT_NOT_FOUND",
                "message": f"Subject not found: {subject_id}",
            },
        )
    return ApiResponse(ok=True, data={"subject": subject})


@router.post("/subjects/{subject_id}/mode", response_model=ApiResponse, summary='Set Subject Mode')
def set_subject_mode_endpoint(subject_id: str, request: SetSubjectModeRequest) -> ApiResponse:
    intent = (
        "set_subject_user_mode"
        if request.actor_scope == "user"
        else "set_subject_admin_mode"
    )
    subject_ids = resolve_xray_subscription_group_subject_ids(subject_id)
    payload: dict[str, Any]
    if subject_ids:
        payload = {"subject_id": subject_id, "subject_ids": subject_ids, "mode": request.mode}
    else:
        payload = {"subject_id": subject_id, "mode": request.mode}

    try:
        job = submit_apply_mutation(
            intent=intent,
            payload=payload,
            requested_by=request.requested_by or "api",
            run_now=request.run_now,
        )
    except JobLockConflictError as exc:
        return build_conflict_response(exc)

    return build_job_action_response(job, result_key="subject_mode")


@router.delete("/subjects/{subject_id}/mode", response_model=ApiResponse, summary='Clear Subject User Mode')
def clear_subject_user_mode_endpoint(
    subject_id: str,
    requested_by: str | None = "api",
    run_now: bool = True,
) -> ApiResponse:
    try:
        job = submit_apply_mutation(
            intent=INTENT_CLEAR_SUBJECT_USER_MODE,
            payload={"subject_id": subject_id},
            requested_by=requested_by or "api",
            run_now=run_now,
        )
    except JobLockConflictError as exc:
        return build_conflict_response(exc)

    return build_job_action_response(job, result_key="subject_mode")


@router.post("/subjects/sync", response_model=ApiResponse, summary='Synchronize Subject Inventory')
def sync_subject_inventory_endpoint(request: SubjectSyncRequest) -> ApiResponse:
    manager = get_default_job_manager()
    input_data = {
        "discover_docker": request.discover_docker,
        "discover_host": request.discover_host,
        "discover_external_ingress": request.discover_external_ingress,
        "discover_external_ingress_providers": request.discover_external_ingress_providers,
        "discover_xray": request.discover_xray,
        "include_all_external_ingress_peers": request.include_all_external_ingress_peers,
        "lan_clients": request.lan_clients,
        "external_ingress_nodes": request.external_ingress_nodes,
        "host_services": request.host_services,
    }

    try:
        job = manager.create(
            "subject_inventory_sync",
            lock_key="subject_inventory_sync",
            requested_by=request.requested_by,
            input_data=input_data,
        )
    except JobLockConflictError as exc:
        return build_conflict_response(exc)

    if request.run_now:
        job = manager.start_job_and_wait(job["job_id"]) or job

    return ApiResponse(ok=True, data={"job": job})
