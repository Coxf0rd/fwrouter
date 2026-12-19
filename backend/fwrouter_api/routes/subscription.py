from __future__ import annotations

import re
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query
from pydantic import BaseModel, Field

from fwrouter_api.jobs.manager import get_default_job_manager
from fwrouter_api.schemas import ApiResponse
from fwrouter_api.services.jobs import JobLockConflictError
from fwrouter_api.services.subscription_pipeline import apply_subscription_import_result
from fwrouter_api.services.subscription_refresh_job import (
    SUBSCRIPTION_REFRESH_LOCK_KEY,
    SUBSCRIPTION_REFRESH_OPERATION,
    SUBSCRIPTION_REFRESH_STAGES,
    SUBSCRIPTION_SOURCE_DELETE_OPERATION,
    register_subscription_refresh_handler,
)
from fwrouter_api.services.subscription import (
    DELETE_JOB_ID,
    compact_subscription_metadata,
    get_subscription_state,
    refresh_subscription_inventory_batch,
    redact_subscription_public_value,
    save_subscription_url,
    validate_subscription_url,
)


router = APIRouter()

def _redact_subscription_state(state: dict[str, Any] | None) -> dict[str, Any] | None:
    if state is None:
        return None

    public = dict(state)
    public["url_saved"] = bool(public.get("url"))
    public.pop("url", None)

    metadata = public.get("metadata")
    if isinstance(metadata, dict):
        public["metadata"] = compact_subscription_metadata(metadata, redact_urls=True)

    from fwrouter_api.services.provider_managed import provider_projection
    public["provider_managed"] = provider_projection()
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


def _redact_refresh_response(refresh_result: dict[str, Any]) -> dict[str, Any]:
    public = dict(refresh_result)
    public["validation"] = _redact_validation(public.get("validation"))
    public["state"] = _redact_subscription_state(public.get("state"))
    public["refresh"] = _redact_adapter_refresh(public.get("refresh"))
    return redact_subscription_public_value(public)


def _redact_batch_response(batch_result: dict[str, Any]) -> dict[str, Any]:
    public = dict(batch_result)
    public["state"] = _redact_subscription_state(public.get("state"))
    batch = dict(public.get("batch") or {})
    items: list[dict[str, Any]] = []
    for index, item in enumerate(batch.get("items") or [], start=1):
        item_public = dict(item)
        item_public["url_index"] = index
        item_public["url_saved"] = bool(item_public.get("url"))
        item_public.pop("url", None)
        item_public["refresh"] = _redact_adapter_refresh(item_public.get("refresh"))
        items.append(item_public)
    batch["items"] = items
    public["batch"] = batch
    return redact_subscription_public_value(public)


def _redact_batch_apply_response(apply_result: dict[str, Any]) -> dict[str, Any]:
    public = dict(apply_result)
    refresh = public.get("refresh")
    public["refresh"] = (
        _redact_batch_response(refresh)
        if isinstance(refresh, dict) and isinstance(refresh.get("batch"), dict)
        else _redact_refresh_response(refresh or {})
    )
    return redact_subscription_public_value(public)


def _same_refresh_scope(job: dict[str, Any], source_ref: str | None) -> bool:
    if str(job.get("job_type") or "") != SUBSCRIPTION_REFRESH_OPERATION:
        return False
    payload = job.get("input") if isinstance(job.get("input"), dict) else {}
    active_ref = str(payload.get("source_ref") or "").strip() or None
    return active_ref == source_ref



class SubscriptionUrlRequest(BaseModel):
    url: str = Field(default="")
    urls: list[str] | None = None
    metadata: dict[str, Any] | None = None
    requested_by: str | None = "api"


@router.get("/subscription", response_model=ApiResponse, summary='Get Subscription')
def get_subscription_endpoint() -> ApiResponse:
    state = get_subscription_state()
    return ApiResponse(ok=True, data={"subscription": _redact_subscription_state(state)})


@router.post("/subscription/validate", response_model=ApiResponse, summary='Validate Subscription')
def validate_subscription_endpoint(request: SubscriptionUrlRequest) -> ApiResponse:
    validation = validate_subscription_url(request.url)

    return ApiResponse(
        ok=validation["valid"],
        data={"validation": _redact_validation(validation)},
        error=(
            {
                "code": validation["error"]["code"],
                "message": validation["error"]["message"],
            }
            if not validation["valid"]
            else None
        ),
    )


