"""Read-only API facade for the secondary UI.

This router intentionally exposes a small projection allowlist instead of
proxying the management API. The secondary UI can read this route family only;
all mutations remain available solely through the existing API contracts.
"""
from __future__ import annotations

import re
import hashlib
from datetime import UTC, datetime, timedelta
from time import monotonic
from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import RedirectResponse

from fwrouter_api.db.connection import readonly_db_session_scope
from fwrouter_api.services.server_inventory import (
    StoredServerInventoryPage,
    list_servers_for_readonly_inventory as list_servers,
)
from fwrouter_api.services.event_contract import sanitize_string
from fwrouter_api.services.events import list_recent_events, safe_human_label
from fwrouter_api.services.external_connections_registry import collection_identity, list_external_connections
from fwrouter_api.services.jobs import get_job_without_cleanup
from fwrouter_api.services.modules import fetch_modules
from fwrouter_api.services.rules_compile import JOB_TYPE_RULES_FULL_UPDATE, LOCK_RULES_APPLY
from fwrouter_api.services.ordinary_event_read_model import project_recent_event_summary
from fwrouter_api.services.rules_state_metadata import list_rules_metadata
from fwrouter_api.services.rules_state_store import get_rules_state
from fwrouter_api.services.runtime_adapters import (
    RUNTIME_ROLE_EXPLICIT_CLIENT,
    RUNTIME_ROLE_VPN_DATAPLANE,
    default_health_cache_applicable,
)
from fwrouter_api.services.server_state import get_routing_global_state
from fwrouter_api.services.state_snapshot import LIVE_HEALTH_TTL_SECONDS
from fwrouter_api.services.live_probe_cache import (
    READONLY_MIHOMO_HEALTH_TTL_SECONDS,
    peek_readonly_mihomo_observation,
    peek_live_probe_cache_with_expiry,
)
from fwrouter_api.adapters.mihomo import DEFAULT_MIHOMO_ADAPTER, MihomoHealth, MihomoRuntimeState
from fwrouter_api.db.schema_state import summarize_schema_state
from fwrouter_api.services.database_schema_read_model import get_cached_schema_state
from fwrouter_api.services.traffic import get_external_traffic_period, period_bounds, readonly_monthly_snapshot
from fwrouter_api.adapters.dns_events_contract import DnsEventsAdapterError
from fwrouter_api.services.dns_events import dns_owner, domain_report
from fwrouter_api.services.subscription import (
    _safe_source_label,
    _source_id,
    _subscription_sources,
    get_subscription_state,
)
from fwrouter_api.services.ui_state import read_ui_settings_inventory_snapshot
from fwrouter_api.services.ui_state_common import KINDS_BY_INVENTORY_ROLE


router = APIRouter()


def _safe_name(value: Any, fallback: str = "") -> str:
    if not isinstance(value, str):
        return fallback
    cleaned = sanitize_string(value).strip()
    if not cleaned or "[REDACTED" in cleaned or len(cleaned) > 160:
        return fallback
    cleaned = re.sub(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s]+", "[link]", cleaned)
    return cleaned


def _opaque_id(kind: str, value: Any) -> str:
    raw = str(value or "")
    return f"{kind}:{hashlib.sha256(raw.encode('utf-8')).hexdigest()[:24]}" if raw else ""


def _category(item: dict[str, Any]) -> str:
    role = str(item.get("inventory_role") or item.get("kind") or "").lower()
    if role in {"lan_client", "client", "lan"}:
        return "lan"
    if role in {"router_core", "routing_core", "infrastructure"}:
        return "network"
    if role in {"external_client", "external_network_client", "external_ingress", "vless_client"}:
        return "external"
    if role in {"service", "service_runtime", "docker_runtime"}:
        return "services"
    if role in {"host_runtime", "host", "host_service"}:
        return "host"
    if role in {"module", "external_module"}:
        return "modules"
    return "network"


