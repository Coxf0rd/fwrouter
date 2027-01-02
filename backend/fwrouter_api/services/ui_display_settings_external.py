from __future__ import annotations

from typing import Any
from uuid import uuid4

from fwrouter_api.adapters.dns_events import dns_endpoint
from fwrouter_api.adapters.external_services.payloads import select_payload_adapter
from fwrouter_api.adapters.external_services.roles import ROLE_OPERATIONS, connection_role
from fwrouter_api.adapters.http_transport import validate_http_url
from fwrouter_api.adapters.registry import AdapterContractError
from fwrouter_api.services.ui_display_settings_common import (
    EXTERNAL_CAPABILITY_KEYS,
    EXTERNAL_COLLECTOR_BASE_KEYS,
    EXTERNAL_COLLECTOR_MODE_KEYS,
    EXTERNAL_CONNECTION_TYPES,
    EXTERNAL_ENDPOINT_KEYS,
    EXTERNAL_INTEGRATION_MODES,
    EXTERNAL_LOCATIONS,
    ExternalConnectionValidationError,
    _external_connection_description,
    _external_connection_prefix,
    _normalize_external_capabilities,
    _normalize_external_collector_config,
    _normalize_external_endpoints,
    _normalize_replacement_target,
    _slugify_system_id,
    external_connection_identity,
)
from fwrouter_api.services.ui_display_settings_guides import _external_connection_guide, _external_connection_readiness
from fwrouter_api.services.ui_display_settings_store import (
    _load_display_settings_raw,
    _normalized_display_settings_for_response,
)
from fwrouter_api.services.ui_client_list_settings import merge_external_visibility_delta


def preview_custom_external_connection(payload: dict[str, Any], *, connection_id: str | None = None) -> dict[str, Any]:
    item = _normalize_external_connection_input(payload, connection_id=connection_id, existing=None, partial=False)
    return _external_connection_response(item, observe_active=False)


def _generate_external_connection_id(payload: dict[str, Any]) -> str:
    from fwrouter_api.services.external_connections_registry import get_external_connection

    connection_type = str(payload.get("connection_type") or "external_vpn_module").strip().lower()
    prefix = _external_connection_prefix(connection_type)
    for _ in range(10):
        candidate = _slugify_system_id(f"{prefix}-{uuid4().hex[:12]}")
        if candidate and get_external_connection(candidate) is None:
            return candidate
    raise ExternalConnectionValidationError(
        "INVALID_EXTERNAL_CONNECTION_ID",
        "Could not allocate external connection id.",
        {"connection_id": "collision"},
    )


def _validated_connection_id(connection_id: str) -> str:
    if not connection_id or _slugify_system_id(connection_id) != connection_id:
        raise ExternalConnectionValidationError(
            "INVALID_EXTERNAL_CONNECTION_ID",
            "Use the exact connection id returned by the registry.",
            {"connection_id": "invalid"},
        )
    return connection_id


def create_custom_external_connection(payload: dict[str, Any]) -> dict[str, Any]:
    generated_id = _generate_external_connection_id(payload if isinstance(payload, dict) else {})
    return upsert_custom_external_connection(generated_id, payload, create_only=True)


def upsert_custom_external_connection(
    connection_id: str, payload: dict[str, Any], *, partial: bool = False, create_only: bool = False,
) -> dict[str, Any]:
    from fwrouter_api.services.external_connections_registry import upsert_external_connection_record

    normalized_id = _validated_connection_id(connection_id)

    from fwrouter_api.services.external_connections_registry import get_external_connection

    existing = None if create_only else get_external_connection(normalized_id)
    if partial and existing is None:
        raise ExternalConnectionValidationError(
            "EXTERNAL_CONNECTION_NOT_FOUND",
            "External connection is not registered.",
            {"connection_id": "not_found"},
        )
    item = _normalize_external_connection_input(
        payload,
        connection_id=normalized_id,
        existing=existing,
        partial=partial,
    )
    item["connection_id"] = existing.get("connection_id") if existing else normalized_id
    stored = upsert_external_connection_record(item, expected_config=existing or {})
    merge_external_visibility_delta({normalized_id: True})
    saved = _load_display_settings_raw()
    return {
        "external_connection": _external_connection_response(stored)["external_connection"],
        "display_settings": _normalized_display_settings_for_response(saved),
    }


