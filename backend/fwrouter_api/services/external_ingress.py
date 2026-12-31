from __future__ import annotations

import hashlib
import json
import subprocess
from typing import Any

from fwrouter_api.adapters.scripts import DEFAULT_SCRIPT_RUNNER, ScriptResult, ScriptRunnerError
from fwrouter_api.services.artifacts import decode_artifact_json
from fwrouter_api.services.external_source_observations import external_peer_collection
from fwrouter_api.services.live_probe_cache import get_live_probe_cache
from fwrouter_api.services.subject_taxonomy import external_ingress_contract


def _provider_contract(provider: str) -> dict[str, Any]:
    contract = external_ingress_contract(provider)
    if contract is None:
        raise ValueError(f"External ingress provider not found: {provider}")
    return contract


def _first_mapping_value(item: dict[str, Any], fields: list[str] | tuple[str, ...]) -> Any:
    for field in fields:
        if field in item and item[field] not in (None, ""):
            return item[field]
    return None


def _first_string(item: dict[str, Any], fields: list[str] | tuple[str, ...]) -> str:
    value = _first_mapping_value(item, fields)
    if isinstance(value, list):
        value = value[0] if value else ""
    return str(value or "").strip()


def _first_list(item: dict[str, Any], fields: list[str] | tuple[str, ...]) -> list[Any]:
    value = _first_mapping_value(item, fields)
    if isinstance(value, list):
        return value
    if value not in (None, ""):
        return [value]
    return []


def _truthy_any(item: dict[str, Any], fields: list[str] | tuple[str, ...]) -> bool:
    return any(bool(item.get(field)) for field in fields)


def _payload_dict(result: ScriptResult) -> dict[str, Any]:
    try:
        payload = decode_artifact_json(result.stdout)
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}


def _peer_items(payload: dict[str, Any], mapping: dict[str, Any]) -> list[dict[str, Any]]:
    peers, _ = external_peer_collection(payload, mapping)
    rows = peers.values() if isinstance(peers, dict) else peers
    return [item for item in rows if isinstance(item, dict)]


def external_ingress_clients_from_payload(
    provider: str,
    payload: dict[str, Any],
    *,
    connection_id: str | None = None,
    include_all_peers: bool = False,
) -> list[dict[str, Any]]:
    resolved_connection_id = str(connection_id or "").strip()
    if not resolved_connection_id:
        return []
    contract = _provider_contract(provider)
    mapping = dict(contract.get("status_mapping") or {})
    peers = _peer_items(payload, mapping)
    subject_id_prefix = f"{resolved_connection_id}:"
    identity_fields = tuple(mapping.get("peer_identity_fields") or ())
    address_fields = tuple(mapping.get("peer_address_fields") or ())
    name_fields = tuple(mapping.get("peer_name_fields") or ())
    user_fields = tuple(mapping.get("peer_user_fields") or ())
    routing_hint_fields = tuple(mapping.get("peer_routing_hint_fields") or ())
    online_field = str(mapping.get("peer_online_field") or "online")

    clients: list[dict[str, Any]] = []
    for item in peers:
        addresses = _first_list(item, address_fields)
        address = str(addresses[0]).strip() if addresses else ""
        routing_hint = _truthy_any(item, routing_hint_fields)
        online = bool(item.get(online_field, False))
        importable = (
            routing_hint or (online and bool(address))
            if not include_all_peers
            else (routing_hint or bool(address))
        )
        if not include_all_peers and not importable:
            continue

        provider_node_id = _first_string(item, identity_fields)
        display_name = _first_string(item, name_fields)
        stable_key = provider_node_id or address or display_name
        if not stable_key:
            continue

        if routing_hint:
            import_reason = "routing_hint"
        elif online and address:
            import_reason = "online_provider_ip"
        else:
            import_reason = "include_all_peers"

        clients.append(
            {
                "provider": provider,
                "connection_id": resolved_connection_id,
                "provider_node_id": provider_node_id,
                "subject_type": contract["subject_type"],
                "subject_id_prefix": subject_id_prefix,
                "stable_key": stable_key,
                "display_name": display_name or address or provider_node_id,
                "ip_address": address,
                "user_name": _first_string(item, user_fields) or None,
                "online": online,
                "routing_hint": routing_hint,
                "import_reason": import_reason,
                "source_json": item,
            }
        )
    return clients