def _inventory_modes(row: dict[str, Any]) -> dict[str, str]:
    # egress is the configured direction, not an observation. Only ingress
    # rows resolve global/user/emergency policy; other legacy effective_mode
    # fields can be populated from the previously applied setting.
    modes = {"GLOBAL", "DIRECT", "SELECTIVE", "VPN", "DISABLED", "ENABLED", "FORCED_VPN", "MIXED"}
    result: dict[str, str] = {}
    desired = str(row.get("desired_mode") or "").upper()
    applied = str(row.get("recorded_applied_mode") or "").upper()
    state = str(row.get("apply_state") or "").lower()
    if desired in modes:
        result["desiredMode"] = desired
    if applied in modes:
        result["appliedMode"] = applied
    if state in {"clean", "pending", "applying", "failed"}:
        result["applyState"] = state
    role = str(row.get("inventory_role") or row.get("kind") or "").lower()
    policy = desired
    if role in {"lan_client", "external_network_source", "external_network_client", "lan", "client"}:
        policy = str(row.get("effective_mode") or "").upper()
    if policy in {"DIRECT", "VPN"}:
        result["egress"] = policy
    # The inventory contains no measured, fresh per-subject egress.
    return result


def _inventory_payload(*, clients: dict[str, str] | None = None) -> dict[str, Any]:
    # This is the established UI read model, with live probes disabled. The
    # enclosing read-only DB scope makes accidental SQL writes fail closed.
    snapshot = read_ui_settings_inventory_snapshot(
        role="all", limit=1000, include_inactive=True, live_observations=False,
        include_traffic=False,
    )
    projected: list[dict[str, Any]] = []
    complete = snapshot.complete
    for row in snapshot.items:
        if not isinstance(row, dict):
            complete = False
            continue
        subject_id = row.get("subject_id")
        if not isinstance(subject_id, str) or not subject_id or len(subject_id) > 256:
            complete = False
            continue
        if str(row.get("inventory_role") or row.get("kind") or "").lower() == "vless_client":
            # Group labels, including alias, can be generated from the subscription token.
            grouped = row.get("is_aggregate") or row.get("aggregate_kind") == "xray_subscription"
            label = None if grouped else safe_human_label(row.get("alias"), entity_id=subject_id)
        else:
            label = row.get("display_name") or row.get("alias")
        name = _safe_name(label, "Unnamed device")
        item: dict[str, Any] = {
            "id": _opaque_id("client", subject_id),
            "name": name,
            "category": _category(row),
            "editable": False,
        }
        if clients is not None:
            clients[subject_id] = item["id"]
        address = row.get("ip_address") or row.get("hostname")
        if isinstance(address, str) and address and len(address) <= 255 and re.fullmatch(r"[A-Za-z0-9_.:-]+", address):
            item["address"] = sanitize_string(address)
        if type(row.get("is_active")) is bool:
            item["active"] = row["is_active"]
        item.update(_inventory_modes(row))
        # Existing counters are lifetime/monthly aggregates, not a seven-day
        # interval. Do not map them to weeklyTraffic.
        projected.append(item)

    for module in fetch_modules():
        module_id = str(module.get("module_name") or "").strip()
        if module_id:
            projected.append({
                "id": f"module:{module_id}",
                "name": _safe_name(module_id, "Module"),
                "category": "modules",
                "active": True if module.get("runtime_state") == "running" else False if module.get("runtime_state") == "stopped" else None,
                "editable": False,
            })
    for connection in list_external_connections():
        connection_id = str(connection.get("connection_id") or "").strip()
        if connection_id:
            projected.append({
                "id": _opaque_id("connection", connection_id),
                "name": _safe_name(connection.get("label") or connection.get("system_id"), "Connection"),
                "category": "connections",
                "editable": False,
            })
    return {"items": projected, "complete": complete}


def _inventory_items() -> list[dict[str, Any]]:
    return _inventory_payload()["items"]


def _peek_default_health(role: str, *, timed: bool = False) -> Any:
    if role == RUNTIME_ROLE_VPN_DATAPLANE:
        value = peek_readonly_mihomo_observation(DEFAULT_MIHOMO_ADAPTER)
    elif role == RUNTIME_ROLE_EXPLICIT_CLIENT:
        value = peek_live_probe_cache_with_expiry("state_snapshot.xray_health")
    else:
        return None
    return value if value is not None and default_health_cache_applicable(role) else None


