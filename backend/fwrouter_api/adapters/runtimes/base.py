"""Versioned runtime registration contract. Resolvers must not acquire ownership."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from ..registry import CONTRACT_VERSION, AdapterManifest


RUNTIME_ADAPTER_CONTRACT_VERSION = CONTRACT_VERSION
RUNTIME_ID_EXTERNAL_VPN = "external_vpn_module"
RUNTIME_ID_MIHOMO = "mihomo"
RUNTIME_ID_EXTERNAL_EXPLICIT_CLIENT = "external_explicit_client_runtime"
RUNTIME_ID_XRAY = "xray"

RUNTIME_ROLE_VPN_DATAPLANE = "vpn_dataplane"
RUNTIME_ROLE_EXPLICIT_CLIENT = "explicit_client_runtime"
RUNTIME_CAPABILITY_HEALTH = "health"
RUNTIME_CAPABILITY_LIST_SERVERS = "list_servers"
RUNTIME_CAPABILITY_APPLY_SERVER = "apply_server"
RUNTIME_CAPABILITY_APPLY_SELECTOR = "apply_selector"
RUNTIME_CAPABILITY_TRANSPARENT_PROXY = "transparent_proxy"
RUNTIME_CAPABILITY_EXPLICIT_CLIENTS = "explicit_clients"
RUNTIME_CAPABILITY_LOGICAL_GROUP_STATE = "logical_group_state"
RUNTIME_CAPABILITY_LOGICAL_GROUP_STATE_MANY = "logical_group_state_many"
RUNTIME_CAPABILITY_LOGICAL_GROUP_PROBE = "logical_group_probe"
RUNTIME_CAPABILITY_LOGICAL_GROUP_PROBE_MANY = "logical_group_probe_many"
RUNTIME_CAPABILITY_LOGICAL_MEMBER_PROBE = "logical_member_probe"
# Provider-neutral runtime health/recovery contract.  Implementations may
# expose these operations through any native API; core code only uses these
# stable capability names.
RUNTIME_CAPABILITY_ACTIVE_MEMBER_STATE = "active_member_state"
RUNTIME_CAPABILITY_MEMBER_HEALTH = "member_health"
RUNTIME_CAPABILITY_MEMBER_LATENCY = "member_latency"
RUNTIME_CAPABILITY_HEALTH_FRESHNESS = "health_freshness"
RUNTIME_CAPABILITY_MEMBER_RESELECT = "member_reselect"
RUNTIME_CAPABILITY_GROUP_HEALTH_REFRESH = "group_health_refresh"


def external_selection_cache_key(target: str, role: str) -> str:
    if role == RUNTIME_ROLE_EXPLICIT_CLIENT:
        key = f"runtime_adapters.{RUNTIME_ID_EXTERNAL_EXPLICIT_CLIENT}"
        return key if target == RUNTIME_ID_XRAY else f"{key}.{target}"
    return f"external_vpn.active_module.{target}"


@dataclass(frozen=True)
class SelectorEvidence:
    """Trusted, read-only evidence for a specific runtime implementation."""

    config_digest: Callable[[], str | None] | None = None
    require_incarnation: bool = False
    fixed_incarnation: Callable[[], str | None] | None = None
    fixed_target: Callable[..., dict[str, Any]] | None = None


@dataclass(frozen=True)
class RuntimeAdapterRegistration:
    role: str
    adapter_id: str
    capabilities: frozenset[str]
    priority: int
    replacement_targets: frozenset[str]
    resolver: Callable[[], dict[str, Any] | None]
    operations_factory: Callable[[dict[str, Any]], Any | None] | None = None
    contract_version: int = RUNTIME_ADAPTER_CONTRACT_VERSION
    selector_evidence: SelectorEvidence | None = None
    controller_factory: Callable[..., Any] | None = None

    def manifest(self) -> AdapterManifest:
        return AdapterManifest("runtime." + self.role, self.adapter_id,
                               optional=self.capabilities, contract_version=self.contract_version)