@router.post(
    "/subscription",
    response_model=ApiResponse,
    summary="Save subscription settings or import a batch",
    description="With url, validates and saves the subscription source without starting a refresh. With urls, refreshes the submitted inventory and applies the resulting runtime configuration; this can change active servers or runtime state.",
)
def save_subscription_endpoint(request: SubscriptionUrlRequest) -> ApiResponse:
    if request.urls is not None:
        import_result = refresh_subscription_inventory_batch(
            request.urls,
            metadata=request.metadata,
            requested_by=request.requested_by or "api",
        )
        result = apply_subscription_import_result(import_result)
        refresh_public = _redact_batch_response(result.get("refresh") or import_result)
        apply_public = _redact_batch_apply_response(result)
        return ApiResponse(
            ok=result["ok"],
            data={
                "subscription": _redact_subscription_state((result.get("refresh") or import_result).get("state")),
                "refresh": apply_public,
                "batch": refresh_public.get("batch"),
                "refresh_started": False,
                "candidate": apply_public.get("candidate"),
                "config_validation": apply_public.get("config_validation"),
                "promoted": bool(result.get("promoted")),
                "container_restarted": bool(result.get("container_restarted")),
                "applied": bool(result.get("applied")),
                "auto_select": result.get("auto_select"),
            },
            error=redact_subscription_public_value(result.get("error")) if not result["ok"] else None,
        )

    result = save_subscription_url(
        request.url,
        metadata=request.metadata,
        requested_by=request.requested_by or "api",
    )

    validation = result["validation"]

    return ApiResponse(
        ok=result["saved"],
        data={
            "subscription": _redact_subscription_state(result["state"]),
            "validation": _redact_validation(validation),
            "refresh_started": False,
        },
        error=(
            {
                "code": validation["error"]["code"],
                "message": validation["error"]["message"],
            }
            if not result["saved"]
            else None
        ),
    )

@router.post(
    "/subscription/refresh",
    response_model=ApiResponse,
    summary="Start a subscription refresh job",
    description=(
        "Starts a background job. HTTP 200 acknowledges the request and does not confirm "
        "successful runtime application. Use data.job_id with GET /api/v2/jobs/{job_id}."
    ),
    responses={200: {
        "description": (
            "A new job (accepted=true), a reused job (already_running=true), or an "
            "HTTP 200 business conflict (ok=false, SUBSCRIPTION_OPERATION_IN_PROGRESS)."
        ),
        "content": {"application/json": {
            "schema": {
                "properties": {
                    "data": {
                        "type": "object",
                        "required": ["accepted", "already_running"],
                        "properties": {
                            "job_id": {
                                "type": "string",
                                "description": "Job identifier on acceptance or reuse.",
                            },
                            "accepted": {"type": "boolean"},
                            "already_running": {"type": "boolean"},
                        },
                    },
                },
            },
            "examples": {
                "accepted": {"value": {"ok": True, "data": {
                    "job_id": "example-job-id", "accepted": True, "already_running": False,
                    "status": "running",
                }}},
                "already-running": {"value": {"ok": True, "data": {
                    "job_id": "example-job-id", "accepted": False, "already_running": True,
                    "status": "running",
                }}},
                "conflict": {"value": {"ok": False, "data": {
                    "accepted": False, "already_running": True,
                }, "error": {
                    "code": "SUBSCRIPTION_OPERATION_IN_PROGRESS",
                    "message": "A different subscription operation is already running. Try again when it finishes.",
                }}},
            },
        }},
    }},
)
def refresh_subscription_endpoint() -> ApiResponse:
    manager = get_default_job_manager()
    register_subscription_refresh_handler(manager)
    try:
        job = manager.create(
            SUBSCRIPTION_REFRESH_OPERATION,
            lock_key=SUBSCRIPTION_REFRESH_LOCK_KEY,
            requested_by="api.subscription.refresh",
            input_data={"operation": SUBSCRIPTION_REFRESH_OPERATION},
        )
        job = manager.start_job(job["job_id"]) or job
        accepted = True
        already_running = False
    except JobLockConflictError as exc:
        job = exc.active_job
        if not _same_refresh_scope(job, None):
            return ApiResponse(
                ok=False,
                data={"accepted": False, "already_running": True, "operation": SUBSCRIPTION_REFRESH_OPERATION},
                error={"code": "SUBSCRIPTION_OPERATION_IN_PROGRESS", "message": "A different subscription operation is already running. Try again when it finishes."},
            )
        accepted = False
        already_running = True

    return ApiResponse(
        ok=True,
        data={
            "accepted": accepted,
            "already_running": already_running,
            "status": job.get("status"),
            "job": job,
            "job_id": job.get("job_id"),
            "operation": SUBSCRIPTION_REFRESH_OPERATION,
            "stages": SUBSCRIPTION_REFRESH_STAGES,
            "refresh_started": True,
        },
    )


