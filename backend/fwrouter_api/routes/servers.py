from __future__ import annotations

from fastapi import APIRouter, Query
from pydantic import BaseModel, Field, model_validator
from typing import Literal

from fwrouter_api.schemas import ApiResponse
from fwrouter_api.services.action_contract import (
    build_conflict_response,
    build_job_action_response,
)
from fwrouter_api.services.apply_orchestrator import submit_apply_mutation
from fwrouter_api.services.custom_servers import (
    create_custom_https_proxy_server,
    delete_custom_https_proxy_server,
    get_server_api,
    list_servers_api,
    update_custom_https_proxy_server,
)
from fwrouter_api.services.dataplane_status import build_runtime_enforcement_state
from fwrouter_api.services.jobs import JobLockConflictError
from fwrouter_api.services.management_attribution import (
    build_incomplete_attribution_error,
    build_management_attribution,
)
from fwrouter_api.services.logical_topology import check_member_delay, get_runtime_logical_topology, probe_members
from fwrouter_api.services.manual_check import DEFAULT_MANUAL_CHECK_TIMEOUT_MS, run_global_manual_check, run_manual_check
from fwrouter_api.services.server_ping import check_server_delay
from fwrouter_api.services.servers import (
    apply_global_auto_server,
    get_routing_global_state,
    get_subject_server_override,
    replace_vpn_auto_servers,
    submit_global_fixed_server_apply_job,
    sync_servers_from_mihomo,
    update_server_preferences,
)


router = APIRouter()


class SetGlobalFixedServerRequest(BaseModel):
    server_id: str
    requested_by: str | None = "admin"
    management_context: dict[str, object] | None = None
    confirm_switch: bool = False
    timeout_ms: int = 10000
    post_check: bool = True


class SetSubjectServerOverrideRequest(BaseModel):
    server_id: str
    requested_by: str | None = "user"
    actor_scope: str = "user"
    run_now: bool = True


class UpdateGlobalRoutingRequest(BaseModel):
    mode: str | None = None
    selective_default: str | None = None
    server_mode: str | None = None
    requested_by: str | None = "api"
    management_context: dict[str, object] | None = None
    run_now: bool = True


class CustomHttpsProxyServerRequest(BaseModel, extra="forbid"):
    server_name: str
    proxy_type: str = "http"
    host: str
    port: int
    username: str | None = None
    password: str | None = None
    tls: bool = Field(default=True, description="Defaults to true for HTTP and false for SOCKS5.")
    sni: str | None = None
    skip_cert_verify: bool = False
    path: str | None = None
    vpn_auto: bool = False
    global_list: bool = True
    requested_by: str | None = "api"

    @model_validator(mode="before")
    @classmethod
    def normalize_proxy_fields(cls, values: object) -> object:
        if not isinstance(values, dict):
            return values
        # Validation errors echo unknown input values. Never reflect proxy credentials.
        fields = {k: v if k in cls.model_fields else None for k, v in values.items()}
        if str(fields.get("proxy_type")).strip().lower() == "socks5":
            fields.setdefault("tls", False)
        return fields


class ExpectedServerPreferences(BaseModel, strict=True, extra="forbid"):
    vpn_auto: bool | None = None
    vpn_auto_priority: int | None = Field(default=None, ge=-1, le=5)
    vpn_auto_priority_origin: Literal["manual", "auto", "legacy"] | None = None
    global_list: bool | None = None


class UpdateServerPreferencesRequest(BaseModel):
    expected_preferences: ExpectedServerPreferences | None = None
    vpn_auto: bool | None = None
    vpn_auto_priority: int | None = Field(default=None, ge=-1, le=5)
    global_list: bool | None = None
    reconcile_mihomo: bool = True
    requested_by: str | None = "api"

    @model_validator(mode="before")
    @classmethod
    def validate_protected_patch(cls, values: object) -> object:
        if not isinstance(values, dict) or "expected_preferences" not in values:
            return values  # Legacy clients retain the original coercion and echo rules.
        expected = values["expected_preferences"]
        fields = set(values)
        if fields - cls.model_fields.keys() or not isinstance(expected, dict):
            raise ValueError("Invalid protected preferences request.")
        for key in ("vpn_auto", "global_list", "reconcile_mihomo"):
            if key in values and type(values[key]) is not bool:
                raise ValueError(f"{key} must be a boolean.")
        if "vpn_auto_priority" in values and type(values["vpn_auto_priority"]) is not int:
            raise ValueError("vpn_auto_priority must be an integer.")
        required = fields & {"global_list"}
        if fields & {"vpn_auto", "vpn_auto_priority"}:
            required.update(("vpn_auto", "vpn_auto_priority", "vpn_auto_priority_origin"))
        if not required or set(expected) != required or None in expected.values():
            raise ValueError("Expected preferences must cover exactly the edited groups.")
        return values


