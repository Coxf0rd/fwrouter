from __future__ import annotations

from typing import Any

from fwrouter_api.adapters.external_services.roles import ROLE_OPERATIONS, connection_role, role_contract
from fwrouter_api.adapters.external_services.payloads import (
    DEFAULT_PAYLOAD_ADAPTER, PULL_ROLES, payload_choices,
)
from fwrouter_api.services.secure_event_read_admission import LOCAL_AUTHORITY
from fwrouter_api.services.runtime_adapters import (
    RUNTIME_ROLE_EXPLICIT_CLIENT,
    RUNTIME_ROLE_VPN_DATAPLANE,
    runtime_role_for_replacement_target,
)
from fwrouter_api.services.ui_display_settings_common import (
    _normalize_external_collector_config,
    _normalize_external_integration_mode,
    _normalize_external_refresh_mode,
    _normalize_replacement_target,
    external_connection_identity,
)
from fwrouter_api.services.ui_text import _ui_text_title


def _external_management_label(client_name: str) -> str:
    normalized = str(client_name or "").strip()
    return normalized.replace("_", " ").replace("-", " ").strip().title() or "External management"


def _external_management_api_guide(system: dict[str, Any]) -> dict[str, Any]:
    identity = external_connection_identity(system)
    client_slug = identity["external_system_id"]
    requested_by = identity["requested_by"]
    management_context = {
        "client_name": client_slug,
        "channel": "local_api",
        "action": "<action>",
        "actor": "<optional-actor>",
    }
    return {
        "connection_type": "external_management",
        "purpose": "External client calls FWRouter through the HTTP API. Access is configured separately.",
        "identity": identity,
        "configure": {
            "base_url": "/api/v2",
            "requested_by": requested_by,
            "management_context": management_context,
        },
        "available_elements": {
            "requested_by": "external_client:<client-name>",
            "management_context.client_name": client_slug,
            "management_context.channel": "local_api|webhook|automation|manual",
            "management_context.action": "<action>",
            "management_context.actor": "<optional-actor>",
        },
        "collection": _external_collection_guide(system),
        "examples_scope": (
            "Attribution examples for separately authorized operators. Integration credentials "
            "only cover the routes listed in api_access.registry_routes."
        ),
        "examples": [
            {
                "label": _ui_text_title("connection.api_example", "switch_vpn_auto_server") or "switch_vpn_auto_server",
                "method": "POST",
                "path": "/selector/vpn-auto/switch",
                "body": {
                    "confirm_switch": True,
                    "requested_by": requested_by,
                    "management_context": {
                        **management_context,
                        "action": "switch_best_vpn_auto_server",
                    },
                },
            },
            {
                "label": _ui_text_title("connection.api_example", "clear_fixed_global_server") or "clear_fixed_global_server",
                "method": "DELETE",
                "path": (
                    "/routing/global/fixed-server?confirm_switch=true"
                    f"&requested_by={requested_by}"
                    f"&management_client_name={client_slug}"
                    "&management_channel=local_api"
                    "&management_action=clear_global_fixed_server"
                ),
            },
        ],
    }