def _server_inventory() -> dict[str, Any]:
    servers = list_servers(limit=1000, observe_runtime=False)
    routing = get_routing_global_state(expire_ttl=False) or {}
    partial = servers.has_more if isinstance(servers, StoredServerInventoryPage) else len(servers) >= 1000
    items: list[dict[str, Any]] = []
    for server in servers[:1000]:
        server_id = server.get("server_id")
        if not isinstance(server_id, str) or not server_id or server_id != server_id.strip():
            partial = True
            continue
        preferences = server.get("preferences") if isinstance(server.get("preferences"), dict) else {}
        ping = server.get("ping") if isinstance(server.get("ping"), dict) else {}
        background = ping.get("background") if isinstance(ping.get("background"), dict) else {}
        status = str(background.get("status") or "unknown").lower()
        state = {"success": "available", "failed": "failed", "unknown": "unknown", "skipped": "unknown"}.get(status, "unknown")
        checked_at = background.get("checked_at")
        item: dict[str, Any] = {
            "id": _opaque_id("server", server_id),
            "name": _safe_name(server.get("server_name"), "VPN server"),
            "present": str(server.get("inventory_state") or "") == "active",
            "canSelect": bool(server.get("selectable")),
            "auto": {
                "enabled": bool(preferences.get("vpn_auto")),
                "eligible": bool(server.get("auto_eligible")),
                "priority": int(preferences.get("vpn_auto_priority") or 0),
                "editable": False,
            },
            "check": {"state": state},
        }
        if server.get("country_code"):
            item["countryCode"] = _safe_name(server.get("country_code"))
        if server.get("provider_name"):
            item["providerName"] = _safe_name(server.get("provider_name"))
        if isinstance(checked_at, str) and checked_at:
            item["check"]["checkedAt"] = checked_at
        latency = background.get("latency_ms")
        if type(latency) is int and latency >= 0:
            item["check"]["latencyMs"] = latency
        items.append(item)

    mode = str(routing.get("desired_mode") or "").upper()
    if mode not in {"DIRECT", "GLOBAL", "SELECTIVE", "VPN"}:
        mode = "unknown"
    server_mode = str(routing.get("server_mode") or "auto")
    raw_target = routing.get("desired_fixed_server_id") if server_mode == "fixed" else routing.get("active_auto_server_id")
    target = _opaque_id("server", raw_target) if raw_target else None
    eligible_count = sum(1 for item in items if item["auto"]["eligible"])
    from fwrouter_api.services.vpn_auto_exclusive import get_vpn_auto_exclusive_source_ref
    source_ref = get_vpn_auto_exclusive_source_ref()
    scope: dict[str, Any] = {"kind": "all"}
    if isinstance(source_ref, str) and source_ref:
        source = next((item for item in _subscription_sources(get_subscription_state().get("metadata"))
                       if _source_id(str(item.get("url") or "")) == source_ref), None)
        scope = {"kind": "subscription", **({"name": _safe_name(_safe_source_label(source), "Subscription")} if source else {})}
    active_server_id = None
    vpn_state = None
    if mode != "DIRECT":
        entry = _peek_default_health(RUNTIME_ROLE_VPN_DATAPLANE)
        observation = _cached_mihomo_health_projection(entry).get("observation", {})
        if observation.get("state") == "running":
            vpn_state = "up"
            cached_id = entry[0].active_server_id
            if isinstance(cached_id, str):
                candidate_id = _opaque_id("server", cached_id)
                if any(item["id"] == candidate_id for item in items):
                    active_server_id = candidate_id
    result = {
        "items": items,
        "activeServerId": active_server_id,
        "selection": {
            "mode": "manual" if server_mode == "fixed" else "auto",
            "targetServerId": target,
            "autoAvailable": eligible_count > 0,
            **({"autoReason": "No eligible VPN servers are recorded."} if eligible_count == 0 else {}),
        },
        "routing": {
            "mode": mode,
            "fallback": str(routing.get("selective_default") or "DIRECT").upper(),
            **({"vpnState": vpn_state} if vpn_state else {}),
        },
        "vpnAuto": {"scope": scope},
    }
    if partial:
        result["complete"] = False
    return result


