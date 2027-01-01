"""Register reviewed runtime definitions in EXTRA_RUNTIMES. Do not start services on import.

Implement a resolver and operations factory in a sibling module, then add its
RuntimeAdapterRegistration here. A missing owner returns None from the resolver.
Native installation and ownership proof are separate privileged contracts.
"""

from ..managed_components import MIHOMO_AVAILABLE, XRAY_AVAILABLE
from . import base, vpn
from fwrouter_api.core.private import load_family

EXTRA_RUNTIMES: tuple[base.RuntimeAdapterRegistration, ...] = tuple(load_family("runtime"))


def registrations(
    *,
    external_vpn_dataplane_adapter,
    no_runtime_operations,
    managed_mihomo_vpn_dataplane_adapter,
    managed_mihomo_operations,
    external_explicit_client_runtime_adapter,
    managed_xray_explicit_client_runtime_adapter,
) -> tuple[base.RuntimeAdapterRegistration, ...]:
    items = []
    items.append(
        base.RuntimeAdapterRegistration(
            role=base.RUNTIME_ROLE_VPN_DATAPLANE,
            adapter_id=base.RUNTIME_ID_EXTERNAL_VPN,
            capabilities=frozenset({base.RUNTIME_CAPABILITY_TRANSPARENT_PROXY}),
            priority=100,
            replacement_targets=frozenset({base.RUNTIME_ID_MIHOMO}),
            resolver=external_vpn_dataplane_adapter,
            controller_factory=vpn.external_controller,
            operations_factory=no_runtime_operations,
        )
    )
    if MIHOMO_AVAILABLE:
        items.append(
            base.RuntimeAdapterRegistration(
                role=base.RUNTIME_ROLE_VPN_DATAPLANE,
                adapter_id=base.RUNTIME_ID_MIHOMO,
                capabilities=frozenset(
                    {
                        base.RUNTIME_CAPABILITY_HEALTH,
                        base.RUNTIME_CAPABILITY_LIST_SERVERS,
                        base.RUNTIME_CAPABILITY_APPLY_SERVER,
                        base.RUNTIME_CAPABILITY_APPLY_SELECTOR,
                        base.RUNTIME_CAPABILITY_TRANSPARENT_PROXY,
                        base.RUNTIME_CAPABILITY_LOGICAL_GROUP_STATE,
                        base.RUNTIME_CAPABILITY_LOGICAL_GROUP_STATE_MANY,
                        base.RUNTIME_CAPABILITY_LOGICAL_GROUP_PROBE,
                        base.RUNTIME_CAPABILITY_LOGICAL_GROUP_PROBE_MANY,
                        base.RUNTIME_CAPABILITY_LOGICAL_MEMBER_PROBE,
                        base.RUNTIME_CAPABILITY_ACTIVE_MEMBER_STATE,
                        base.RUNTIME_CAPABILITY_MEMBER_HEALTH,
                        base.RUNTIME_CAPABILITY_MEMBER_LATENCY,
                        base.RUNTIME_CAPABILITY_HEALTH_FRESHNESS,
                        base.RUNTIME_CAPABILITY_MEMBER_RESELECT,
                        base.RUNTIME_CAPABILITY_GROUP_HEALTH_REFRESH,
                    }
                ),
                priority=0,
                replacement_targets=frozenset({base.RUNTIME_ID_MIHOMO}),
                resolver=managed_mihomo_vpn_dataplane_adapter,
                selector_evidence=vpn.MIHOMO_EVIDENCE,
                controller_factory=vpn.managed_controller,
                operations_factory=managed_mihomo_operations,
            )
        )
    items.append(
        base.RuntimeAdapterRegistration(
            role=base.RUNTIME_ROLE_EXPLICIT_CLIENT,
            adapter_id=base.RUNTIME_ID_EXTERNAL_EXPLICIT_CLIENT,
            capabilities=frozenset({base.RUNTIME_CAPABILITY_EXPLICIT_CLIENTS}),
            priority=100,
            replacement_targets=frozenset({base.RUNTIME_ID_XRAY}),
            resolver=external_explicit_client_runtime_adapter,
            operations_factory=no_runtime_operations,
        )
    )
    if XRAY_AVAILABLE:
        items.append(
            base.RuntimeAdapterRegistration(
                role=base.RUNTIME_ROLE_EXPLICIT_CLIENT,
                adapter_id=base.RUNTIME_ID_XRAY,
                capabilities=frozenset({base.RUNTIME_CAPABILITY_EXPLICIT_CLIENTS}),
                priority=0,
                replacement_targets=frozenset({base.RUNTIME_ID_XRAY}),
                resolver=managed_xray_explicit_client_runtime_adapter,
                operations_factory=no_runtime_operations,
            )
        )
    return (*items, *EXTRA_RUNTIMES)
