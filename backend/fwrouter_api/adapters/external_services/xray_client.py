"""Reviewed explicit-client identity and traffic contract."""

from typing import Any

from ..runtimes.base import RUNTIME_ID_XRAY

XRAY_CLIENT_PROVIDER = {
    "provider": RUNTIME_ID_XRAY,
    "subject_type": "explicit_external_client",
    "implementation_kind": RUNTIME_ID_XRAY,
    "runtime_binding": "xray_runtime_bindings",
    "identity_match_prefix": "xray-client",
    "traffic_source": "runtime_api",
    "named_counter_prefixes": {"xray_": "xray:"},
    "legacy_subject_prefix": "xray:",
    "client_counter": {
        "prefix": "xray:subject:", "source": "xray_api", "path": "vpn",
        "script_id": "xray_traffic_collect", "initial_activity_kind": "initial_xray_activity",
    },
    "transparent_dataplane_policy": False,
    "virtual_vpn_auto_override": True,
    "auto_handoff_target": "vpn-global",
}

def read_bindings() -> dict[str, dict[str, Any]]:
    from fwrouter_api.services.xray_runtime_state import _load_xray_bindings_state

    state = _load_xray_bindings_state()
    if state.get("error_code"):
        return {}
    result = {}
    for binding in state.get("bindings", []):
        subject_id = str(binding.get("subject_id") or "").strip()
        if not subject_id or subject_id in result:
            return {}
        result[subject_id] = binding
    return result


def materialize(*, requested_by: str, prepare_handoff: bool) -> dict[str, Any]:
    from fwrouter_api.services.xray import materialize_xray_runtime_bindings

    return materialize_xray_runtime_bindings(
        requested_by=requested_by, prepare_mihomo_handoff=prepare_handoff,
    )
