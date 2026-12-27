"""Reviewed Tailscale external-ingress adapter contract.

The adapter owns provider identity and network discovery hints. Runtime probing,
subject persistence and routing policy remain Core-owned consumers of this
contract.
"""

from __future__ import annotations

from typing import Any

TAILSCALE_ADAPTER_ID = "tailscale"
TAILSCALE_INTERFACE_PREFIX = "tailscale"
TAILSCALE_IPV4_CIDR = "100.64.0.0/10"

TAILSCALE_INGRESS_PROVIDER: dict[str, Any] = {
    "provider": TAILSCALE_ADAPTER_ID,
    "module_concept": TAILSCALE_ADAPTER_ID,
    "subject_type": "external_network_client",
    "implementation_kind": TAILSCALE_ADAPTER_ID,
    "display_label": "Tailscale",
    "identity_kind": "tailscale_ip",
    "named_counter_prefixes": {"tailscale_node_": "tailscale-node:", "tailscale_": "tailscale-node:"},
    "ingress_interface": "tailscale0",
    "ingress_interface_prefix": TAILSCALE_INTERFACE_PREFIX,
    "payload_source_cidr": TAILSCALE_IPV4_CIDR,
    "router_dns": True,
    "service_traffic_policy": "direct_immune",
    "location": "host",
    "integration_mode": "command_probe",
    "refresh_mode": "interval",
    "runtime_available_message": (
        "External ingress status is available through the allowlisted host probe."
    ),
    "collector_config": {
        "script_id": "tailscale_status",
        "interval_seconds": 3600,
        "timeout_seconds": 20,
        "apply_traffic": False,
    },
    "runtime_probe": {
        "script_id": "tailscale_status",
        "cache_key": "external_ingress.runtime.tailscale",
        "ttl_seconds": 5.0,
    },
    "status_mapping": {
        "self_field": "Self",
        "self_hostname_fields": ("HostName", "DNSName", "Name"),
        "self_address_fields": ("TailscaleIPs", "Addresses"),
        "self_identity_fields": ("ID", "NodeID", "IDShort"),
        "self_online_field": "Online",
        "self_state_field": "BackendState",
        "running_state": "Running",
        "peer_collection_fields": ("Peer", "Peers"),
        "peer_identity_fields": ("ID", "NodeID", "IDShort"),
        "peer_name_fields": ("HostName", "DNSName", "Name"),
        "peer_address_fields": ("TailscaleIPs", "Addresses"),
        "peer_user_fields": ("User", "UserName"),
        "peer_online_field": "Online",
        "legacy_subject_id_template": "tailscale-node:{external_id}",
        "peer_routing_hint_fields": (
            "through_fwrouter",
            "fwrouter_routed",
            "routed_via_server",
            "UsesExitNode",
            "ExitNode",
            "UsesThisServerAsExit",
        ),
    },
}
