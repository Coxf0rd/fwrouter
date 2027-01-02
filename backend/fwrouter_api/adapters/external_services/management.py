"""Data-only contract for external management clients.

The scoped credential registry is independent of the connection registry.
Adapter capabilities describe the API surface and grant no route access.
"""

from __future__ import annotations

from typing import Any

from ..registry import CONTRACT_VERSION

API_V2: dict[str, Any] = {
    "adapter_id": "api_v2",
    "transport": "http",
    "authority": "api_client_registry",
    "capabilities": ("read", "jobs", "events"),
    "credential_scope": "registered_client",
    "grants_access": False,
    "contract_version": CONTRACT_VERSION,
}
EXTERNAL_MANAGEMENT_ADAPTERS = (API_V2,)


def external_management_adapters() -> tuple[dict[str, Any], ...]:
    return tuple(dict(item) for item in EXTERNAL_MANAGEMENT_ADAPTERS)


def management_api_access() -> dict[str, Any]:
    """Document scoped integration routes separately from ordinary API examples."""
    return {
        "grants_access": API_V2["grants_access"],
        "authority": API_V2["authority"],
        "adapter_id": API_V2["adapter_id"],
        "client_kind": "integration",
        "base_path": "/api/v2",
        "loopback_only": True,
        "send_origin": False,
        "registry_routes": [
            {"methods": ["GET", "POST"], "path": "/events/secure/recent", "scope": "events.read"},
            {"methods": ["PATCH"], "path": "/ui/settings/client-list",
             "scope": "ui.client-list.write", "requires": ["If-Match"]},
        ],
    }