def _subscriptions() -> dict[str, Any]:
    state = get_subscription_state()
    metadata = state.get("metadata") if isinstance(state.get("metadata"), dict) else {}
    sources: list[dict[str, Any]] = []
    for source in _subscription_sources(metadata):
        url = str(source.get("url") or "")
        if not url:
            continue
        source_ref = _source_id(url)
        label = _safe_source_label(source) or "Subscription"
        sources.append({
            "id": source_ref,
            "name": _safe_name(label, "Subscription"),
            "serverCount": _source_server_count(source_ref),
            "enabled": bool(source.get("enabled", True)),
            "editable": False,
        })
    result: dict[str, Any] = {"sources": sources}
    exclusive = state.get("vpn_auto_exclusive")
    source_ref = exclusive.get("source_ref") if isinstance(exclusive, dict) else None
    if isinstance(source_ref, str):
        result["vpnAutoSourceId"] = source_ref
        selected = next((source for source in sources if source["id"] == source_ref), None)
        result["vpnAutoScope"] = {"kind": "subscription", **({"name": selected["name"]} if selected else {})}
    else:
        result["vpnAutoScope"] = {"kind": "all"}
    return result


def _source_server_count(source_ref: str) -> int:
    from fwrouter_api.db.connection import db_session

    with db_session() as connection:
        row = connection.execute(
            "SELECT COUNT(*) FROM subscription_server_memberships WHERE source_id = ? AND is_active = 1",
            (source_ref,),
        ).fetchone()
    return int(row[0] or 0) if row else 0


def _modules() -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    for module in fetch_modules():
        module_id = str(module.get("module_name") or "").strip()
        if not module_id:
            continue
        desired = str(module.get("desired_state") or "unknown")
        runtime = str(module.get("runtime_state") or "unknown")
        item = {
            "id": f"module:{module_id}",
            "typeId": module_id,
            "typeName": _safe_name(module_id),
            "name": _safe_name(module_id, "Module"),
            "status": {
                "running": "active", "stopped": "disabled", "degraded": "partial", "failed": "unavailable",
            }.get(runtime, "unknown"),
            "enabled": desired == "enabled" if desired in {"enabled", "disabled"} else None,
            "connected": runtime == "running" if runtime in {"running", "failed", "degraded"} else None,
            "configState": str(module.get("apply_state") or "unknown"),
            "configuredSecrets": [],
            "actions": {},
        }
        lifecycle = module.get("lifecycle_mode")
        if isinstance(lifecycle, str) and lifecycle in ("managed", "external", "none"):
            item["lifecycleMode"] = lifecycle
        items.append(item)

    for connection in list_external_connections():
        connection_id = str(connection.get("connection_id") or "").strip()
        if not connection_id:
            continue
        items.append({
            "id": _opaque_id("connection", connection_id),
            "typeId": _safe_name(connection.get("connection_type"), "external"),
            "typeName": _safe_name(connection.get("connection_type"), "External connection"),
            "name": _safe_name(connection.get("label") or connection.get("system_id"), "Connection"),
            "status": "disabled" if not connection.get("enabled") else "unknown",
            "enabled": bool(connection.get("enabled")),
            "connected": None,
            "configState": "saved",
            "configuredSecrets": [],
            "actions": {},
        })
    return {"types": [], "items": items, "complete": True}


def _events() -> dict[str, Any]:
    grouped = list_recent_events(limit=100)
    projected = project_recent_event_summary(grouped)
    items: list[dict[str, Any]] = []
    for category in ("audit", "operational", "diagnostic"):
        for event in projected.get(category, []):
            timestamp = event.get("timestamp") or event.get("created_at")
            message = _safe_name(event.get("message"), "Event")
            level = str(event.get("severity") or event.get("level") or "info").lower()
            items.append({
                "id": _opaque_id("event", event.get("event_id") or event.get("event_code") or event.get("event_type") or "event"),
                "time": timestamp,
                "category": category,
                "level": level if level in {"info", "warning", "error"} else "info",
                "message": message,
            })
    items.sort(key=lambda item: str(item.get("time") or ""), reverse=True)
    return {"items": items, "complete": True}


def _audit_events() -> dict[str, Any]:
    # Category is fixed by the facade. The provider filters before LIMIT and
    # does not read technical logs when only audit events are requested.
    history = list_recent_events(limit=100, event_category="audit")
    items = []
    for event in history["audit"]:
        stamp = event.get("timestamp")
        if not isinstance(stamp, str) or not re.fullmatch(
            r"\d{4}-\d{2}-\d{2}(?: \d{2}:\d{2}:\d{2}|T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2}))",
            stamp,
        ):
            stamp = None
        # AuditEvent has no public message or severity. Match the regular
        # facade defaults and never disclose its actor, action or raw details.
        items.append({
            "id": _opaque_id("event", event["event_id"]),
            "time": stamp,
            "category": "audit",
            "level": "info",
            "message": "Event",
        })
    return {"items": items, "complete": True, "window": "audit"}