def _external_connection_guide(system: dict[str, Any]) -> dict[str, Any] | None:
    role = connection_role(system, runtime_role_for_replacement_target)
    if role == "management_client":
        guide = _external_management_api_guide(system)
    elif role in {RUNTIME_ROLE_VPN_DATAPLANE, RUNTIME_ROLE_EXPLICIT_CLIENT}:
        guide = _external_vpn_module_guide(system, role)
    elif role == "network_source":
        guide = _external_network_source_guide(system)
    elif role == "dns_observer":
        guide = {
            "connection_type": system["connection_type"],
            "purpose": "Supply client-bound observations through the selected DNS adapter.",
            "identity": external_connection_identity(system),
            "configure": {"role": role, "runtime_type": system.get("runtime_type")},
            "collection": _external_collection_guide(system),
        }
    elif role == "traffic_accounting":
        guide = {
            "connection_type": system["connection_type"],
            "purpose": "Supply complete traffic snapshots through the selected metrics adapter.",
            "identity": external_connection_identity(system),
            "configure": {"role": role, "runtime_type": system.get("runtime_type")},
            "collection": _external_collection_guide(system),
            "traffic_accounting": {"adapter": "metrics", "requires_complete_snapshot": True},
        }
    else:
        guide = {
            "connection_type": system.get("connection_type"),
            "purpose": "Display only." if role == "display_only" else "No supported role is registered.",
        }
        if system.get("replacement_target"):
            guide["replacement_target"] = system["replacement_target"]

    if not system.get("connection_id"):
        return guide  # Auto-discovered entries are not registered integration contracts.
    collection = guide.get("collection", {})
    if role == "dns_observer":
        collection["accepted_payload"] = {"contract": "dns_events_v1"}
    elif role == "traffic_accounting":
        collection["accepted_payload"] = {"contract": "metrics.snapshot"}
    elif collection:
        if role in PULL_ROLES and collection.get("integration_mode") != "api_push":
            config = collection["collector_config"]
            collection["payload_adapter"] = config.get("payload_adapter", DEFAULT_PAYLOAD_ADAPTER)
            collection["payload_choices"] = payload_choices(role)
        payload = collection["accepted_payload"]
        if "traffic_samples" not in ROLE_OPERATIONS[role]:
            payload.pop("traffic_samples", None)
        if role == "management_client":
            payload.pop("clients", None)
    guide["connection_id"] = system["connection_id"]
    guide.update(role_contract(role, collection))
    if "payload_adapter" in collection:
        guide["adapter_operations"]["decode"] = "external.payload"
    if role == "management_client":
        guide["api_access"]["local_authority"] = LOCAL_AUTHORITY
    return guide


def _external_vpn_module_guide(system: dict[str, Any], target_role: str) -> dict[str, Any]:
    identity = external_connection_identity(system)
    target = _normalize_replacement_target(system.get("replacement_target"))
    config_role = target_role if target_role == RUNTIME_ROLE_EXPLICIT_CLIENT else "vpn_egress"
    explicit_client_runtime = {
        "supported": "external_explicit_client_runtime_contract",
        "required_for_contract": ["controller_url or healthcheck_url"],
        "optional_endpoints": [
            "client_inventory_url",
            "subscription_base_url",
            "traffic_stats_url",
            "reload_url",
        ],
        "note": (
            "This marks the connection as a user-managed explicit-client runtime. "
            "FWRouter exposes identity, traffic collection, and status contract; "
            "runtime-specific client create/delete/proxy logic still belongs to an adapter."
        ),
    } if target_role == RUNTIME_ROLE_EXPLICIT_CLIENT else None
    return {
        "connection_type": "external_vpn_module",
        "purpose": (
            "User-managed runtime provides explicit client endpoints."
            if explicit_client_runtime else "User-managed runtime provides VPN egress endpoints."
        ),
        "identity": identity,
        "replacement_target": target,
        "routing_adapter": {
            "supported": "transparent_redir_tproxy",
            "required_for_dataplane": ["tcp_redir_port", "udp_tproxy_port"],
            "optional_full_vpn": ["full_tcp_redir_port", "full_udp_tproxy_port"],
            "note": "http_proxy_url and socks_proxy_url are metadata/explicit-proxy endpoints; nft transparent routing uses redir/tproxy ports.",
        } if target_role == RUNTIME_ROLE_VPN_DATAPLANE else None,
        "explicit_client_runtime": explicit_client_runtime,
        "configure": {
            "role": config_role,
            "runtime_type": system.get("runtime_type") or "<runtime>",
            "location": system.get("location") or "manual",
            "address": system.get("address") or "<host/container/ip>",
            "endpoints": system.get("endpoints") or {},
            "capabilities": system.get("capabilities") or {},
            "integration_mode": system.get("integration_mode") or "api_push",
            "refresh_mode": system.get("refresh_mode") or "on_change",
            "collector_config": system.get("collector_config") or {},
        },
        "collection": _external_collection_guide(system),
        "available_elements": {
            "endpoints": [
                "http_proxy_url",
                "socks_proxy_url",
                "tcp_redir_port",
                "udp_tproxy_port",
                "controller_url",
                "healthcheck_url",
                "selector_state_url",
                "selector_failover_url",
                "client_inventory_url",
                "subscription_base_url",
                "traffic_stats_url",
                "reload_url",
            ],
            "capabilities": [
                "supports_tcp",
                "supports_udp",
                "supports_http_proxy",
                "supports_socks_proxy",
                "supports_transparent_proxy",
                "supports_selector_api",
                "supports_client_api",
                "supports_subscription_api",
                "supports_traffic_stats",
                "supports_reload",
            ],
        },
        "probe": {
            "method": "GET",
            "url": "healthcheck_url or controller_url, if provided",
            "expected_response": {
                "status": "ok|degraded|down",
                "runtime_type": system.get("runtime_type") or "<runtime>",
                "selected_node": "<optional-current-node>",
                "version": "<optional-version>",
                "details": {},
            },
        },
        "traffic_accounting": {
            "method": "POST",
            "path": "/traffic/collect",
            "body": {
                "requested_by": identity["requested_by"],
                "collector": identity["collector"],
                "use_script": False,
                "samples": [
                    {
                        "counter_key": f"{identity['external_system_id']}:vpn",
                        "subject_id": "<existing-fwrouter-subject-id>",
                        "path": "vpn",
                        "rx_bytes": 0,
                        "tx_bytes": 0,
                        "metadata": {
                            "connection_id": identity["external_system_id"],
                            "connection_type": "external_vpn_module",
                            "source": "external_runtime_api",
                        },
                    }
                ],
            },
            "watchdog_note": (
                "Only vpn_dataplane samples may declare metadata.watchdog_signal="
                "adapter_response when they report real VPN response traffic."
            ),
        },
        "example_config_line": (
            f"role={config_role},"
            f"runtime_type={system.get('runtime_type') or '<runtime>'},"
            f"location={system.get('location') or 'manual'},"
            f"address={system.get('address') or '<host/container/ip>'}"
        ),
    }


