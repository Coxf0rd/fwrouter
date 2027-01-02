from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Query
from pydantic import BaseModel, Field

from fwrouter_api.jobs.manager import get_default_job_manager
from fwrouter_api.schemas import ApiResponse
from fwrouter_api.services.api_client_attribution import redact_http_attribution
from fwrouter_api.services.action_contract import build_conflict_response
from fwrouter_api.services.jobs import (
    JobLockConflictError,
    get_job,
    list_jobs,
)
from fwrouter_api.services.subscription_refresh_job import (
    SUBSCRIPTION_REFRESH_LOCK_KEY,
    SUBSCRIPTION_REFRESH_OPERATION,
    register_subscription_refresh_handler,
)


router = APIRouter()


def _safe_response(**values: Any) -> ApiResponse:
    response = ApiResponse(**values)
    return ApiResponse.model_validate(redact_http_attribution(response.model_dump(mode="json")))

SAFE_API_JOB_TYPES = {
    "noop",
    "runtime_probe",
    "apply_dry_run",
    SUBSCRIPTION_REFRESH_OPERATION,
    "jobs_retention_cleanup",
    "server_ping_sweep",
}


def _job_error_payload(job: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(job, dict) or job.get("status") != "failed":
        return None
    result = job.get("result") if isinstance(job.get("result"), dict) else {}
    global_fixed = result.get("global_fixed_server") if isinstance(result.get("global_fixed_server"), dict) else {}
    return {
        "code": result.get("error_code") or global_fixed.get("error_code") or job.get("error_code"),
        "message": result.get("error_message") or global_fixed.get("error_message") or job.get("error_message"),
        "operation": result.get("operation"),
        "stage": result.get("stage") or global_fixed.get("stage"),
        "source": result.get("source"),
        "entity": result.get("entity"),
        "client_id": result.get("client_id") or global_fixed.get("client_id"),
        "email": result.get("email") or global_fixed.get("email"),
        "server_id": result.get("server_id") or global_fixed.get("server_id"),
        "job_id": job.get("job_id"),
        "job_type": job.get("job_type"),
    }


class CreateJobRequest(BaseModel):
    job_type: str
    lock_key: str | None = None
    requested_by: str | None = "api"
    input_data: dict[str, Any] | None = Field(default=None)
    run_now: bool = False


@router.get(
    "/jobs",
    response_model=ApiResponse,
    summary="List recent background jobs",
    description=(
        "Read recent job records, optionally filtered by job type or status. "
        "view=summary reads persisted IDs, operation names, statuses and creation times "
        "without expiring stale jobs or returning job inputs, outputs or attribution."
    ),
)
def list_recent_jobs(
    limit: int = Query(default=50, ge=1, le=200),
    job_type: str | None = None,
    status: str | None = None,
    view: Literal["full", "summary"] = "full",
) -> ApiResponse:
    if view == "summary":
        jobs = list_jobs(limit=limit, job_type=job_type, status=status, summary=True)
        return _safe_response(ok=True, data={"view": "summary", "jobs": jobs})
    jobs = list_jobs(limit=limit, job_type=job_type, status=status)
    return _safe_response(ok=True, data={"jobs": jobs})


@router.post(
    "/jobs",
    response_model=ApiResponse,
    summary="Queue a background job",
    description=(
        "Creates a job record. With run_now=false, it remains queued; use POST "
        "/api/v2/jobs/{job_id}/run to start it. run_now=true starts it immediately and waits for completion. "
        "Use GET /api/v2/jobs/{job_id} to inspect its recorded state."
    ),
    openapi_extra={
        "requestBody": {
            "content": {
                "application/json": {
                    "examples": {
                        "queue_refresh": {
                            "summary": "Queue a subscription refresh",
                            "description": "Creates background work when submitted; run_now=false does not wait for completion.",
                            "value": {
                                "job_type": "subscription_refresh",
                                "requested_by": "swagger-example",
                                "run_now": False,
                            },
                        },
                    },
                },
            },
        },
    },
    responses={
        "200": {
            "content": {
                "application/json": {
                    "examples": {
                        "queued_job": {
                            "summary": "Queued subscription refresh",
                            "value": {
                                "ok": True,
                                "data": {
                                    "job": {
                                        "job_id": "example-job-id",
                                        "job_type": "subscription_refresh",
                                        "status": "queued",
                                    },
                                    "status": "queued",
                                    "error": None,
                                },
                                "error": None,
                            },
                        },
                    },
                },
            },
        },
    },
)
def create_job_endpoint(request: CreateJobRequest) -> ApiResponse:
    if request.job_type not in SAFE_API_JOB_TYPES:
        return _safe_response(
            ok=False,
            data={},
            error={
                "code": "JOB_TYPE_NOT_ALLOWED",
                "message": f"Job type is not allowed through API: {request.job_type}",
            },
        )

    if (
        request.job_type == "jobs_retention_cleanup"
        and (request.input_data or {}).get("dry_run") is False
    ):
        return _safe_response(
            ok=False,
            data={},
            error={
                "code": "JOB_TYPE_NOT_ALLOWED",
                "message": "jobs_retention_cleanup can only run as dry_run through generic Jobs API.",
            },
        )

    if (
        request.job_type == "server_ping_sweep"
        and (request.input_data or {}).get("update_state") is True
    ):
        return _safe_response(
            ok=False,
            data={},
            error={
                "code": "JOB_TYPE_NOT_ALLOWED",
                "message": "server_ping_sweep can only run as dry-run through generic Jobs API.",
            },
        )

    manager = get_default_job_manager()
    lock_key = request.lock_key
    if request.job_type == SUBSCRIPTION_REFRESH_OPERATION:
        register_subscription_refresh_handler(manager)
        lock_key = SUBSCRIPTION_REFRESH_LOCK_KEY

    try:
        job = manager.create(
            request.job_type,
            lock_key=lock_key,
            requested_by=request.requested_by,
            input_data=request.input_data,
        )
    except JobLockConflictError as exc:
        return build_conflict_response(exc)

    if request.run_now:
        job = manager.start_job_and_wait(job["job_id"]) or job

    return _safe_response(
        ok=True,
        data={
            "job": job,
            "status": job.get("status"),
            "error": _job_error_payload(job),
        },
    )


@router.get("/jobs/{job_id}", response_model=ApiResponse, summary='Get Job Detail')
def get_job_detail(job_id: str) -> ApiResponse:
    job = get_job(job_id)

    if job is None:
        return _safe_response(
            ok=False,
            data={},
            error={
                "code": "JOB_NOT_FOUND",
                "message": f"Job not found: {job_id}",
            },
        )

    return _safe_response(
        ok=True,
        data={
            "job": job,
            "status": job.get("status"),
            "error": _job_error_payload(job),
        },
    )


@router.post(
    "/jobs/{job_id}/run",
    response_model=ApiResponse,
    summary="Run a queued job",
    description="Starts the specified eligible queued job and waits for its result. Some job types are restricted to the API-safe allowlist.",
)
def run_job_endpoint(job_id: str) -> ApiResponse:
    manager = get_default_job_manager()
    job = manager.get_job(job_id)

    if job is None:
        return _safe_response(
            ok=False,
            data={},
            error={
                "code": "JOB_NOT_FOUND",
                "message": f"Job not found: {job_id}",
            },
        )

    if job["job_type"] not in SAFE_API_JOB_TYPES:
        return _safe_response(
            ok=False,
            data={"job": job},
            error={
                "code": "JOB_TYPE_NOT_ALLOWED",
                "message": f"Job type is not allowed through API: {job['job_type']}",
            },
        )

    if job["job_type"] == SUBSCRIPTION_REFRESH_OPERATION:
        register_subscription_refresh_handler(manager)

    if job["job_type"] == "jobs_retention_cleanup":
        input_data = job.get("input") or {}
        if input_data.get("dry_run") is False:
            return _safe_response(
                ok=False,
                data={"job": job},
                error={
                    "code": "JOB_TYPE_NOT_ALLOWED",
                    "message": "jobs_retention_cleanup can only run as dry_run through generic Jobs API.",
                },
            )

    if job["job_type"] == "server_ping_sweep":
        input_data = job.get("input") or {}
        if input_data.get("update_state") is True:
            return _safe_response(
                ok=False,
                data={"job": job},
                error={
                    "code": "JOB_TYPE_NOT_ALLOWED",
                    "message": "server_ping_sweep can only run as dry-run through generic Jobs API.",
                },
            )

    result = manager.start_job_and_wait(job_id)

    return _safe_response(
        ok=True,
        data={
            "job": result,
            "status": result.get("status") if isinstance(result, dict) else None,
            "error": _job_error_payload(result),
        },
    )
