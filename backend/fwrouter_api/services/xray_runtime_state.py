from __future__ import annotations

import json
import sqlite3
import stat
from pathlib import Path
from typing import Any

from fwrouter_api.adapters.xray import DEFAULT_XRAY_ADAPTER
from fwrouter_api.core.config import get_settings
from fwrouter_api.db.connection import db_session
from fwrouter_api.services.artifacts import decode_artifact_json, read_regular_artifact
from fwrouter_api.services.xray_vpn_auto_pending import XRAY_VPN_AUTO_PENDING_KEY


def _xray_bindings_path() -> Path:
    return get_settings().paths.state_dir / "xray" / "fwrouter-bindings.json"


def _load_xray_bindings_state() -> dict[str, Any]:
    path = _xray_bindings_path()
    empty = {
        "bindings_version": 1,
        "generated_at": None,
        "bindings_count": 0,
        "applied_count": 0,
        "bindings": [],
        "handoff_count": 0,
        "handoff_listeners": [],
    }
    try:
        info = path.lstat()
    except FileNotFoundError:
        return empty
    except OSError:
        return {**empty, "error_code": "XRAY_BINDINGS_UNREADABLE"}
    if not stat.S_ISREG(info.st_mode):
        return {**empty, "error_code": "XRAY_BINDINGS_INVALID_SHAPE"}
    try:
        payload = decode_artifact_json(read_regular_artifact(path, maximum_bytes=64 * 1024 * 1024))
    except OSError:
        return {**empty, "error_code": "XRAY_BINDINGS_UNREADABLE"}
    except (ValueError, RecursionError):
        return {**empty, "error_code": "XRAY_BINDINGS_INVALID_JSON"}
    if not isinstance(payload, dict) or not _valid_binding_collections(payload):
        return {**empty, "error_code": "XRAY_BINDINGS_INVALID_SHAPE"}
    return payload


def _valid_binding_collections(payload: dict[str, Any]) -> bool:
    # Older snapshots omit optional collections. Never coerce broken rows
    # or untrusted listener fields into runtime requests.
    for key in ("bindings_count", "applied_count", "client_modes_count", "handoff_count"):
        if key in payload and (type(payload[key]) is not int or payload[key] < 0):
            return False
    for key in ("bindings", "client_modes", "handoff_listeners"):
        rows = payload.get(key, [])
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            return False
        for row in rows:
            handoff = row if key == "handoff_listeners" else row.get("handoff")
            if handoff is None:
                continue
            if not isinstance(handoff, dict):
                return False
            port = handoff.get("port")
            if isinstance(port, str) and port.isascii() and port.isdecimal() and len(port) <= 5:
                port = int(port)
            if type(port) is not int or not 1 <= port <= 65535:
                return False
    return True


def xray_runtime_not_configured(
    *,
    module: dict[str, Any] | None,
    subjects: list[dict[str, Any]],
    bindings: dict[str, Any],
    adapter: Any | None = None,
) -> bool:
    """Identify an unconfigured Xray integration before skipping runtime health.

    Unknown, malformed, or residual state is deliberately treated as applicable
    so existing reconciliation continues to report real drift and failures.
    """
    adapter = adapter or DEFAULT_XRAY_ADAPTER
    if module is not None:
        return False
    if any(
        str(subject.get("implementation_kind") or "") == "xray"
        and not bool(subject.get("is_deleted"))
        for subject in subjects
    ):
        return False
    # Snapshot subject lists are intentionally bounded. Prove absence from the
    # durable table as well, so an Xray client beyond that page remains visible.
    try:
        with db_session() as connection:
            persisted_subject = connection.execute(
                "SELECT 1 FROM subjects WHERE implementation_kind = 'xray' AND is_deleted = 0 LIMIT 1"
            ).fetchone()
            pending_workflow = connection.execute(
                "SELECT value_json FROM settings WHERE key = ? LIMIT 1",
                (XRAY_VPN_AUTO_PENDING_KEY,),
            ).fetchone()
    except sqlite3.Error:
        return False
    if persisted_subject is not None:
        return False
    if pending_workflow is not None:
        try:
            state = decode_artifact_json(pending_workflow["value_json"])
        except (TypeError, ValueError):
            return False
        if (
            not isinstance(state, dict)
            or state.get("pending") is not False
            or state.get("status") != "applied"
            or state.get("workflow") is not None
            or type(state.get("revision")) is not int
            or type(state.get("applied_revision")) is not int
            or state["revision"] < 1
            or state["revision"] != state["applied_revision"]
        ):
            return False

    if not isinstance(bindings, dict) or bindings.get("error_code"):
        return False
    if type(bindings.get("bindings_version")) is not int or bindings["bindings_version"] != 1:
        return False
    allowed_keys = {
        "bindings_version",
        "generated_at",
        "bindings_count",
        "applied_count",
        "bindings",
        "handoff_count",
        "handoff_listeners",
        "client_modes_count",
        "client_modes",
        "error_code",
    }
    if set(bindings) - allowed_keys:
        return False
    if bindings.get("generated_at") is not None and not isinstance(bindings.get("generated_at"), str):
        return False
    for key in ("bindings", "handoff_listeners"):
        if not isinstance(bindings.get(key), list) or bindings[key]:
            return False
    client_modes = bindings.get("client_modes", [])
    if not isinstance(client_modes, list) or client_modes:
        return False
    if "client_modes_count" in bindings and (
        type(bindings["client_modes_count"]) is not int or bindings["client_modes_count"] != 0
    ):
        return False
    for key in ("bindings_count", "applied_count", "handoff_count"):
        value = bindings.get(key)
        if type(value) is not int or value != 0:
            return False

    try:
        from fwrouter_api.services.xray_generation_checkpoint import _xray_generation_checkpoint_path, generation_checkpoint_state

        config_path = Path(
            getattr(adapter, "config_path", get_settings().paths.state_dir / "xray" / "config.json")
        )
        if generation_checkpoint_state(_xray_generation_checkpoint_path(adapter)) != "absent":
            return False
        try:
            config_path.lstat()
        except FileNotFoundError:
            return True
        return False
    except (OSError, TypeError, ValueError):
        return False


