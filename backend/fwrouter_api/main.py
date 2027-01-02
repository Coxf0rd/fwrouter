from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
import os
from time import monotonic
from uuid import uuid4
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from fwrouter_api.core.config import get_settings
from fwrouter_api.jobs.extended_handlers import register_extended_handlers
from fwrouter_api.jobs.manager import get_default_job_manager
from fwrouter_api.services.bootstrap import bootstrap_backend
from fwrouter_api.services.maintenance_scheduler import (
    start_maintenance_scheduler,
    stop_maintenance_scheduler,
)
from fwrouter_api.services.member_probe_scheduler import (
    start_member_probe_scheduler,
    stop_member_probe_scheduler,
)
from fwrouter_api.services.active_observation_scheduler import (
    start_active_observation_scheduler,
    stop_active_observation_scheduler,
)
from fwrouter_api.services.runtime_prewarm import (
    prime_runtime_read_models_async, stop_runtime_read_models_prewarm,
    resume_runtime_read_models_prewarm,
)
from fwrouter_api.services.runtime_convergence_scheduler import (
    start_runtime_convergence_scheduler,
    stop_runtime_convergence_scheduler,
)
from fwrouter_api.services.subject_inventory_scheduler import (
    start_subject_inventory_scheduler,
    stop_subject_inventory_scheduler,
)
from fwrouter_api.services.external_collectors import (
    start_external_collector_scheduler,
    stop_external_collector_scheduler,
)
from fwrouter_api.services.watchdog import (
    start_watchdog_scheduler,
    stop_watchdog_scheduler,
)
from fwrouter_api.services.maintenance_lifecycle_admission import (
    DEFAULT_STATE_ROOT,
    runtime_shared_lease,
)
from fwrouter_api.services.application_lifecycle import (
    ApplicationLifecycle,
    ApplicationLifecycleOperations,
)
from fwrouter_api.services.event_contract import (
    reset_event_context,
    safe_request_id,
    set_event_context,
    scrub_jsonl_files,
)
from fwrouter_api.routes.core import router as core_router
from fwrouter_api.routes.diagnose import router as diagnose_router
from fwrouter_api.routes.events import router as events_router
from fwrouter_api.routes.jobs import router as jobs_router
from fwrouter_api.routes.logs import router as logs_router
from fwrouter_api.routes.mihomo import router as mihomo_router
from fwrouter_api.routes.modules import router as modules_router
from fwrouter_api.routes.operations import router as operations_router
from fwrouter_api.routes.reconcile import router as reconcile_router
from fwrouter_api.routes.rules import router as rules_router
from fwrouter_api.routes.runtime import router as runtime_router
from fwrouter_api.routes.selector import router as selector_router
from fwrouter_api.routes.server_ping import router as server_ping_router
from fwrouter_api.routes.servers import router as servers_router
from fwrouter_api.routes.state import router as state_router
from fwrouter_api.routes.subjects import router as subjects_router
from fwrouter_api.routes.subscription import router as subscription_router
from fwrouter_api.routes.system import router as system_router
from fwrouter_api.routes.system_subjects import router as system_subjects_router
from fwrouter_api.routes.traffic import router as traffic_router
from fwrouter_api.routes.transfer import router as transfer_router
from fwrouter_api.routes.ui import router as ui_router
from fwrouter_api.routes.ui_next import router as ui_next_router
from fwrouter_api.routes.watchdog import router as watchdog_router
from fwrouter_api.routes.xray import public_router as public_xray_router
from fwrouter_api.routes.xray import router as xray_router


API_PREFIX = "/api/v2"
API_BIND_HOST = "127.0.0.1"
API_BIND_PORT = 5000