@router.post(
    "/subscription/sources/{source_ref}/refresh",
    response_model=ApiResponse,
    summary="Refresh a saved subscription source",
    description="Accepts a source-scoped refresh job and returns its job_id. The HTTP response acknowledges or reuses work; it does not confirm successful runtime application. Inspect the job through GET /api/v2/jobs/{job_id}.",
)
def refresh_subscription_source_endpoint(source_ref: str) -> ApiResponse:
    if re.fullmatch(r"src:[0-9a-f]{64}", source_ref or "") is None:
        return ApiResponse(
            ok=False,
            data={"accepted": False, "operation": SUBSCRIPTION_REFRESH_OPERATION},
            error={"code": "SUBSCRIPTION_SOURCE_REF_INVALID", "message": "Subscription source reference is invalid."},
        )
    manager = get_default_job_manager()
    register_subscription_refresh_handler(manager)
    try:
        job = manager.create(
            SUBSCRIPTION_REFRESH_OPERATION,
            lock_key=SUBSCRIPTION_REFRESH_LOCK_KEY,
            requested_by="api.subscription.source.refresh",
            input_data={"operation": SUBSCRIPTION_REFRESH_OPERATION, "source_ref": source_ref},
        )
        job = manager.start_job(job["job_id"]) or job
        accepted = True
        already_running = False
    except JobLockConflictError as exc:
        job = exc.active_job
        if not _same_refresh_scope(job, source_ref):
            return ApiResponse(
                ok=False,
                data={"accepted": False, "already_running": True, "operation": SUBSCRIPTION_REFRESH_OPERATION, "source_ref": source_ref},
                error={"code": "SUBSCRIPTION_OPERATION_IN_PROGRESS", "message": "A different subscription operation is already running. Try again when it finishes."},
            )
        accepted = False
        already_running = True
    return ApiResponse(
        ok=True,
        data={
            "accepted": accepted,
            "already_running": already_running,
            "status": job.get("status"),
            "job": job,
            "job_id": job.get("job_id"),
            "operation": SUBSCRIPTION_REFRESH_OPERATION,
            "source_ref": source_ref,
            "stages": SUBSCRIPTION_REFRESH_STAGES,
            "refresh_started": True,
        },
    )


class SubscriptionVpnAutoExclusiveRequest(BaseModel):
    enabled: bool


@router.post(
    "/subscription/sources/{source_ref}/vpn-auto-exclusive",
    response_model=ApiResponse,
    summary="Set VPN Auto exclusivity for a subscription source",
    description="Queues a source-scoped operation to enable or disable its exclusive VPN Auto behavior. The response includes a job_id; check its status with GET /api/v2/jobs/{job_id}.",
)
def set_subscription_vpn_auto_exclusive_endpoint(
    source_ref: str,
    request: SubscriptionVpnAutoExclusiveRequest,
) -> ApiResponse:
    from fwrouter_api.services.subscription_vpn_auto_exclusive_job import (
        VPN_AUTO_EXCLUSIVE_OPERATION,
    )

    if re.fullmatch(r"src:[0-9a-f]{64}", source_ref or "") is None:
        return ApiResponse(
            ok=False,
            data={"accepted": False, "operation": VPN_AUTO_EXCLUSIVE_OPERATION},
            error={"code": "SUBSCRIPTION_SOURCE_REF_INVALID", "message": "Subscription source reference is invalid."},
        )
    manager = get_default_job_manager()
    register_subscription_refresh_handler(manager)
    payload = {"source_ref": source_ref, "enabled": bool(request.enabled)}
    try:
        job = manager.create(
            VPN_AUTO_EXCLUSIVE_OPERATION,
            lock_key=SUBSCRIPTION_REFRESH_LOCK_KEY,
            requested_by="api.subscription.vpn_auto_exclusive",
            input_data=payload,
        )
        job = manager.start_job(job["job_id"]) or job
    except JobLockConflictError as exc:
        job = exc.active_job
        active_input = job.get("input") if isinstance(job.get("input"), dict) else {}
        if (
            job.get("job_type") == VPN_AUTO_EXCLUSIVE_OPERATION
            and str(active_input.get("source_ref") or "") == source_ref
            and bool(active_input.get("enabled")) == bool(request.enabled)
        ):
            return ApiResponse(
                ok=True,
                data={
                    "accepted": False,
                    "already_running": True,
                    "job": job,
                    "job_id": job.get("job_id"),
                    "operation": VPN_AUTO_EXCLUSIVE_OPERATION,
                    "source_ref": source_ref,
                },
            )
        return ApiResponse(
            ok=False,
            data={"accepted": False, "already_running": True, "operation": VPN_AUTO_EXCLUSIVE_OPERATION},
            error={"code": "SUBSCRIPTION_OPERATION_IN_PROGRESS", "message": "A conflicting subscription operation is running."},
        )
    return ApiResponse(
        ok=True,
        data={
            "accepted": True,
            "already_running": False,
            "job": job,
            "job_id": job.get("job_id"),
            "operation": VPN_AUTO_EXCLUSIVE_OPERATION,
            "source_ref": source_ref,
            "enabled": bool(request.enabled),
        },
    )