class ReplaceVpnAutoServersRequest(BaseModel):
    server_ids: list[str]
    reconcile_mihomo: bool = True
    requested_by: str | None = "api"


class MemberPingRequest(BaseModel):
    timeout_ms: int = Field(default=10000, ge=1000, le=30000)


class MemberProbeRequest(BaseModel):
    budget: int = Field(default=3, ge=1, le=20)
    timeout_ms: int = Field(default=5000, ge=1000, le=30000)


class ManualCheckRequest(BaseModel):
    timeout_ms: int = Field(default=DEFAULT_MANUAL_CHECK_TIMEOUT_MS, ge=1000, le=30000)
    checked_by: str = "ui_manual_check"


class GlobalManualCheckRequest(ManualCheckRequest):
    scope: Literal["admin_all", "user_global", "user_vpn_auto"]


@router.get("/servers", response_model=ApiResponse, summary='List Servers')
def list_servers_endpoint(
    inventory_state: str | None = None,
    vpn_auto: bool | None = None,
    global_list: bool | None = None,
    include_virtual_xray_vpn_auto: bool = False,
    include_provider_managed: bool = False,
    limit: int = Query(default=500, ge=1, le=1000),
) -> ApiResponse:
    servers = list_servers_api(
        inventory_state=inventory_state,
        vpn_auto=vpn_auto,
        global_list=global_list,
        include_virtual_xray_vpn_auto=include_virtual_xray_vpn_auto,
        include_provider_managed=include_provider_managed,
        limit=limit,
    )
    return ApiResponse(ok=True, data={"servers": servers})


@router.post("/servers/sync/mihomo", response_model=ApiResponse, summary='Synchronize Servers from Mihomo')
def sync_servers_from_mihomo_endpoint() -> ApiResponse:
    result = sync_servers_from_mihomo()
    return ApiResponse(ok=True, data={"sync": result})


@router.get("/servers/{server_id}", response_model=ApiResponse, summary='Get Server Details')
def get_server_endpoint(server_id: str) -> ApiResponse:
    server = get_server_api(server_id)

    if server is None:
        return ApiResponse(
            ok=False,
            data={},
            error={
                "code": "SERVER_NOT_FOUND",
                "message": f"Server not found: {server_id}",
            },
        )

    return ApiResponse(ok=True, data={"server": server})


@router.post("/servers/manual-check", response_model=ApiResponse, summary='Run Global Server Check')
def global_manual_check_endpoint(request: GlobalManualCheckRequest) -> ApiResponse:
    result = run_global_manual_check(
        scope=request.scope, timeout_ms=request.timeout_ms, checked_by=request.checked_by,
    )
    if not result.get("api_ok", False):
        return ApiResponse(ok=False, data={"manual_check": result}, error={
            "code": result.get("error_code") or "MANUAL_CHECK_FAILED",
            "message": result.get("error_message") or "Manual check failed.",
        })
    return ApiResponse(ok=True, data={"manual_check": result})


@router.get("/servers/{server_id}/members", response_model=ApiResponse, summary='Get Server Members')
def get_server_members_endpoint(server_id: str) -> ApiResponse:
    topology = get_runtime_logical_topology(server_id)
    if topology is None:
        return ApiResponse(ok=False, data={}, error={"code": "LOGICAL_SERVER_NOT_FOUND", "message": f"Server not found: {server_id}"})
    return ApiResponse(ok=True, data={"topology": topology})


@router.post("/servers/{server_id}/manual-check", response_model=ApiResponse, summary='Check Server Manually')
def manual_check_server_endpoint(server_id: str, request: ManualCheckRequest) -> ApiResponse:
    result = run_manual_check(
        server_id,
        timeout_ms=request.timeout_ms,
        checked_by=request.checked_by,
    )
    if not result.get("api_ok", False):
        return ApiResponse(
            ok=False,
            data={"manual_check": result},
            error={
                "code": result.get("error_code") or "MANUAL_CHECK_FAILED",
                "message": result.get("error_message") or "Manual check failed.",
            },
        )
    return ApiResponse(ok=True, data={"manual_check": result})