def _module_state(module_name: str) -> dict[str, Any] | None:
    with db_session() as connection:
        row = connection.execute(
            """
            SELECT module_name, desired_state, lifecycle_mode, runtime_state, apply_state,
                   status_text, error_code, error_message, updated_at
            FROM modules
            WHERE module_name = ?
            """,
            (module_name,),
        ).fetchone()

    return dict(row) if row is not None else None


def xray_ownership_released(module: dict[str, Any] | None) -> bool:
    # Continue observing registered runtimes, including external ones. Only
    # a managed owner can attest a managed binding or update the module row.
    return module is not None and module.get("lifecycle_mode") in {"external", "none"}


def _xray_config_egress_summary() -> dict[str, Any]:
    config_path = Path(getattr(DEFAULT_XRAY_ADAPTER, "config_path", get_settings().paths.state_dir / "xray" / "config.json"))

    if not config_path.exists():
        return {
            "state": "missing_config",
            "traffic_available": False,
            "config_path": str(config_path),
            "outbounds_count": 0,
            "outbounds": [],
            "reason": "xray_config_missing",
        }

    try:
        payload = decode_artifact_json(read_regular_artifact(config_path, maximum_bytes=64 * 1024 * 1024))
    except (OSError, ValueError) as exc:
        return {
            "state": "invalid_config",
            "traffic_available": False,
            "config_path": str(config_path),
            "outbounds_count": 0,
            "outbounds": [],
            "reason": "xray_config_invalid_json",
            "error": {"line": getattr(exc, "lineno", None), "column": getattr(exc, "colno", None)},
        }

    raw_outbounds = payload.get("outbounds") if isinstance(payload, dict) else []
    outbounds = [
        {
            "tag": outbound.get("tag"),
            "protocol": outbound.get("protocol"),
        }
        for outbound in (raw_outbounds if isinstance(raw_outbounds, list) else [])
        if isinstance(outbound, dict)
    ]

    if not outbounds:
        return {
            "state": "missing_outbound",
            "traffic_available": False,
            "config_path": str(config_path),
            "outbounds_count": 0,
            "outbounds": [],
            "reason": "xray_outbound_missing",
        }

    non_blackhole = [
        outbound
        for outbound in outbounds
        if str(outbound.get("protocol") or "").lower() != "blackhole"
    ]
    if not non_blackhole:
        return {
            "state": "blocked",
            "traffic_available": False,
            "config_path": str(config_path),
            "outbounds_count": len(outbounds),
            "outbounds": outbounds,
            "reason": "xray_outbound_blackhole",
        }

    return {
        "state": "configured",
        "traffic_available": True,
        "config_path": str(config_path),
        "outbounds_count": len(outbounds),
        "outbounds": outbounds,
        "reason": "xray_has_non_blackhole_outbound",
    }


def _is_xray_supported_server_config(raw: dict[str, Any] | None) -> tuple[bool, str]:
    if not isinstance(raw, dict):
        return False, "server_raw_missing"
    # Clients always reach the selected server through Mihomo. Eligibility
    # follows the downstream adapter, independent of Xray export support.
    from fwrouter_api.adapters.protocol_integration import integration_for_proxy, project_mihomo_protocol_proxy

    topology = raw.get("_fwrouter_topology")
    if isinstance(topology, dict) and topology.get("kind") == "logical_profile":
        endpoints = topology.get("endpoints")
        if not isinstance(endpoints, list) or not endpoints:
            return False, "server_endpoints_missing"
        candidates = [item.get("runtime") if isinstance(item, dict) else None for item in endpoints]
    else:
        candidates = [raw]
    for endpoint in candidates:
        if not isinstance(endpoint, dict):
            return False, "server_raw_missing"
        integration = integration_for_proxy(endpoint)
        if integration is None or integration.project_mihomo is None:
            return False, "server_protocol_unsupported"
        result = project_mihomo_protocol_proxy(endpoint)
        if result.issues or not result.proxy:
            return False, "server_projection_invalid"
        if not str(result.proxy.get("server") or "").strip() or not result.proxy.get("port"):
            return False, "server_endpoint_missing"
    return True, "supported"