OPENAPI_TAGS = [
    {"name": "System & State", "description": "Read system health, configuration state, and persisted status."},
    {"name": "Core & Modules", "description": "Core routing policy and managed module configuration and status."},
    {"name": "Events & Logs", "description": "Read operational events and diagnostic logs."},
    {"name": "Jobs & Operations", "description": "Start and inspect background work and operator operations. POST operations may change state or run work."},
    {"name": "Subjects & Servers", "description": "Manage routed subjects, servers, and their relationships."},
    {"name": "Routing & Rules", "description": "Inspect and reconcile routing rules and policy."},
    {"name": "Subscriptions", "description": "Refresh subscription inventory and manage subscription-related operations."},
    {"name": "Runtime", "description": "Inspect and manage runtime integrations, including Mihomo and Xray."},
    {"name": "VPN Automation", "description": "VPN selection, health observations, watchdog status, and server probes."},
    {"name": "Traffic", "description": "Read traffic observations and history."},
    {"name": "Data Transfer", "description": "Validate, export, and import control-plane data. Export options may write files or include sensitive values; import changes state."},
    {"name": "UI Management API", "description": "Management endpoints used by the UI for settings, inventory, and client views."},
    {"name": "Public Subscriptions", "description": "Token-based subscription downloads served by the public subscription gateway."},
]


def _startup_tasks_enabled() -> bool:
    raw = os.getenv("FWROUTER_STARTUP_TASKS_ENABLED", "true").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def _production_lifecycle() -> ApplicationLifecycle:
    """Compose the existing process owners when the lifespan actually starts."""
    return ApplicationLifecycle(
        ApplicationLifecycleOperations(
            bootstrap=bootstrap_backend,
            settings_provider=get_settings,
            scrub_logs=scrub_jsonl_files,
            job_manager_provider=get_default_job_manager,
            register_extended_handlers=register_extended_handlers,
            start_schedulers=(
                start_maintenance_scheduler,
                start_member_probe_scheduler,
                start_active_observation_scheduler,
                start_subject_inventory_scheduler,
                start_external_collector_scheduler,
                start_runtime_convergence_scheduler,
                start_watchdog_scheduler,
            ),
            stop_schedulers=(
                stop_maintenance_scheduler,
                stop_member_probe_scheduler,
                stop_active_observation_scheduler,
                stop_subject_inventory_scheduler,
                stop_external_collector_scheduler,
                stop_runtime_convergence_scheduler,
                stop_watchdog_scheduler,
            ),
            resume_prewarm=resume_runtime_read_models_prewarm,
            prime_prewarm=prime_runtime_read_models_async,
            stop_prewarm=stop_runtime_read_models_prewarm,
            monotonic=monotonic,
        )
    )