def _health() -> dict[str, Any]:
    # The general system projection starts adapter/dataplane probes on cache
    # misses. Consume completed evidence only; unavailable health stays unknown.
    schema = summarize_schema_state(get_cached_schema_state())
    xray = _cached_xray_health_projection(_peek_default_health(RUNTIME_ROLE_EXPLICIT_CLIENT))
    vpn = _cached_mihomo_health_projection(_peek_default_health(RUNTIME_ROLE_VPN_DATAPLANE, timed=True))
    values = {
        "database": _database_component(schema),
        "routing": _health_component("routing", {}),
        "vpn": _health_component("Mihomo runtime", vpn),
        "clients": _health_component("Xray runtime", xray),
        "integrations": _health_component("integrations", {}),
        "vpnWatchdog": _health_component("watchdog", {}),
    }
    return {"components": values}


def _cached_xray_health_projection(entry: tuple[Any, float] | None) -> dict[str, Any]:
    if entry is None:
        return {}
    value, expires_at = entry
    if not isinstance(value, dict) or value.get("error_code") == "RUNTIME_HEALTH_PROBE_FAILED":
        return {}
    state = value.get("runtime_state")
    checked_at = value.get("checked_at")
    if state not in ("running", "degraded", "failed") or not isinstance(checked_at, str):
        return {}
    try:
        checked = datetime.fromisoformat(checked_at)
    except ValueError:
        return {}
    if checked.tzinfo != UTC or checked_at != checked.isoformat(timespec="seconds").replace("+00:00", "Z"):
        return {}
    return _timed_health_projection(state, checked, expires_at, LIVE_HEALTH_TTL_SECONDS)


def _timed_health_projection(state: str, checked: datetime, expires_at: float, ttl: float) -> dict[str, Any]:
    # The applicability guard can outlast the cached entry. Neither clock may extend it.
    now = datetime.now(UTC)
    remaining = expires_at - monotonic()
    if remaining <= 0 or checked > now:
        return {}
    until = min(checked + timedelta(seconds=ttl), now + timedelta(seconds=remaining))
    if until <= now:
        return {}
    return {"observation": {
        "state": state,
        "observed_at": checked.isoformat().replace("+00:00", "Z"),
        "fresh_until": until.isoformat().replace("+00:00", "Z"),
    }}


def _cached_mihomo_health_projection(entry: tuple[Any, float, datetime] | None) -> dict[str, Any]:
    if entry is None:
        return {}
    value, expires_at, checked = entry
    if not isinstance(value, MihomoHealth) or not isinstance(value.details, dict):
        return {}
    if "error" in value.details or "error_code" in value.details:
        return {}
    if value.runtime_state is not MihomoRuntimeState.RUNNING and value.runtime_state is not MihomoRuntimeState.DEGRADED:
        return {}
    return _timed_health_projection(value.runtime_state.value, checked, expires_at, READONLY_MIHOMO_HEALTH_TTL_SECONDS)


def _health_component(name: str, projection: dict[str, Any]) -> dict[str, Any]:
    observation = projection.get("observation") if isinstance(projection.get("observation"), dict) else {}
    reconcile = projection.get("reconcile") if isinstance(projection.get("reconcile"), dict) else {}
    effective = projection.get("effective") if isinstance(projection.get("effective"), dict) else {}
    raw_state = str(observation.get("state") or projection.get("status") or "unknown").lower()
    state_map = {"running": "ok", "active": "ok", "healthy": "ok", "ok": "ok", "degraded": "degraded", "failed": "failed", "stale": "stale", "missing": "failed", "offline": "failed"}
    state = state_map.get(raw_state, "unknown")
    observed_at = observation.get("observed_at")
    issues: list[dict[str, str]] = []
    reason = reconcile.get("reason_code")
    if reason:
        issues.append({"name": str(reason), "severity": "warning" if state in {"unknown", "stale"} else "error", "reason": str(reason)})
    message = projection.get("message")
    if not isinstance(message, str):
        message = effective.get("global_mode")
    safe_summary = _safe_name(message, name) if isinstance(message, str) else name
    return {
        "state": state,
        **({"checkedAt": observed_at} if isinstance(observed_at, str) and observed_at else {}),
        **({"freshUntil": observation["fresh_until"]} if observation.get("fresh_until") else {}),
        "summary": safe_summary,
        "issues": issues,
    }