@router.delete(
    "/subscription/sources/{source_ref}",
    response_model=ApiResponse,
    summary="Delete a saved subscription source",
    description="Queues source deletion and the related inventory/runtime reconciliation. The response includes a job_id; deletion is not complete until that job finishes successfully.",
)
def delete_subscription_source_endpoint(
    source_ref: str, resume_job_id: Annotated[list[str] | None, Query()] = None,
) -> ApiResponse:
    if re.fullmatch(r"src:[0-9a-f]{64}", source_ref or "") is None:
        return ApiResponse(
            ok=False,
            data={"accepted": False, "operation": SUBSCRIPTION_SOURCE_DELETE_OPERATION},
            error={"code": "SUBSCRIPTION_SOURCE_REF_INVALID", "message": "Subscription source reference is invalid."},
        )
    inputs = {"source_ref": source_ref}
    if resume_job_id is not None:
        # Keep duplicate parameters visible. Never downgrade a bad resume to a fresh deletion.
        if len(resume_job_id) != 1 or not DELETE_JOB_ID.fullmatch(resume_job_id[0]):
            return ApiResponse(
                ok=False,
                data={"accepted": False, "operation": SUBSCRIPTION_SOURCE_DELETE_OPERATION},
                error={"code": "SUBSCRIPTION_DELETE_RESUME_INVALID", "message": "Expected one deletion job ID."},
            )
        inputs["resume_job_id"] = resume_job_id[0]
    manager = get_default_job_manager()
    register_subscription_refresh_handler(manager)
    try:
        job = manager.create(
            SUBSCRIPTION_SOURCE_DELETE_OPERATION,
            lock_key=SUBSCRIPTION_REFRESH_LOCK_KEY,
            requested_by="api.subscription.source.delete",
            input_data=inputs,
        )
        job = manager.start_job(job["job_id"]) or job
    except JobLockConflictError:
        return ApiResponse(
            ok=False,
            data={"accepted": False, "already_running": True, "operation": SUBSCRIPTION_SOURCE_DELETE_OPERATION},
            error={"code": "SUBSCRIPTION_OPERATION_IN_PROGRESS", "message": "A subscription refresh or source operation is already running. Try again when it finishes."},
        )
    stages = ["intent", "inventory", "prepare", "validate", "apply_runtime", "verify"]
    return ApiResponse(
        ok=True,
        data={
            "accepted": True,
            "already_running": False,
            "status": job.get("status"),
            "job": job,
            "job_id": job.get("job_id"),
            "operation": SUBSCRIPTION_SOURCE_DELETE_OPERATION,
            "source_ref": source_ref,
            "stages": stages,
        },
    )


class ProviderOperationRequest(BaseModel):
    action: Literal["enable", "disable", "refresh", "switch", "protocol", "preferences"]
    member_id: str | None = Field(default=None, pattern=r"^[0-9]{1,18}$")
    location_id: str | None = Field(default=None, pattern=r"^[0-9]{1,18}$")
    protocol: str | None = Field(default=None, pattern=r"^[a-z0-9_-]{1,32}$")
    auto: bool | None = None
    priority: int | None = Field(default=None, ge=-1, le=5)
    expected_revision: int | None = Field(default=None, ge=1)