def delete_custom_external_connection(connection_id: str) -> dict[str, Any]:
    from fwrouter_api.services.external_connections_registry import delete_external_connection_record

    normalized_id = _validated_connection_id(connection_id)
    if not delete_external_connection_record(normalized_id):
        raise ExternalConnectionValidationError(
            "EXTERNAL_CONNECTION_NOT_FOUND",
            "Only custom external connections can be deleted here.",
            {"connection_id": "not_found"},
        )
    merge_external_visibility_delta({normalized_id: None})
    saved = _load_display_settings_raw()
    return {"display_settings": _normalized_display_settings_for_response(saved)}


def _external_connection_response(item: dict[str, Any], *, observe_active: bool = True) -> dict[str, Any]:
    enriched = dict(item)
    identity = external_connection_identity(enriched)
    enriched["identity"] = identity
    enriched["external_system_id"] = identity["external_system_id"]
    enriched["requested_by"] = identity["requested_by"]
    enriched["collector"] = identity["collector"]
    enriched["api_guide"] = _external_connection_guide(enriched)
    enriched["readiness"] = _external_connection_readiness(enriched, observe_active=observe_active)
    return {
        "external_connection": enriched,
        "contract": enriched.get("api_guide"),
        "validation": {
            "ok": enriched["readiness"].get("state") in {"ready", "seen", "active"},
            "readiness": enriched["readiness"],
        },
    }