def external_ingress_clients_from_script_result(
    provider: str,
    result: ScriptResult,
    *,
    connection_id: str | None = None,
    include_all_peers: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    clients = external_ingress_clients_from_payload(
        provider,
        _payload_dict(result),
        connection_id=connection_id,
        include_all_peers=include_all_peers,
    )
    return clients, {
        "provider": provider,
        "connection_id": connection_id,
        "script_id": result.script_id,
        "peers_imported_count": len(clients),
        "include_all_peers": include_all_peers,
    }


def probe_external_ingress_runtime(
    provider: str,
    *,
    connection_id: str | None = None,
    collector_config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if not str(connection_id or "").strip():
        return {
            "ok": False,
            "adapter": "external_ingress",
            "provider": provider,
            "connection_id": None,
            "script_id": None,
            "runtime_state": "not_configured",
            "message": "External ingress runtime probe requires a registered connection.",
            "error_code": "EXTERNAL_INGRESS_CONNECTION_REQUIRED",
            "error_message": "External ingress runtime probe requires a registered connection.",
            "details": {
                "script_available": False,
                "peers_visible_count": 0,
                "importable_peers_count": 0,
            },
        }
    contract = _provider_contract(provider)
    probe_config = dict(contract.get("runtime_probe") or {})
    configured = collector_config or {}
    script_id = str(probe_config.get("script_id") or "").strip()
    if configured.get("script_id") and configured["script_id"] != script_id:
        script_id = ""
    extra_args = configured.get("extra_args", probe_config.get("extra_args", []))
    arguments = [str(value) for value in extra_args] if isinstance(extra_args, list) else []
    if not script_id:
        return {
            "ok": False,
            "adapter": "external_ingress",
            "provider": provider,
            "connection_id": connection_id,
            "script_id": None,
            "runtime_state": "not_configured",
            "message": f"External ingress provider {provider} has no runtime probe script.",
            "error_code": "EXTERNAL_INGRESS_PROBE_NOT_CONFIGURED",
            "error_message": f"External ingress provider {provider} has no runtime probe script.",
            "details": {
                "script_available": False,
                "peers_visible_count": 0,
                "importable_peers_count": 0,
            },
        }

    # Connection names can be reused after a provider or instance change.
    # Cache only identical probes and retain the invalidation suffix.
    scope = hashlib.sha256(json.dumps([provider, script_id, arguments]).encode()).hexdigest()
    return get_live_probe_cache(
        f"external_ingress.runtime.{scope}.{connection_id}",
        ttl_seconds=float(probe_config.get("ttl_seconds") or 5.0),
        loader=lambda: _probe_external_ingress_runtime_uncached(
            provider, script_id, connection_id=connection_id, extra_args=arguments,
        ),
    )


def _probe_external_ingress_runtime_uncached(
    provider: str,
    script_id: str,
    *,
    connection_id: str | None = None,
    extra_args: list[Any] | None = None,
) -> dict[str, Any]:
    contract = _provider_contract(provider)
    mapping = dict(contract.get("status_mapping") or {})

    try:
        result = DEFAULT_SCRIPT_RUNNER.run(
            script_id,
            extra_args=[str(item) for item in (extra_args or [])],
        )
    except (ScriptRunnerError, OSError, subprocess.SubprocessError, UnicodeError, RuntimeError):
        return _probe_failure(provider, connection_id, script_id, "SCRIPT_ERROR", available=False)
    if not result.ok:
        return _probe_failure(provider, connection_id, script_id, "STATUS_FAILED")
    try:
        payload = decode_artifact_json(result.stdout)
    except ValueError:
        return _probe_failure(provider, connection_id, script_id, "STATUS_INVALID_JSON")

    if not isinstance(payload, dict) or payload.get("ok", True) is not True:
        return _probe_failure(provider, connection_id, script_id, "STATUS_INVALID")
    self_info = payload.get(str(mapping.get("self_field") or "Self"))
    online_field = str(mapping.get("self_online_field") or "Online")
    raw_peers, complete = external_peer_collection(payload, mapping)
    peers = _peer_items(payload, mapping)
    if (not isinstance(self_info, dict) or self_info.get(online_field) is not True
            or not complete or len(raw_peers) != len(peers)):
        return _probe_failure(provider, connection_id, script_id, "STATUS_UNVERIFIED")
    clients = external_ingress_clients_from_payload(provider, payload, connection_id=connection_id)
    hostname = _first_string(self_info, tuple(mapping.get("self_hostname_fields") or ()))
    addresses = _first_list(self_info, tuple(mapping.get("self_address_fields") or ()))
    state_field = str(mapping.get("self_state_field") or "BackendState")

    return {
        "ok": True,
        "adapter": "external_ingress",
        "provider": provider,
        "connection_id": connection_id,
        "script_id": result.script_id,
        "runtime_state": "running",
        "message": str(
            contract.get("runtime_available_message")
            or "External ingress status is available through the allowlisted host probe."
        ),
        "error_code": None,
        "error_message": None,
        "details": {
            "script_available": True,
            "script_result": {"script_id": script_id, "ok": True, "returncode": result.returncode},
            "hostname": hostname or None,
            "online": True,
            "backend_state": payload.get(state_field, self_info.get(state_field)),
            "provider_ips": addresses,
            "peers_visible_count": len(peers),
            "importable_peers_count": len(clients),
        },
    }


def _probe_failure(
    provider: str, connection_id: str | None, script_id: str, reason: str, *, available: bool = True,
) -> dict[str, Any]:
    message = "External ingress status could not be verified."
    return {
        "ok": False, "adapter": "external_ingress", "provider": provider,
        "connection_id": connection_id, "script_id": script_id,
        "runtime_state": "degraded" if available else "not_configured",
        "message": message, "error_message": message, "error_code": f"{provider.upper()}_{reason}",
        "details": {"script_available": available},
    }