def _database_component(schema: dict[str, Any]) -> dict[str, Any]:
    ok = schema.get("ok") is True
    return {"state": "ok" if ok else "failed", "summary": "SQLite schema is compatible" if ok else "SQLite schema check failed"}


def _last_rules_update(job_id: Any) -> str | None:
    # Historical result only. A successful job does not prove current enforcement.
    if not isinstance(job_id, str) or not job_id.strip():
        return None
    try:
        job = get_job_without_cleanup(job_id)
    except (ValueError, RecursionError):
        # A corrupt archived result must not hide the current rules snapshot.
        return None
    if (not job or job["job_type"] != JOB_TYPE_RULES_FULL_UPDATE
            or job["lock_key"] != LOCK_RULES_APPLY or job["job_id"] != job_id):
        return None
    if job["status"] in ("failed", "cancelled"):
        return job["status"]
    result = job["result"]
    if (job["status"] != "success" or not job["finished_at"] or not isinstance(result, dict)
            or result.get("__truncated__", False) is not False or result.get("job_id") != job_id
            or result.get("status") != "success" or result.get("job_status") != "success"):
        return None
    if result.get("stage") in ("noop", "version_noop") and result.get("changed") is False:
        return "unchanged"
    if result.get("stage") == "commit" and result.get("changed") is True:
        return "reconciled" if result.get("reconcile_complete") is True else "saved"
    return None


def _rules() -> dict[str, Any]:
    state = get_rules_state()
    metadata = list_rules_metadata()
    by_type = {str(item.get("ruleset_type") or ""): item for item in metadata}
    effective = by_type.get("effective", {})
    effective_meta = effective.get("metadata_json") if isinstance(effective.get("metadata_json"), dict) else {}
    source_counts = effective_meta.get("source_counts") if isinstance(effective_meta.get("source_counts"), dict) else {}
    mapping = {
        "manual": ("manual", "Manual"),
        "directList": ("big_direct", "Direct"),
        "vpnList": ("big_vpn", "VPN"),
        "staticDirect": ("static_direct", "Static direct"),
    }
    groups: dict[str, Any] = {}
    for key, (ruleset_type, label) in mapping.items():
        item = by_type.get(ruleset_type, {})
        metadata_json = item.get("metadata_json") if isinstance(item.get("metadata_json"), dict) else {}
        count_value = metadata_json.get("count", source_counts.get(ruleset_type))
        count = count_value if type(count_value) is int and count_value >= 0 else None
        groups[key] = {
            "source": label,
            "count": count,
            "decision": "DIRECT" if key == "staticDirect" or key == "directList" else "VPN" if key == "vpnList" else "unknown",
            "configuration": "saved" if item.get("status") in {"active", "success"} else "unknown",
            "runtime": "unknown",
        }
    groups["protected"] = {"source": "Protected defaults", "count": None, "decision": "DIRECT", "configuration": "unknown", "runtime": "unknown"}
    # The state reader also supplies DIRECT on an empty database. A later
    # failed update can leave the last successfully saved default intact.
    default = state.get("selective_default")
    default_saved = False
    if (
        state.get("updated_at")
        and state.get("last_success_at")
        and default in {"direct", "vpn"}
        and effective.get("ruleset_id") == "effective"
        and sum(item.get("ruleset_type") == "effective" for item in metadata) == 1
        and effective.get("status") in {"active", "success"}
        and effective_meta.get("selective_default") == default
    ):
        # Global intent may have committed before rules synchronization.
        routing = get_routing_global_state(expire_ttl=False)
        default_saved = routing is None or routing.get("selective_default") == default
    groups["default"] = {
        "source": "Routing default",
        "count": None,
        "decision": _safe_name(state.get("selective_default"), "unknown").upper(),
        "configuration": "saved" if default_saved else "unknown",
        "runtime": "unknown",
    }
    # Rules job status is not evidence of Refilter configuration.
    refilter = {"configuration": "unknown", "runtime": "unknown"}
    outcome = _last_rules_update(state.get("last_update_job_id"))
    if outcome is not None:
        refilter["lastUpdate"] = outcome
    return {"groups": groups, "refilter": refilter}