def _external_network_source_guide(system: dict[str, Any]) -> dict[str, Any]:
    identity = external_connection_identity(system)
    return {
        "connection_type": "external_network_source",
        "purpose": "User-managed source provides client inventory, interface name, or client CIDR.",
        "identity": identity,
        "replacement_target": _normalize_replacement_target(system.get("replacement_target")),
        "configure": {
            "role": "client_source",
            "runtime_type": system.get("runtime_type") or "<source>",
            "location": system.get("location") or "manual",
            "address": system.get("address") or "<api/cli/interface>",
            "endpoints": system.get("endpoints") or {},
            "capabilities": system.get("capabilities") or {},
            "integration_mode": system.get("integration_mode") or "api_push",
            "refresh_mode": system.get("refresh_mode") or "on_change",
            "collector_config": system.get("collector_config") or {},
        },
        "collection": _external_collection_guide(system),
        "available_elements": {
            "endpoints": [
                "client_inventory_url",
                "interface_name",
                "client_cidr",
                "healthcheck_url",
            ],
            "capabilities": [
                "supports_client_inventory",
            ],
        },
        "probe": {
            "method": "GET",
            "url": "client_inventory_url or healthcheck_url, if provided",
            "expected_response": {
                "status": "ok|degraded|down",
                "clients": [
                    {
                        "id": "<stable-client-id>",
                        "label": "<display-name>",
                        "address": "<ip-or-cidr>",
                        "metadata": {},
                    }
                ],
            },
        },
        "traffic_accounting": {
            "method": "POST",
            "path": "/traffic/collect",
            "body": {
                "requested_by": identity["requested_by"],
                "collector": identity["collector"],
                "use_script": False,
                "samples": [
                    {
                        "counter_key": f"{identity['external_system_id']}:<client-id>:vpn",
                        "subject_id": "<existing-fwrouter-subject-id>",
                        "path": "vpn",
                        "rx_bytes": 0,
                        "tx_bytes": 0,
                        "metadata": {
                            "connection_id": identity["external_system_id"],
                            "connection_type": "external_network_source",
                            "source": "external_inventory_api",
                        },
                    }
                ],
            },
            "note": "Registration/display is built in; automatic subject import still needs a provider adapter.",
        },
        "example_config_line": (
            "role=client_source,"
            f"runtime_type={system.get('runtime_type') or '<source>'},"
            f"location={system.get('location') or 'manual'},"
            f"address={system.get('address') or '<api/cli/interface>'}"
        ),
    }