def _normalize_external_connection_input(
    payload: dict[str, Any],
    *,
    connection_id: str | None,
    existing: dict[str, Any] | None,
    partial: bool,
) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ExternalConnectionValidationError(
            "INVALID_EXTERNAL_CONNECTION_PAYLOAD",
            "External connection payload must be a JSON object.",
            {"payload": "object_required"},
        )
    source = {**existing, **payload} if existing else dict(payload)
    field_errors: dict[str, str] = {}

    raw_connection_type = source.get("connection_type") or (existing or {}).get("connection_type") or "external_vpn_module"
    connection_type = str(raw_connection_type or "").strip().lower()
    if connection_type not in EXTERNAL_CONNECTION_TYPES:
        field_errors["connection_type"] = "unsupported"

    raw_label = str(source.get("label") or source.get("name") or "").strip()
    if existing:
        existing_connection_id = _slugify_system_id(existing.get("connection_id"))
        existing_system_id = _slugify_system_id(existing.get("system_id") or existing_connection_id)
        if connection_id:
            path_id = _slugify_system_id(connection_id)
            if path_id != existing_connection_id:
                field_errors["connection_id"] = "immutable"
        payload_id = _slugify_system_id(
            payload.get("connection_id") or payload.get("id")
        )
        if payload_id and payload_id != existing_connection_id:
            field_errors["connection_id"] = "immutable"
        normalized_connection_id = existing_connection_id
        normalized_system_id = _slugify_system_id(source.get("system_id") or existing_system_id or existing_connection_id)
    else:
        raw_id = source.get("connection_id") or source.get("id") or connection_id
        normalized_connection_id = _slugify_system_id(raw_id)
        if connection_id:
            path_id = _slugify_system_id(connection_id)
            if normalized_connection_id and normalized_connection_id != path_id:
                field_errors["connection_id"] = "immutable"
            normalized_connection_id = path_id
        normalized_system_id = _slugify_system_id(source.get("system_id") or normalized_connection_id)
    if not normalized_connection_id:
        field_errors["connection_id"] = "required"
        normalized_connection_id = ""
    if not normalized_system_id:
        normalized_system_id = normalized_connection_id
    if not raw_label:
        field_errors["label"] = "required"

    if existing:
        if "connection_type" in payload and connection_type != str(existing.get("connection_type") or ""):
            field_errors["connection_type"] = "immutable"
    from fwrouter_api.services.runtime_adapters import (
        RUNTIME_ROLE_EXPLICIT_CLIENT, RUNTIME_ROLE_VPN_DATAPLANE, runtime_role_for_replacement_target,
    )

    replacement_target = _normalize_replacement_target(source.get("replacement_target"))
    previous_target = _normalize_replacement_target((existing or {}).get("replacement_target"))
    if "replaces" in payload:
        field_errors["replaces"] = "unsupported"
    previous_role = runtime_role_for_replacement_target(previous_target) if previous_target else None
    replacement_role = runtime_role_for_replacement_target(replacement_target) if replacement_target else None
    valid_roles = {RUNTIME_ROLE_EXPLICIT_CLIENT, RUNTIME_ROLE_VPN_DATAPLANE}
    if connection_type == "external_vpn_module" and not replacement_target:
        field_errors["replacement_target"] = "required"
    elif previous_target and replacement_target != previous_target and previous_role in valid_roles:
        field_errors["replacement_target"] = "immutable"
    elif replacement_target and replacement_role not in valid_roles:
        field_errors["replacement_target"] = "unsupported"

    location = str(source.get("location") or "manual").strip().lower()
    if location not in EXTERNAL_LOCATIONS:
        field_errors["location"] = "unsupported"

    integration_mode = str(source.get("integration_mode") or "api_push").strip().lower()
    if integration_mode not in EXTERNAL_INTEGRATION_MODES:
        field_errors["integration_mode"] = "unsupported"
    refresh_mode = str(source.get("refresh_mode") or "").strip().lower()
    if integration_mode == "api_push":
        refresh_mode = "on_change"
    elif refresh_mode not in {"manual", "interval"}:
        field_errors["refresh_mode"] = "unsupported_for_integration"

    endpoints = _strict_external_endpoints(source.get("endpoints"), field_errors)
    capabilities = _strict_external_capabilities(source.get("capabilities"), field_errors)
    collector_config = _strict_external_collector_config(
        source.get("collector_config") or source.get("collector"),
        integration_mode=integration_mode,
        refresh_mode=refresh_mode,
        field_errors=field_errors,
    )

    role = connection_role({
        "connection_type": connection_type, "replacement_target": replacement_target,
        "collector_config": collector_config,
    }, runtime_role_for_replacement_target)
    if collector_config.get("dns_events_source"):
        try:
            dns_endpoint({"connection_type": connection_type, "collector_config": collector_config,
                          "runtime_type": str(source.get("runtime_type") or "").strip().lower(),
                          "integration_mode": integration_mode})
        except (ValueError, OSError):
            field_errors["collector_config.dns_events_source"] = "invalid_dns_observer"
    if "payload_adapter" in collector_config:
        try:
            select_payload_adapter(collector_config, role)
        except AdapterContractError:
            field_errors["collector_config.payload_adapter"] = "incompatible_adapter"
        if integration_mode == "api_push":
            field_errors["collector_config.payload_adapter"] = "requires_pull"
    if collector_config.get("apply_traffic") and role != "traffic_accounting" and (
        "traffic_samples" not in ROLE_OPERATIONS[role]
    ):
        field_errors["collector_config.apply_traffic"] = "unsupported_role"
    if collector_config.get("accounting_source") and (
        connection_type != "external_network_source" or not collector_config.get("apply_traffic")
    ):
        field_errors.setdefault("collector_config.accounting_source", "requires_network_source_with_traffic")

    if field_errors:
        raise ExternalConnectionValidationError(
            "INVALID_EXTERNAL_CONNECTION",
            "External connection payload failed validation.",
            field_errors,
        )

    return {
        "connection_id": normalized_connection_id,
        "system_id": normalized_system_id,
        "label": raw_label[:80],
        "kind": "external",
        "lifecycle_mode": "external",
        "connection_type": connection_type,
        "location": location,
        "address": str(source.get("address") or "").strip()[:160],
        "runtime_type": str(source.get("runtime_type") or "").strip().lower()[:80],
        "replacement_target": replacement_target,
        "capabilities": capabilities,
        "endpoints": endpoints,
        "integration_mode": integration_mode,
        "refresh_mode": refresh_mode,
        "collector_config": collector_config,
        "description": str(source.get("description") or _external_connection_description(connection_type)).strip()[:240],
        "custom": True,
    }