def _monthly_updated_at(value: Any) -> str | None:
    # Preserve unzoned SQLite wall times as such. External rows can carry arbitrary metadata.
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}[ T][0-9]{2}:[0-9]{2}:[0-9]{2}"
        r"(?:\.[0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])?",
        value,
    ):
        return None
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return stamp.isoformat() if stamp.tzinfo else value


def _monthly_subject_names(subject_ids: list[str]) -> dict[str, str]:
    from fwrouter_api.db.connection import db_session

    if not subject_ids:
        return {}
    placeholders = ",".join("?" for _ in subject_ids)
    with db_session() as connection:
        subjects = connection.execute(
            "SELECT subject_id, subject_role, implementation_kind, alias, display_name "
            f"FROM subjects WHERE subject_id IN ({placeholders})",
            subject_ids,
        ).fetchall()
    labels = {}
    for subject in subjects:
        subject_id = subject["subject_id"]
        label = subject["alias"]
        if (not label and subject["subject_role"] != "vless_client"
                and subject["implementation_kind"] not in KINDS_BY_INVENTORY_ROLE["vless_client"]):
            label = subject["display_name"]
        labels[subject_id] = _safe_name(safe_human_label(label, entity_id=subject_id))
    return labels


def _traffic_monthly() -> dict[str, Any]:
    with readonly_monthly_snapshot() as snapshot:
        rows = snapshot["rows"]
        labels = _monthly_subject_names([row["subject_id"] for row in rows])
        items = []
        for row in rows:
            subject_id = row["subject_id"]
            item = {
                key: row[key]
                for key in (
                    "period_month", "direct_rx_bytes", "direct_tx_bytes",
                    "vpn_rx_bytes", "vpn_tx_bytes", "blocked_rx_bytes", "blocked_tx_bytes",
                    "total_direct_bytes", "total_vpn_bytes", "total_blocked_bytes",
                )
                if key in row
            }
            item["subject_id"] = _opaque_id("client", subject_id)
            if "updated_at" in row:
                item["updated_at"] = _monthly_updated_at(row["updated_at"])
            if labels.get(subject_id):
                item["subjectName"] = labels[subject_id]
            items.append(item)
        return {
            "items": items,
            "complete": snapshot["complete"],
            "aggregation": "subject-calendar-month",
            "source": snapshot["source"],
            "periodTimezone": snapshot["period_timezone"],
            "sampledAt": snapshot["sampled_at"],
            "coverageStartedAt": snapshot["coverage_started_at"],
            "freshness": snapshot["freshness"],
            "accountingEpoch": _opaque_id("epoch", snapshot["epoch_key"]) if snapshot["epoch_key"] else None,
            "retentionMonths": None,
            "lastCollectedAt": None,
            "signalAuthority": None,
        }


@router.get("/", include_in_schema=False)
def ui_next_entry_redirect() -> RedirectResponse:
    return RedirectResponse(url="/ui-next/", status_code=307)


@router.get("/api/{resource}")
def ui_next_read_resource(resource: str, request: Request) -> dict[str, Any]:
    readers = {
        "servers": _server_inventory,
        "inventory": _inventory_payload,
        "subscriptions": _subscriptions,
        "modules": _modules,
        "events": _events,
        "health": _health,
        "rules": _rules,
        "traffic-monthly": _traffic_monthly,
    }
    reader = readers.get(resource)
    if reader is None:
        raise HTTPException(status_code=404, detail="Read-only resource is unavailable")
    if resource == "events":
        windows = request.query_params.getlist("window")
        if windows:
            if windows != ["audit"] or set(request.query_params) != {"window"}:
                raise HTTPException(status_code=422, detail="Read-only journal window is unavailable")
            reader = _audit_events
    try:
        with readonly_db_session_scope():
            return {"ok": True, "data": reader()}
    except Exception as exc:
        # Avoid returning internal paths, SQL, configuration or credentials.
        raise HTTPException(status_code=503, detail="Read-only data is temporarily unavailable") from exc


@router.get("/api/traffic/domains")
def ui_next_domains(request: Request, response: Response) -> dict[str, Any]:
    response.headers['Cache-Control'] = 'no-store'
    return _domain_response(request, None)