def _external_collection_guide(system: dict[str, Any]) -> dict[str, Any]:
    integration_mode = _normalize_external_integration_mode(
        system.get("integration_mode"),
        str(system.get("connection_type") or ""),
    )
    refresh_mode = _normalize_external_refresh_mode(system.get("refresh_mode"), integration_mode)
    collector_config = _normalize_external_collector_config(
        system.get("collector_config"),
        integration_mode=integration_mode,
        refresh_mode=refresh_mode,
    )
    return {
        "integration_mode": integration_mode,
        "refresh_mode": refresh_mode,
        "collector_config": collector_config,
        "manual_refresh": {
            "method": "POST",
            "path": f"/ui/external-connections/{system.get('connection_id')}/collect",
            "body": {"dry_run": True},
        },
        "accepted_payload": {
            "status": "ok|ready|running|degraded|down",
            "details": {},
            "clients": [
                {
                    "id": "<stable-client-id>",
                    "label": "<display-name>",
                    "address": "<ip-or-cidr>",
                    "metadata": {},
                }
            ],
            "traffic_samples": [
                {
                    "counter_key": "<stable-counter>",
                    "subject_id": "<existing-fwrouter-subject-id>",
                    "path": "vpn|direct",
                    "rx_bytes": 0,
                    "tx_bytes": 0,
                    "metadata": {},
                }
            ],
        },
        "notes": [
            "api_push skips collection. Use the role-specific API, not the collector payload.",
            "manual refresh runs only when called from UI/API.",
            "interval refresh is optional and should be used only when the external system cannot push changes.",
        ],
    }