@router.post("/servers/{server_id}/ping", response_model=ApiResponse, summary='Ping Logical Server')
def ping_logical_server_endpoint(server_id: str, request: MemberPingRequest) -> ApiResponse:
    result = check_server_delay(server_id, update_state=True, checked_by="api_logical", timeout_ms=request.timeout_ms)
    return ApiResponse(ok=bool(result.get("ok")), data={"logical_ping": result})


@router.post("/servers/{server_id}/members/{member_id}/ping", response_model=ApiResponse, summary='Ping Server Member')
def ping_server_member_endpoint(server_id: str, member_id: str, request: MemberPingRequest) -> ApiResponse:
    result = check_member_delay(server_id, member_id, timeout_ms=request.timeout_ms)
    return ApiResponse(ok=bool(result.get("ok")), data={"member_ping": result})


@router.post("/servers/member-probes", response_model=ApiResponse, summary='Probe Server Members')
def probe_server_members_endpoint(request: MemberProbeRequest) -> ApiResponse:
    result = probe_members(budget=request.budget, timeout_ms=request.timeout_ms)
    return ApiResponse(ok=bool(result.get("ok")), data={"member_probes": result})


@router.patch("/servers/{server_id}/preferences", response_model=ApiResponse, summary='Update Server Preferences')
def update_server_preferences_endpoint(
    server_id: str,
    request: UpdateServerPreferencesRequest,
) -> ApiResponse:
    result = update_server_preferences(
        server_id,
        vpn_auto=request.vpn_auto,
        vpn_auto_priority=request.vpn_auto_priority,
        global_list=request.global_list,
        expected_preferences=(
            request.expected_preferences.model_dump(exclude_unset=True)
            if request.expected_preferences is not None else None
        ),
        reconcile_mihomo=request.reconcile_mihomo,
        requested_by=request.requested_by or "api",
    )

    if not result["ok"]:
        return ApiResponse(
            ok=False,
            data={"server_preferences": result},
            error={
                "code": result.get("error_code") or "SERVER_PREFERENCES_UPDATE_FAILED",
                "message": result.get("error_message") or "Server preferences update failed.",
            },
        )

    return ApiResponse(ok=True, data={"server_preferences": result})


@router.put("/servers/vpn-auto", response_model=ApiResponse, summary='Replace VPN Auto Servers')
def replace_vpn_auto_servers_endpoint(
    request: ReplaceVpnAutoServersRequest,
) -> ApiResponse:
    result = replace_vpn_auto_servers(
        request.server_ids,
        reconcile_mihomo=request.reconcile_mihomo,
        requested_by=request.requested_by or "api",
    )

    if not result["ok"]:
        return ApiResponse(
            ok=False,
            data={"vpn_auto": result},
            error={
                "code": result.get("error_code") or "VPN_AUTO_REPLACE_FAILED",
                "message": result.get("error_message") or "VPN-auto list replacement failed.",
            },
        )

    return ApiResponse(ok=True, data={"vpn_auto": result})


@router.post("/servers/custom/https", response_model=ApiResponse, summary='Create Custom HTTPS Proxy Server')
def create_custom_https_proxy_server_endpoint(
    request: CustomHttpsProxyServerRequest,
) -> ApiResponse:
    result = create_custom_https_proxy_server(
        server_name=request.server_name,
        proxy_type=request.proxy_type,
        host=request.host,
        port=request.port,
        username=request.username,
        password=request.password,
        tls=request.tls,
        sni=request.sni,
        skip_cert_verify=request.skip_cert_verify,
        path=request.path,
        vpn_auto=request.vpn_auto,
        global_list=request.global_list,
        requested_by=request.requested_by or "api",
    )
    if not result["ok"]:
        return ApiResponse(
            ok=False,
            data={"custom_server": result},
            error={
                "code": result["error_code"],
                "message": result["error_message"],
            },
        )
    return ApiResponse(ok=True, data={"custom_server": result})