@router.post(
    "/subscription/sources/{source_ref}/provider",
    response_model=ApiResponse,
    summary="Run a provider operation",
    description="Queues an operation for the configured provider integration. Depending on action, it may call the provider API or change the selected member, protocol, or preferences. The response includes a job_id for status lookup.",
)
def provider_operation_endpoint(source_ref: str, request: ProviderOperationRequest) -> ApiResponse:
    from fwrouter_api.services.provider_jobs import PROVIDER_OPERATION, register_provider_handler
    from fwrouter_api.services.subscription import _subscription_url_for_source_ref
    from fwrouter_api.services.provider_managed import binding_for
    if re.fullmatch(r"src:[0-9a-f]{64}", source_ref or "") is None or not _subscription_url_for_source_ref(source_ref):
        return ApiResponse(ok=False, error={"code": "SUBSCRIPTION_SOURCE_NOT_FOUND", "message": "Saved source not found."})
    if request.action in {"switch", "preferences"} and request.member_id is None:
        return ApiResponse(ok=False, error={"code": "PROVIDER_MEMBER_REQUIRED", "message": "Provider member is required."})
    manager = get_default_job_manager()
    register_provider_handler(manager)
    payload = {"source_ref": source_ref, **request.model_dump(exclude_none=True)}
    binding = binding_for(source_ref)
    if binding and "expected_revision" not in payload:
        payload["expected_revision"] = binding["binding_revision"]
    try:
        job = manager.create(PROVIDER_OPERATION, lock_key=SUBSCRIPTION_REFRESH_LOCK_KEY,
                             requested_by="api.subscription.provider", input_data=payload)
        job = manager.start_job(job["job_id"]) or job
    except JobLockConflictError as exc:
        if exc.active_job.get("job_type") == PROVIDER_OPERATION and exc.active_job.get("input") == payload:
            return ApiResponse(ok=True, data={"accepted": False, "already_running": True, "job": exc.active_job, "job_id": exc.active_job["job_id"]})
        return ApiResponse(ok=False, error={"code": "SUBSCRIPTION_OPERATION_IN_PROGRESS", "message": "A conflicting subscription operation is running."})
    return ApiResponse(ok=True, data={"accepted": True, "already_running": False, "job": job, "job_id": job["job_id"], "operation": PROVIDER_OPERATION})


class ProviderConfigurationRequest(BaseModel):
    enabled: bool | None = None
    provider_id: str | None = None
    # Never put the credential in model dumps/jobs. Service validates with a safe
    # error so request validation cannot reflect invalid secret input in HTTP 422.
    api_key: Any = Field(default=None, exclude=True, repr=False)
    resource_id: Any = None
    protocol: str | None = None
    allow_automatic_member_switch: bool | None = None
    expected_revision: int | None = Field(default=None, ge=1)


def _provider_configuration_error(exc: Exception) -> ApiResponse:
    from fwrouter_api.adapters.provider_base import ProviderError
    code = exc.code if isinstance(exc, ProviderError) else "PROVIDER_OPERATION_FAILED"
    return ApiResponse(ok=False, error={"code": code, "message": code})


@router.post(
    "/subscription/sources/{source_ref}/provider/configuration",
    response_model=ApiResponse,
    summary="Update provider configuration",
    description="Updates the provider binding for a saved subscription source. An optional api_key replaces the stored provider credential and is excluded from response serialization.",
)
def provider_configuration_endpoint(source_ref: str, request: ProviderConfigurationRequest) -> ApiResponse:
    from fwrouter_api.services.provider_managed import save_provider_configuration
    try:
        if re.fullmatch(r"src:[0-9a-f]{64}", source_ref or "") is None:
            return ApiResponse(ok=False, error={"code": "SUBSCRIPTION_SOURCE_NOT_FOUND", "message": "Saved source not found."})
        binding = save_provider_configuration(source_ref, enabled=request.enabled, provider_id=request.provider_id,
            api_key=request.api_key, resource_id=request.resource_id, protocol=request.protocol,
            allow_automatic_member_switch=request.allow_automatic_member_switch,
            expected_revision=request.expected_revision)
        return ApiResponse(ok=True, data={"binding": binding})
    except Exception as exc:
        return _provider_configuration_error(exc)


@router.post(
    "/subscription/sources/{source_ref}/provider/configs",
    response_model=ApiResponse,
    summary="Discover provider configurations",
    description="Performs a bounded read-only discovery request to the configured provider and returns safe configuration identifiers and labels.",
)
def provider_configs_endpoint(source_ref: str) -> ApiResponse:
    from fwrouter_api.services.provider_managed import discover_provider_configs
    try:
        return ApiResponse(ok=True, data=discover_provider_configs(source_ref))
    except Exception as exc:
        return _provider_configuration_error(exc)