def _external_connection_readiness(system: dict[str, Any], *, observe_active: bool = True) -> dict[str, Any]:
    connection_type = str(system.get("connection_type") or "")
    missing: list[str] = []
    details: dict[str, Any] = {}
    integration_mode = _normalize_external_integration_mode(system.get("integration_mode"), connection_type)
    refresh_mode = _normalize_external_refresh_mode(system.get("refresh_mode"), integration_mode)
    collector_config = _normalize_external_collector_config(
        system.get("collector_config"),
        integration_mode=integration_mode,
        refresh_mode=refresh_mode,
    )
    role = connection_role(system, runtime_role_for_replacement_target)
    details["role"] = role
    if role in {"display_only", "unsupported"}:
        integration_mode = None
        refresh_mode = None
    details["integration_mode"] = integration_mode
    details["refresh_mode"] = refresh_mode
    if role in PULL_ROLES and integration_mode != "api_push":
        selected = collector_config.get("payload_adapter", DEFAULT_PAYLOAD_ADAPTER)
        if selected not in payload_choices(role):
            missing.append("compatible_payload_adapter")
    if role == "dns_observer":
        from fwrouter_api.adapters.dns_events import dns_endpoint

        try:
            dns_endpoint(system)
        except (ValueError, OSError):
            missing.append("compatible_dns_endpoint")
    if role == "traffic_accounting":
        from fwrouter_api.adapters.metrics import accounting_endpoint

        try:
            accounting_endpoint(str(system.get("runtime_type") or ""), collector_config)
        except ValueError:
            missing.append("compatible_metrics_endpoint")
    if not str(system.get("label") or "").strip():
        missing.append("label")
    if connection_type in {"external_vpn_module", "external_network_source"} and not str(system.get("runtime_type") or "").strip():
        missing.append("runtime_type")
    if not str(system.get("location") or "").strip():
        missing.append("location")
    if integration_mode == "http_poll" and not collector_config.get("url"):
        missing.append("collector_url")
    if integration_mode == "command_probe" and not collector_config.get("script_id"):
        missing.append("collector_script_id")
    if integration_mode == "file_read" and not collector_config.get("path"):
        missing.append("collector_path")
    if connection_type == "external_vpn_module":
        endpoints = system.get("endpoints") if isinstance(system.get("endpoints"), dict) else {}
        capabilities = system.get("capabilities") if isinstance(system.get("capabilities"), dict) else {}
        replacement_target = _normalize_replacement_target(system.get("replacement_target"))
        details["replacement_target"] = replacement_target
        details["tcp_redir_port_present"] = bool(endpoints.get("tcp_redir_port"))
        details["udp_tproxy_port_present"] = bool(endpoints.get("udp_tproxy_port"))
        details["healthcheck_configured"] = bool(endpoints.get("healthcheck_url"))
        target_role = role
        if target_role == "unsupported":
            missing.append("registered_replacement_target")
        has_proxy_endpoint = bool(endpoints.get("http_proxy_url") or endpoints.get("socks_proxy_url"))
        has_transparent_endpoint = bool(endpoints.get("tcp_redir_port") or endpoints.get("udp_tproxy_port"))
        if target_role != RUNTIME_ROLE_EXPLICIT_CLIENT and not has_proxy_endpoint and not has_transparent_endpoint:
            missing.append("proxy_or_transparent_endpoint")
        if target_role == RUNTIME_ROLE_VPN_DATAPLANE:
            if not endpoints.get("tcp_redir_port"):
                missing.append("tcp_redir_port")
            if not endpoints.get("udp_tproxy_port"):
                missing.append("udp_tproxy_port")
        if target_role == RUNTIME_ROLE_EXPLICIT_CLIENT:
            details["replacement_support"] = "explicit_client_runtime_contract"
            if not (endpoints.get("controller_url") or endpoints.get("healthcheck_url")):
                missing.append("controller_or_healthcheck_url")
        if not any(bool(value) for value in capabilities.values()):
            missing.append("capabilities")
        runtime_adapter = None
        if observe_active and target_role != "unsupported":
            try:
                from fwrouter_api.services.runtime_adapters import active_runtime_adapter_for_replacement_target

                runtime_adapter = active_runtime_adapter_for_replacement_target(replacement_target)
            except Exception:
                runtime_adapter = None
        adapter_source = runtime_adapter.get("source") if isinstance(runtime_adapter, dict) else {}
        adapter_source = adapter_source if isinstance(adapter_source, dict) else {}
        active_connection_id = str(adapter_source.get("connection_id") or "")
        active_as_runtime_adapter = bool(
            active_connection_id
            and active_connection_id == str(system.get("connection_id") or "")
        )
        details["active_as_runtime_adapter"] = active_as_runtime_adapter
        details["runtime_adapter_role"] = (runtime_adapter or {}).get("role") if isinstance(runtime_adapter, dict) else None
        if active_as_runtime_adapter:
            details["active_adapter"] = {
                "role": (runtime_adapter or {}).get("role"),
                "adapter_id": (runtime_adapter or {}).get("adapter_id"),
                "connection_id": active_connection_id,
                "system_id": adapter_source.get("system_id"),
                "runtime_type": adapter_source.get("runtime_type"),
                "redir_port": adapter_source.get("redir_port"),
                "tproxy_port": adapter_source.get("tproxy_port"),
            }
    if (connection_type == "external_network_source" and not collector_config.get("accounting_source")
            and not collector_config.get("dns_events_source")):
        endpoints = system.get("endpoints") if isinstance(system.get("endpoints"), dict) else {}
        discovered_count = int(system.get("count") or 0)
        builtin_discovered = not bool(system.get("custom")) and discovered_count > 0
        if (
            not builtin_discovered
            and not (endpoints.get("client_inventory_url") or endpoints.get("interface_name") or endpoints.get("client_cidr"))
        ):
            missing.append("client_source")
    return {
        "state": "active" if details.get("active_as_runtime_adapter") else ("ready" if not missing else "incomplete"),
        "missing_fields": missing,
        "details": details,
    }