@router.put("/servers/custom/https/{server_id}", response_model=ApiResponse, summary='Update Custom HTTPS Proxy Server')
def update_custom_https_proxy_server_endpoint(
    server_id: str,
    request: CustomHttpsProxyServerRequest,
) -> ApiResponse:
    result = update_custom_https_proxy_server(
        server_id,
        server_name=request.server_name,
        proxy_type=request.proxy_type,
        host=request.host,
        port=request.port,
        username=request.username,
        password=request.password,
        tls=request.tls,
        sni=request.sni,
        skip_cert_verify=request.skip_cert_verify,
        path=request.path,
        vpn_auto=request.vpn_auto,
        global_list=request.global_list,
        requested_by=request.requested_by or "api",
    )
    if not result["ok"]:
        return ApiResponse(
            ok=False,
            data={"custom_server": result},
            error={
                "code": result["error_code"],
                "message": result["error_message"],
            },
        )
    return ApiResponse(ok=True, data={"custom_server": result})


@router.post("/servers/custom/proxy", response_model=ApiResponse, summary='Create Custom Proxy Server')
def create_custom_proxy_server_endpoint(
    request: CustomHttpsProxyServerRequest,
) -> ApiResponse:
    return create_custom_https_proxy_server_endpoint(request)


@router.put("/servers/custom/proxy/{server_id}", response_model=ApiResponse, summary='Update Custom Proxy Server')
def update_custom_proxy_server_endpoint(
    server_id: str,
    request: CustomHttpsProxyServerRequest,
) -> ApiResponse:
    return update_custom_https_proxy_server_endpoint(server_id, request)


@router.delete("/servers/custom/proxy/{server_id}", response_model=ApiResponse, summary='Delete Custom Proxy Server')
def delete_custom_proxy_server_endpoint(
    server_id: str,
    requested_by: str = Query(default="api"),
) -> ApiResponse:
    return delete_custom_https_proxy_server_endpoint(server_id, requested_by)


@router.delete("/servers/custom/https/{server_id}", response_model=ApiResponse, summary='Delete Custom HTTPS Proxy Server')
def delete_custom_https_proxy_server_endpoint(
    server_id: str,
    requested_by: str = Query(default="api"),
) -> ApiResponse:
    result = delete_custom_https_proxy_server(server_id, requested_by=requested_by)
    if not result["ok"]:
        return ApiResponse(
            ok=False,
            data={"custom_server": result},
            error={
                "code": result["error_code"],
                "message": result["error_message"],
            },
        )
    return ApiResponse(ok=True, data={"custom_server": result})


@router.get("/routing/global", response_model=ApiResponse, summary='Get Global Routing')
def get_global_routing_endpoint() -> ApiResponse:
    state = get_routing_global_state(expire_ttl=False)

    if state is None:
        state = {
            "desired_mode": "direct",
            "applied_mode": None,
            "selective_default": "direct",
            "server_mode": "auto",
            "desired_fixed_server_id": None,
            "applied_fixed_server_id": None,
            "fixed_server_until": None,
            "active_auto_server_id": None,
            "apply_state": "pending",
            "error_code": None,
            "error_message": None,
            "updated_at": None,
        }

    return ApiResponse(
        ok=True,
        data={
            "routing": state,
            "runtime_enforcement": build_runtime_enforcement_state(),
        },
    )


@router.post("/routing/global", response_model=ApiResponse, summary='Update Global Routing')
def update_global_routing_endpoint(request: UpdateGlobalRoutingRequest) -> ApiResponse:
    has_mode = request.mode is not None
    has_selective = request.selective_default is not None
    has_server_mode = request.server_mode is not None

    if (int(has_mode) + int(has_selective) + int(has_server_mode)) != 1:
        return ApiResponse(
            ok=False,
            data={},
            error={
                "code": "GLOBAL_ROUTING_REQUEST_INVALID",
                "message": "Provide exactly one of: mode, selective_default, or server_mode.",
            },
        )

    attribution = build_management_attribution(
        requested_by=request.requested_by or "api",
        context=request.management_context,
    )
    attribution_error = build_incomplete_attribution_error(attribution)
    if attribution_error is not None:
        return ApiResponse(
            ok=False,
            data={"management_attribution": attribution},
            error=attribution_error,
        )

    if has_mode:
        intent = "set_global_mode"
        payload = {"mode": request.mode}
    elif has_selective:
        intent = "set_selective_default"
        payload = {"selective_default": request.selective_default}
    else:
        intent = "set_global_server_mode"
        payload = {"server_mode": request.server_mode}

    try:
        job = submit_apply_mutation(
            intent=intent,
            payload=payload,
            requested_by=request.requested_by or "api",
            run_now=request.run_now,
        )
    except JobLockConflictError as exc:
        return build_conflict_response(exc)

    return build_job_action_response(job, result_key="routing_mutation")


