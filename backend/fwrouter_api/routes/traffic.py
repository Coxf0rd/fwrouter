from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field

from fwrouter_api.jobs.manager import get_default_job_manager
from fwrouter_api.schemas import ApiResponse
from fwrouter_api.services.jobs import JobLockConflictError
from fwrouter_api.services.traffic import (
    ExternalTrafficSourceUnavailable,
    ExternalTrafficOwnerConflict,
    get_external_traffic_accounting_owner,
    get_external_traffic_monthly,
    get_external_traffic_period,
    period_bounds,
    get_traffic_accounting_state,
    list_monthly_traffic,
    monthly_rows_from_snapshot,
    _traffic_owner_identity,
)
from fwrouter_api.services.native_traffic_export import native_traffic_bindings, native_xray_traffic
from fwrouter_api.services.subjects import list_subjects


router = APIRouter()


class TrafficCounterSampleRequest(BaseModel):
    counter_key: str
    subject_id: str
    path: str
    rx_bytes: int = Field(ge=0)
    tx_bytes: int = Field(ge=0)
    metadata: dict[str, Any] = Field(default_factory=dict)


class TrafficCollectRequest(BaseModel):
    requested_by: str | None = "api"
    collector: str | None = "api"
    dry_run: bool = False
    run_now: bool = True
    use_script: bool = True
    script_id: str = "traffic_collect"
    extra_args: list[str] = Field(default_factory=list)
    samples: list[TrafficCounterSampleRequest] = Field(default_factory=list)


@router.get("/traffic/state", response_model=ApiResponse, summary='Get Traffic State')
def get_traffic_state_endpoint() -> ApiResponse:
    return ApiResponse(ok=True, data={"traffic": get_traffic_accounting_state()})


@router.get("/traffic/monthly", response_model=ApiResponse, summary='List Monthly Traffic')
def list_monthly_traffic_endpoint(
    subject_id: str | None = None,
    period_month: str | None = None,
    limit: int = Query(default=100, ge=1, le=500),
    source: str = Query(default="selected", pattern="^(selected|external)$"),
) -> ApiResponse:
    try:
        owner = get_external_traffic_accounting_owner()
        owner_identity = _traffic_owner_identity(owner)
        if owner:
            monthly = get_external_traffic_monthly()
            rows = monthly_rows_from_snapshot(monthly, subject_id=subject_id, period_month=period_month, limit=limit)
            source_meta = {key: monthly.get(key) for key in (
                "source", "source_state", "accounting_epoch", "coverage_started_at", "period_timezone"
            )}
        else:
            rows = list_monthly_traffic(subject_id=subject_id, period_month=period_month, limit=limit, source=source)
            source_meta = {"source": "fwrouter", "source_state": "available"}
        if _traffic_owner_identity(get_external_traffic_accounting_owner()) != owner_identity:
            raise ExternalTrafficSourceUnavailable("Traffic source changed during response assembly.")
    except (ExternalTrafficOwnerConflict, ExternalTrafficSourceUnavailable):
        return ApiResponse(ok=False, data={"traffic_monthly": [], "source_state": "unavailable"},
                           error={"code": "TRAFFIC_SOURCE_UNAVAILABLE", "message": "Selected traffic source is unavailable."})
    return ApiResponse(ok=True, data={"traffic_monthly": rows, **source_meta})


@router.get("/traffic/period", response_model=ApiResponse, summary="Measured WAN or client traffic")
def traffic_period_endpoint(
    request: Request, response: Response, weeks: int | None = None, start: int | None = None,
    end: int | None = None, subject_id: str | None = Query(None, min_length=1, max_length=256),
) -> ApiResponse:
    response.headers["Cache-Control"] = "no-store"
    sites = request.headers.getlist("sec-fetch-site")
    if sites and sites not in (["same-origin"], ["none"]):
        raise HTTPException(status_code=403, detail="Traffic observations are private",
                            headers={"Cache-Control": "no-store"})
    try:
        params = request.query_params
        if (set(params) - {"weeks", "start", "end", "subject_id"}
                or any(len(params.getlist(k)) != 1 for k in params)):
            raise ValueError
        start, end = period_bounds(weeks, start, end)
        data = get_external_traffic_period(start=start, end=end, subject_id=subject_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Invalid traffic period parameters") from exc
    except (ExternalTrafficOwnerConflict, ExternalTrafficSourceUnavailable) as exc:
        raise HTTPException(status_code=503, detail="Traffic period is unavailable",
                            headers={"Cache-Control": "no-store"}) from exc
    return ApiResponse(ok=True, data=data)


@router.get("/traffic/native-bindings", response_model=ApiResponse, summary="Export native traffic counter bindings")
def native_traffic_bindings_endpoint() -> ApiResponse:
    return ApiResponse(ok=True, data=native_traffic_bindings(include_clients=True))


@router.get("/traffic/native-xray", response_model=ApiResponse, summary="Export read-only Xray traffic counters")
def native_xray_traffic_endpoint() -> ApiResponse:
    bindings = native_traffic_bindings()
    active_xray_subjects = list_subjects(
        subject_type="explicit_external_client", is_active=True,
        include_deleted=False, include_detail=False, limit=1,
    )
    if not active_xray_subjects:
        from datetime import datetime, timezone

        payload = {
            "schema_version": 1,
            "collected_at": datetime.now(timezone.utc).isoformat(),
            "complete": True,
            "enabled": False,
            "inventory_revision": bindings["inventory_revision"],
            "traffic_samples": [],
        }
    else:
        payload = native_xray_traffic(inventory_revision=bindings["inventory_revision"])
    if bindings.get("complete") is not True:
        payload["complete"] = False
    return ApiResponse(ok=bool(payload.get("complete")), data=payload,
                       error=None if payload.get("complete") else {
                           "code": "XRAY_TRAFFIC_SOURCE_INCOMPLETE",
                           "message": "Xray traffic counters are unavailable or incomplete.",
                       })


@router.post(
    "/traffic/collect",
    response_model=ApiResponse,
    summary="Queue traffic collection",
    description="Creates a traffic accounting collection job. dry_run requests a preview; run_now defaults to true and starts the job immediately, waiting for its result.",
)
def collect_traffic_endpoint(request: TrafficCollectRequest) -> ApiResponse:
    manager = get_default_job_manager()
    input_data = {
        "collector": request.collector,
        "dry_run": request.dry_run,
        "use_script": request.use_script,
        "script_id": request.script_id,
        "extra_args": request.extra_args,
        "samples": [sample.model_dump() for sample in request.samples],
    }

    try:
        job = manager.create(
            "traffic_accounting_collect",
            lock_key="traffic_accounting_collect",
            requested_by=request.requested_by,
            input_data=input_data,
        )
    except JobLockConflictError as exc:
        return ApiResponse(
            ok=False,
            data={"active_job": exc.active_job},
            error={
                "code": "JOB_CONFLICT",
                "message": f"Job lock is already active: {exc.lock_key}",
            },
        )

    if request.run_now:
        job = manager.start_job_and_wait(job["job_id"]) or job

    return ApiResponse(ok=True, data={"job": job})