def _strict_external_endpoints(value: Any, field_errors: dict[str, str]) -> dict[str, str]:
    if value in (None, ""):
        return {}
    if not isinstance(value, dict):
        field_errors["endpoints"] = "object_required"
        return {}
    unknown = sorted(str(key) for key in value if str(key) not in EXTERNAL_ENDPOINT_KEYS)
    if unknown:
        field_errors["endpoints"] = f"unsupported_keys:{','.join(unknown[:8])}"
    return _normalize_external_endpoints(value)


def _strict_external_capabilities(value: Any, field_errors: dict[str, str]) -> dict[str, bool]:
    if value in (None, ""):
        return {}
    if not isinstance(value, dict):
        field_errors["capabilities"] = "object_required"
        return {}
    unknown = sorted(str(key) for key in value if str(key) not in EXTERNAL_CAPABILITY_KEYS)
    if unknown:
        field_errors["capabilities"] = f"unsupported_keys:{','.join(unknown[:8])}"
    return _normalize_external_capabilities(value)


def _strict_external_collector_config(
    value: Any,
    *,
    integration_mode: str,
    refresh_mode: str,
    field_errors: dict[str, str],
) -> dict[str, Any]:
    if value in (None, ""):
        source: dict[str, Any] = {}
    elif isinstance(value, dict):
        source = value
    else:
        field_errors["collector_config"] = "object_required"
        source = {}
    allowed = EXTERNAL_COLLECTOR_BASE_KEYS | EXTERNAL_COLLECTOR_MODE_KEYS.get(integration_mode, set())
    unknown = sorted(str(key) for key in source if str(key) not in allowed)
    if unknown:
        field_errors["collector_config"] = f"unsupported_keys:{','.join(unknown[:8])}"
    result = _normalize_external_collector_config(
        source,
        integration_mode=integration_mode,
        refresh_mode=refresh_mode,
    )
    if "apply_traffic" in source and type(source["apply_traffic"]) is not bool:
        field_errors["collector_config.apply_traffic"] = "boolean_required"
    if "payload_adapter" in source and not isinstance(source["payload_adapter"], str):
        field_errors["collector_config.payload_adapter"] = "string_required"
    if "accounting_source" in source and type(source.get("accounting_source")) is not bool:
        field_errors["collector_config.accounting_source"] = "boolean_required"
    if "dns_events_source" in source and type(source.get("dns_events_source")) is not bool:
        field_errors["collector_config.dns_events_source"] = "boolean_required"
    if result.get("accounting_source") and (
        integration_mode != "http_poll" or refresh_mode != "interval"
    ):
        field_errors["collector_config.accounting_source"] = "requires_interval_http_poll"
    if (result.get("accounting_source") or result.get("dns_events_source")) and "timeout_seconds" in source:
        timeout = source["timeout_seconds"]
        if type(timeout) is not int or not 1 <= timeout <= 5:
            field_errors["collector_config.timeout_seconds"] = "integer_1_to_5"
    if integration_mode == "http_poll":
        if not result.get("url"):
            field_errors["collector_config.url"] = "required"
        else:
            raw_url = str(source.get("url") or source.get("status_url") or source.get("data_url") or "").strip()
            try:
                validate_http_url(raw_url)
            except ValueError:
                field_errors["collector_config.url"] = "invalid_http_endpoint"
            if raw_url != result["url"]:
                field_errors["collector_config.url"] = "too_long"
    if integration_mode == "command_probe" and not result.get("script_id"):
        field_errors["collector_config.script_id"] = "required"
    if integration_mode == "file_read" and not result.get("path"):
        field_errors["collector_config.path"] = "required"
    return result


def external_connection_contract(connection_id: str) -> dict[str, Any] | None:
    from fwrouter_api.services.external_connections_registry import get_external_connection

    if not connection_id or _slugify_system_id(connection_id) != connection_id:
        return None
    system = get_external_connection(connection_id)
    if not system:
        return None
    return _external_connection_response(system)["external_connection"]