@router.post("/routing/global/fixed-server", response_model=ApiResponse, summary='Set Global Fixed Server')
def set_global_fixed_server_endpoint(
    request: SetGlobalFixedServerRequest,
) -> ApiResponse:
    if not request.confirm_switch:
        return ApiResponse(
            ok=False,
            data={},
            error={
                "code": "GLOBAL_FIXED_SERVER_CONFIRMATION_REQUIRED",
                "message": "Set confirm_switch=true to switch Mihomo vpn-global selector.",
            },
        )

    attribution = build_management_attribution(
        requested_by=request.requested_by or "admin",
        context=request.management_context,
        default_requested_by="admin",
    )
    attribution_error = build_incomplete_attribution_error(attribution)
    if attribution_error is not None:
        return ApiResponse(
            ok=False,
            data={"management_attribution": attribution},
            error=attribution_error,
        )

    try:
        job = submit_global_fixed_server_apply_job(
            request.server_id,
            requested_by=request.requested_by or "admin",
            management_context=request.management_context,
            timeout_ms=request.timeout_ms,
            post_check=request.post_check,
        )
    except JobLockConflictError as exc:
        return build_conflict_response(exc)

    return build_job_action_response(job, result_key="global_fixed_server")


@router.delete("/routing/global/fixed-server", response_model=ApiResponse, summary='Clear Global Fixed Server')
def clear_global_fixed_server_endpoint(
    confirm_switch: bool = Query(default=False),
    requested_by: str = Query(default="admin"),
    management_action: str | None = Query(default=None),
    management_client_name: str | None = Query(default=None),
    management_channel: str | None = Query(default=None),
    management_actor: str | None = Query(default=None),
    management_request_id: str | None = Query(default=None),
) -> ApiResponse:
    if not confirm_switch:
        return ApiResponse(
            ok=False,
            data={},
            error={
                "code": "GLOBAL_AUTO_CONFIRMATION_REQUIRED",
                "message": "Set confirm_switch=true to switch Mihomo vpn-global selector back to vpn-auto.",
            },
        )

    management_context = {
        "action": management_action,
        "client_name": management_client_name,
        "channel": management_channel,
        "actor": management_actor,
        "request_id": management_request_id,
    }
    attribution = build_management_attribution(
        requested_by=requested_by,
        context=management_context,
        default_requested_by="admin",
    )
    attribution_error = build_incomplete_attribution_error(attribution)
    if attribution_error is not None:
        return ApiResponse(
            ok=False,
            data={"management_attribution": attribution},
            error=attribution_error,
        )

    result = apply_global_auto_server(
        requested_by=requested_by,
        management_context=management_context,
    )

    if not result["ok"]:
        return ApiResponse(
            ok=False,
            data={"global_fixed_server": result},
            error={
                "code": result["error_code"],
                "message": result["error_message"],
            },
        )

    return ApiResponse(ok=True, data={"global_fixed_server": result})


@router.get("/subjects/{subject_id}/server-override", response_model=ApiResponse, summary='Get Subject Server Override')
def get_subject_server_override_endpoint(subject_id: str) -> ApiResponse:
    override = get_subject_server_override(subject_id)
    return ApiResponse(ok=True, data={"server_override": override})


@router.post("/subjects/{subject_id}/server-override", response_model=ApiResponse, summary='Set Subject Server Override')
def set_subject_server_override_endpoint(
    subject_id: str,
    request: SetSubjectServerOverrideRequest,
) -> ApiResponse:
    try:
        job = submit_apply_mutation(
            intent="set_subject_server_override",
            payload={
                "subject_id": subject_id,
                "server_id": request.server_id,
                "actor_scope": request.actor_scope,
            },
            requested_by=request.requested_by or "user",
            run_now=request.run_now,
        )
    except JobLockConflictError as exc:
        return build_conflict_response(exc)

    return build_job_action_response(job, result_key="server_override")


@router.delete("/subjects/{subject_id}/server-override", response_model=ApiResponse, summary='Clear Subject Server Override')
def clear_subject_server_override_endpoint(subject_id: str) -> ApiResponse:
    try:
        job = submit_apply_mutation(
            intent="clear_subject_server_override",
            payload={"subject_id": subject_id},
            requested_by="user",
            run_now=True,
        )
    except JobLockConflictError as exc:
        return build_conflict_response(exc)

    return build_job_action_response(job, result_key="server_override")