@router.get("/api/traffic/period")
def ui_next_traffic_period(request: Request, response: Response) -> dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    sites = request.headers.getlist("sec-fetch-site")
    if sites and sites not in (["same-origin"], ["none"]):
        raise HTTPException(status_code=403, detail="Traffic observations are private",
                            headers={"Cache-Control": "no-store"})
    params = request.query_params
    try:
        if (set(params) - {"weeks", "start", "end", "subject_id"}
                or any(len(params.getlist(k)) != 1 for k in params)):
            raise ValueError
        start, end = period_bounds(*(int(params[k]) if k in params else None for k in ("weeks", "start", "end")))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Invalid traffic period parameters") from exc

    requested = params.get("subject_id")
    try:
        with readonly_db_session_scope():
            subject = None
            if requested is not None:
                if not re.fullmatch(r"client:[0-9a-f]{24}", requested):
                    raise HTTPException(status_code=404, detail="Client is unavailable")
                clients: dict[str, str] = {}
                inventory = _inventory_payload(clients=clients)
                subject = next((key for key, value in clients.items() if value == requested), None)
                if subject is None or not any(row["id"] == requested and row.get("active") is True
                                              for row in inventory["items"]):
                    raise HTTPException(status_code=404, detail="Client is unavailable")
            report = get_external_traffic_period(start=start, end=end, subject_id=subject)
            return {"ok": True, "data": {**report, "clientId": requested}}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=503, detail="Traffic period is unavailable",
                            headers={"Cache-Control": "no-store"}) from exc


@router.get("/api/client/{subject_id}/traffic")
def ui_next_client_traffic(subject_id: str, request: Request, response: Response) -> dict[str, Any]:
    response.headers['Cache-Control'] = 'no-store'
    if not re.fullmatch(r"client:[0-9a-f]{24}", subject_id):
        raise HTTPException(status_code=404, detail="Client is unavailable")
    return _domain_response(request, subject_id)


def _domain_response(request: Request, client_id: str | None) -> dict[str, Any]:
    # The management edge remains the admission boundary. Reject browser
    # subrequests initiated by another origin, including sibling sites.
    sites = request.headers.getlist("sec-fetch-site")
    if sites and sites not in (["same-origin"], ["none"]):
        raise HTTPException(status_code=403, detail="Domain observations are private",
                            headers={"Cache-Control": "no-store"})
    params = request.query_params
    try:
        if (set(params) - {"weeks", "limit", "sort", "direction"}
                or any(len(params.getlist(key)) != 1 for key in params)):
            raise ValueError
        weeks = int(params.get("weeks", "1"))
        limit = int(params.get("limit", "100"))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Invalid domain report parameters") from exc
    try:
        with readonly_db_session_scope():
            clients: dict[str, str] = {}
            inventory = _inventory_payload(clients=clients)
            if client_id is not None and client_id not in clients.values():
                raise HTTPException(status_code=404, detail="Client is unavailable")
            owner = dns_owner(list_external_connections())
            if not owner or (client_id is None and not inventory["complete"]):
                raise HTTPException(status_code=503, detail="Domain observations are unavailable")
            report = domain_report(
                system=owner, clients=clients, client_id=client_id, weeks=weeks, limit=limit,
                client_names={row["id"]: row["name"] for row in inventory["items"]} if client_id is None else None,
                sort=params.get("sort", "queries"), direction=params.get("direction", "desc"),
            )
            if collection_identity(dns_owner(list_external_connections())) != collection_identity(owner):
                raise HTTPException(status_code=503, detail="Domain source changed")
            return {"ok": True, "data": report}
    except HTTPException:
        raise
    except DnsEventsAdapterError as exc:
        raise HTTPException(status_code=422, detail="Invalid domain report parameters") from exc
    except Exception as exc:
        raise HTTPException(status_code=503, detail="Domain observations are unavailable") from exc


@router.get("/api/client/{subject_id}")
def ui_next_client_details(subject_id: str) -> dict[str, Any]:
    if len(subject_id) > 256:
        raise HTTPException(status_code=404, detail="Client is unavailable")
    with readonly_db_session_scope():
        match = next((item for item in _inventory_items() if item["id"] == subject_id), None)
        supports_dns = bool(match and subject_id.startswith("client:") and dns_owner(list_external_connections()))
    if match is None:
        raise HTTPException(status_code=404, detail="Client is unavailable")
    fields = ("id", "name", "address", "category", "active", "egress", "desiredMode", "appliedMode", "applyState")
    data = {key: match[key] for key in fields if key in match}
    if supports_dns:
        data["dnsAvailable"] = True
    return {"ok": True, "data": data}