def create_app(
    *,
    enable_startup_tasks: bool | None = None,
    lifecycle_factory: Callable[[], ApplicationLifecycle] | None = None,
) -> FastAPI:
    settings = get_settings()
    startup_tasks_enabled = _startup_tasks_enabled() if enable_startup_tasks is None else bool(enable_startup_tasks)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        # API and worker writers remain excluded even when startup schedulers
        # are disabled. The fixed host lease is deliberately outside the
        # injectable operations: environment-selected DB paths do not redirect
        # this barrier, and tests cannot replace it with app-local policy.
        with runtime_shared_lease(DEFAULT_STATE_ROOT):
            coordinator = (lifecycle_factory or _production_lifecycle)()
            async with coordinator.run(startup_tasks_enabled=startup_tasks_enabled):
                yield

    app = FastAPI(
        title=settings.app_name,
        version=settings.app_version,
        description=(
            "The /api/v2 management API is internal and relies on a trusted transport boundary. "
            "Restrict access to the trusted management network. Individual operations may require "
            "additional scoped credentials. The public subscription gateway serves token-based "
            "subscriptions separately."
        ),
        debug=settings.debug,
        openapi_tags=OPENAPI_TAGS,
        docs_url=f"{API_PREFIX}/docs",
        redoc_url=f"{API_PREFIX}/redoc",
        openapi_url=f"{API_PREFIX}/openapi.json",
        swagger_ui_parameters={"docExpansion": "none"},
        lifespan=lifespan,
    )

    from fwrouter_api.schemas import ApiResponse
    from fwrouter_api.services.server_inventory import MihomoInventoryUnavailable

    @app.exception_handler(MihomoInventoryUnavailable)
    async def inventory_unavailable(_request: Request, _error: MihomoInventoryUnavailable) -> JSONResponse:
        response = ApiResponse(ok=False, error={
            "code": "MIHOMO_INVENTORY_UNAVAILABLE",
            "message": "Mihomo inventory is unavailable. The previous inventory was retained.",
        })
        return JSONResponse(status_code=503, content=response.model_dump(mode="json"))

    @app.middleware("http")
    async def event_request_context(request, call_next):
        # Preserve the established caller correlation ID contract while adding
        # an independent server-owned ID for verified attribution.
        request_id = safe_request_id(request.headers.get("X-Request-ID")) or str(uuid4())
        api_request_id = str(uuid4())
        from fwrouter_api.services.api_client_attribution import (
            reset_api_request_id, set_api_request_id,
        )
        context_token = set_event_context(request_id=request_id, correlation_id=request_id)
        api_request_token = set_api_request_id(api_request_id)
        try:
            response = await call_next(request)
            response.headers["X-Request-ID"] = request_id
            if request.url.path == "/s" or request.url.path.startswith("/s/"):
                if "X-FWRouter-Request-ID" in response.headers:
                    del response.headers["X-FWRouter-Request-ID"]
            else:
                response.headers["X-FWRouter-Request-ID"] = api_request_id
            return response
        finally:
            reset_event_context(context_token)
            reset_api_request_id(api_request_token)

    app.include_router(system_router, prefix=API_PREFIX, tags=["System & State"])
    app.include_router(system_subjects_router, prefix=API_PREFIX, tags=["System & State"])
    app.include_router(core_router, prefix=API_PREFIX, tags=["Core & Modules"])
    app.include_router(events_router, prefix=API_PREFIX, tags=["Events & Logs"])
    app.include_router(modules_router, prefix=API_PREFIX, tags=["Core & Modules"])
    app.include_router(jobs_router, prefix=API_PREFIX, tags=["Jobs & Operations"])
    app.include_router(operations_router, prefix=API_PREFIX, tags=["Jobs & Operations"])
    app.include_router(subjects_router, prefix=API_PREFIX, tags=["Subjects & Servers"])
    app.include_router(servers_router, prefix=API_PREFIX, tags=["Subjects & Servers"])
    app.include_router(state_router, prefix=API_PREFIX, tags=["System & State"])
    app.include_router(reconcile_router, prefix=API_PREFIX, tags=["Routing & Rules"])
    app.include_router(diagnose_router, prefix=API_PREFIX, tags=["Routing & Rules"])
    app.include_router(rules_router, prefix=API_PREFIX, tags=["Routing & Rules"])
    app.include_router(subscription_router, prefix=API_PREFIX, tags=["Subscriptions"])
    app.include_router(logs_router, prefix=API_PREFIX, tags=["Events & Logs"])
    app.include_router(runtime_router, prefix=API_PREFIX, tags=["Runtime"])
    app.include_router(mihomo_router, prefix=API_PREFIX, tags=["Runtime"])
    app.include_router(selector_router, prefix=API_PREFIX, tags=["VPN Automation"])
    app.include_router(watchdog_router, prefix=API_PREFIX, tags=["VPN Automation"])
    app.include_router(server_ping_router, prefix=API_PREFIX, tags=["VPN Automation"])
    app.include_router(traffic_router, prefix=API_PREFIX, tags=["Traffic"])
    app.include_router(transfer_router, prefix=API_PREFIX, tags=["Data Transfer"])
    app.include_router(ui_router, prefix=API_PREFIX, tags=["UI Management API"])
    app.include_router(ui_next_router, prefix=f"{API_PREFIX}/ui-next", tags=["UI Management API"])
    app.include_router(xray_router, prefix=API_PREFIX, tags=["Runtime"])
    app.include_router(public_xray_router, tags=["Public Subscriptions"])

    # Describe existing admission guards without adding authentication dependencies
    # or changing their request parsing and rejection order.
    generate_openapi = app.openapi

    def openapi_with_admission_schemes():
        schema = generate_openapi()
        schemes = schema.setdefault("components", {}).setdefault("securitySchemes", {})
        schemes.update({
            "ScopedClientBearer": {
                "type": "http", "scheme": "bearer",
                "description": "API client credential with the scope required by this operation.",
            },
            "MaintenanceBearer": {
                "type": "http", "scheme": "bearer",
                "description": "Local operator maintenance credential for control-plane import.",
            },
        })
        return schema

    app.openapi = openapi_with_admission_schemes
    return app


app = create_app()


def run() -> None:
    uvicorn.run(
        "fwrouter_api.main:app",
        host=API_BIND_HOST,
        port=API_BIND_PORT,
        reload=False,
        access_log=False,
    )


if __name__ == "__main__":
    run()
