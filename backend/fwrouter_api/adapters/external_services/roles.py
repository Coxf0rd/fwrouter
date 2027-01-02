"""Role semantics for normalized connections. Never an API authorization policy."""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

from ..registry import CONTRACT_VERSION
from ..runtimes.base import (
    RUNTIME_ID_EXTERNAL_VPN,
    RUNTIME_ROLE_EXPLICIT_CLIENT,
    RUNTIME_ROLE_VPN_DATAPLANE,
)
from .management import management_api_access


def connection_role(system: dict[str, Any], resolve_target: Callable[[str], str | None]) -> str:
    kind = system.get("connection_type")
    if kind == RUNTIME_ID_EXTERNAL_VPN:
        target = str(system.get("replacement_target") or "").strip().lower()
        role = resolve_target(target)
        if role in (RUNTIME_ROLE_VPN_DATAPLANE, RUNTIME_ROLE_EXPLICIT_CLIENT):
            return role
    if kind == "external_management":
        return "management_client"
    if kind == "external_network_source":
        if (system.get("collector_config") or {}).get("accounting_source") is True:
            return "traffic_accounting"
        if (system.get("collector_config") or {}).get("dns_events_source") is True:
            return "dns_observer"
        return "network_source"
    if kind == "display_only":
        return "display_only"
    return "unsupported"


# Only the collector can supply a validated owner snapshot. This table describes
# the payload/endpoint contract, not live readiness or effective access.
ROLE_OPERATIONS = {
    "management_client": ("management_api",),
    "dns_observer": ("dns_events",),
    "network_source": ("describe_network", "traffic_samples"),
    "traffic_accounting": ("accounting_snapshot",),
    RUNTIME_ROLE_VPN_DATAPLANE: ("transparent_proxy", "traffic_samples", "adapter_response"),
    RUNTIME_ROLE_EXPLICIT_CLIENT: ("explicit_client_endpoints", "traffic_samples"),
    "display_only": (),
    "unsupported": (),
}

_ADAPTER_OPERATIONS = {
    "dns_observer": {"dns_events": "dns_events"},
    "network_source": {"import_subjects": "external.ingress"},
    "traffic_accounting": {"accounting_snapshot": "metrics"},
    RUNTIME_ROLE_VPN_DATAPLANE: {"selector_failover": "runtime.vpn_dataplane"},
    RUNTIME_ROLE_EXPLICIT_CLIENT: {"manage_clients": "external.client"},
}


def role_contract(role: str, collection: dict[str, Any]) -> dict[str, Any]:
    operations = ROLE_OPERATIONS[role]
    mode = collection.get("integration_mode") if operations else None
    pull = mode in {"http_poll", "file_read", "command_probe"}
    return {
        "contract_version": CONTRACT_VERSION,
        "role": role,
        "operations": list(operations),
        "adapter_operations": dict(_ADAPTER_OPERATIONS.get(role, {})),
        "delivery": {
            "integration_mode": mode,
            "refresh_mode": collection.get("refresh_mode") if mode else None,
            "initiator": ("fwrouter" if pull else "external_service") if mode else None,
            "collector_applies_traffic": bool(
                pull and ("traffic_samples" in operations or "accounting_snapshot" in operations)
                and collection["collector_config"].get("apply_traffic")
            ),
        },
        "api_access": management_api_access() if "management_api" in operations else {
            "grants_access": False,
            "registry_routes": [],
        },
    }