def _load_server_config_for_xray_binding(server_id: str | None) -> dict[str, Any] | None:
    normalized_server_id = str(server_id or "").strip()
    if not normalized_server_id:
        return None

    with db_session() as connection:
        row = connection.execute(
            """
            SELECT server_id, server_name, raw_json
            FROM servers
            WHERE server_id = ?
              AND inventory_state = 'active'
            """,
            (normalized_server_id,),
        ).fetchone()

    if row is None:
        return None

    try:
        raw = json.loads(row["raw_json"] or "{}")
    except json.JSONDecodeError:
        return None

    if not isinstance(raw, dict):
        return None

    runtime_name = (
        str(raw.get("_fwrouter_runtime_name") or raw.get("name") or row["server_name"] or "").strip()
        or str(row["server_name"])
    )

    return {
        "server_id": row["server_id"],
        "server_name": row["server_name"],
        "runtime_name": runtime_name,
        "raw": raw,
    }


def _xray_materializable_egress_candidate() -> dict[str, Any]:
    from fwrouter_api.services.servers import ensure_routing_global_state

    routing = ensure_routing_global_state()
    server_mode = str(routing.get("server_mode") or "auto")
    selected_server_id = None
    selected_server_source = None

    fixed_server_id = routing.get("applied_fixed_server_id") or routing.get("desired_fixed_server_id")
    if server_mode == "fixed" and fixed_server_id:
        selected_server_id = str(fixed_server_id)
        selected_server_source = "global_fixed"
    elif routing.get("active_auto_server_id"):
        selected_server_id = str(routing.get("active_auto_server_id"))
        selected_server_source = "vpn_auto"

    if not selected_server_id:
        return {
            "ok": False,
            "reason": "selected_server_missing",
            "routing": {
                "server_mode": server_mode,
                "desired_mode": routing.get("desired_mode"),
                "applied_mode": routing.get("applied_mode"),
                "active_auto_server_id": routing.get("active_auto_server_id"),
            },
        }

    server_config = _load_server_config_for_xray_binding(selected_server_id)
    raw = server_config.get("raw") if isinstance(server_config, dict) else None
    supported, reason = _is_xray_supported_server_config(raw if isinstance(raw, dict) else None)

    return {
        "ok": supported,
        "reason": reason,
        "selected_server_id": selected_server_id,
        "selected_server_source": selected_server_source,
        "server_name": server_config.get("server_name") if isinstance(server_config, dict) else None,
        "server_shape": {
            "type": raw.get("type") if isinstance(raw, dict) else None,
            "network": raw.get("network") if isinstance(raw, dict) else None,
            "tls": raw.get("tls") if isinstance(raw, dict) else None,
            "has_reality_opts": isinstance(raw.get("reality-opts"), dict) if isinstance(raw, dict) else False,
            "has_uuid": bool(raw.get("uuid")) if isinstance(raw, dict) else False,
        },
    }


def _sync_xray_module_runtime_state(
    *,
    module: dict[str, Any],
    runtime_running: bool,
    forced_vpn_ready: bool,
    traffic_available: bool,
    message: str,
) -> dict[str, Any] | None:
    if module.get("lifecycle_mode") != "managed" or module.get("desired_state") != "enabled":
        return module

    runtime_state = "running" if runtime_running else "not_configured"
    apply_state = "clean" if forced_vpn_ready else "pending"

    if runtime_running and not traffic_available:
        runtime_state = "running"
        apply_state = "pending"

    current_runtime_state = str(module.get("runtime_state") or "")
    current_apply_state = str(module.get("apply_state") or "")
    current_status_text = str(module.get("status_text") or "")

    if (
        current_runtime_state != runtime_state
        or current_apply_state != apply_state
        or current_status_text != message
        or module.get("error_code") is not None
        or module.get("error_message") is not None
    ):
        with db_session() as connection:
            changed = connection.execute(
                """
                UPDATE modules
                SET
                    runtime_state = ?,
                    apply_state = ?,
                    status_text = ?,
                    error_code = NULL,
                    error_message = NULL,
                    updated_at = CURRENT_TIMESTAMP
                WHERE module_name = 'xray' AND lifecycle_mode = 'managed' AND desired_state = 'enabled'
                """,
                (runtime_state, apply_state, message),
            )
            if changed.rowcount != 1:
                return None
    else:
        current = _module_state("xray")
        if not current or current["lifecycle_mode"] != "managed" or current["desired_state"] != "enabled":
            return None

    updated = dict(module)
    updated["runtime_state"] = runtime_state
    updated["apply_state"] = apply_state
    updated["status_text"] = message
    updated["error_code"] = None
    updated["error_message"] = None
    return updated
