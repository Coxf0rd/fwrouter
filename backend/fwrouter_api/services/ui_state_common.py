from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
from typing import Any

from fwrouter_api.db.connection import db_session
from fwrouter_api.services.jobs import get_active_lock_lease, get_job_without_cleanup
from fwrouter_api.services.live_probe_cache import get_live_probe_cache, peek_live_probe_cache
from fwrouter_api.services.subject_policy import list_subjects_with_effective_state
from fwrouter_api.services.subject_taxonomy import external_network_source_display_contract
from fwrouter_api.services.subject_groups import XRAY_SUBSCRIPTION_GROUP_PREFIX, xray_subscription_group_from_row
from fwrouter_api.services.ui_text import _ui_text_title
from fwrouter_api.services.health_contract import max_health, normalize_health_state
from fwrouter_api.services.traffic import ExternalTrafficOwnerConflict, ExternalTrafficSourceUnavailable, get_external_traffic_accounting_owner, get_external_traffic_monthly


XRAY_INTERNAL_PREFIXES = ("sub-", "vpn-auto-")
XRAY_SUBSCRIPTION_ACTIVE_WINDOW_SECONDS = 24 * 60 * 60
TRAFFIC_METRIC_KEYS = (
    "direct_rx_bytes",
    "direct_tx_bytes",
    "vpn_rx_bytes",
    "vpn_tx_bytes",
)
DEFAULT_TRAFFIC_PANEL_KEYS = ["vpn_rx_bytes", "vpn_tx_bytes"]
INVENTORY_ROLE_BY_KIND = {
    "lan": "lan_client",
    "external_network_client": "external_network_source",
    "explicit_external_client": "vless_client",
    "docker": "docker_runtime",
    "host": "host_runtime",
    "fwrouter": "router_core",
}
INVENTORY_ROLE_ALIASES = {
    "lan": "lan_client",
    "lan_client": "lan_client",
    "external_network": "external_network_source",
    "external_network_source": "external_network_source",
    "vless": "vless_client",
    "client_core": "vless_client",
    "vless_client": "vless_client",
    "docker": "docker_runtime",
    "docker_runtime": "docker_runtime",
    "host": "host_runtime",
    "host_runtime": "host_runtime",
    "router": "router_core",
    "router_core": "router_core",
}
KINDS_BY_INVENTORY_ROLE = {
    "lan_client": {"lan"},
    "external_network_source": {"external_network_client", "tailscale", "tailscale_node"},
    "vless_client": {"explicit_external_client", "xray"},
    "docker_runtime": {"docker"},
    "host_runtime": {"host"},
    "router_core": {"fwrouter"},
}


DOMAIN_CATEGORY_BY_INVENTORY_ROLE = {
    "lan_client": "local_client",
    "vless_client": "external_client",
    "external_network_source": "external_network_source",
    "docker_runtime": "service",
    "host_runtime": "service",
    "router_core": "infrastructure",
}
IMPLEMENTATION_LABELS = {
    "lan": "LAN",
    "xray": "Xray/VLESS",
    "explicit_external_client": "Xray/VLESS",
    "tailscale": "Tailscale",
    "tailscale_node": "Tailscale",
    "docker": "Docker",
    "host": "Host",
    "fwrouter": "FWRouter",
    "mihomo": "Mihomo",
}


__all__ = ['XRAY_INTERNAL_PREFIXES', 'XRAY_SUBSCRIPTION_ACTIVE_WINDOW_SECONDS', 'TRAFFIC_METRIC_KEYS', 'DEFAULT_TRAFFIC_PANEL_KEYS', 'INVENTORY_ROLE_BY_KIND', 'INVENTORY_ROLE_ALIASES', 'KINDS_BY_INVENTORY_ROLE', 'DOMAIN_CATEGORY_BY_INVENTORY_ROLE', 'IMPLEMENTATION_LABELS', 'list_subjects_with_effective_state', '_inventory_role_for_kind', '_domain_category_for_inventory_role', '_implementation_label_for_kind', '_display_system_id_for_external_network_source', '_normalize_inventory_role', '_month_key', '_parse_ui_timestamp', '_subscription_group_token', '_subscription_client_for_group', '_subscription_client_recent', '_confirmed_activity_state', '_activity_state', '_xray_subject_recent_activity_ids', '_subject_health_by_subject_for_ui', '_aggregate_subject_health', '_normalize_traffic_metric_keys', '_subject_traffic_metric_keys', '_panel_traffic_metrics', '_traffic_maps', '_load_traffic_maps', '_traffic_source_meta', '_populate_traffic', '_subscription_client_map', '_load_subscription_client_map', '_list_effective_subjects_for_ui', '_effective_state_by_subject_for_ui', '_active_user_override_modes', '_human_xray_email', '_xray_internal', '_xray_service_subject', '_xray_legacy_subscription_shadow', '_localpart', '_xray_subscription_group', '_sum_month_breakdowns', '_latest_text', '_xray_group_mode', '_xray_opaque_subscription_label', '_row_bool', '_active_job', '_job_summary', '_system_subject_counts']


def _inventory_role_for_kind(kind: Any) -> str:
    normalized = str(kind or "").strip().lower()
    if normalized in {"tailscale", "tailscale_node"}:
        return "external_network_source"
    if normalized == "xray":
        return "vless_client"
    return INVENTORY_ROLE_BY_KIND.get(normalized, "unknown")


def _domain_category_for_inventory_role(role: Any) -> str:
    normalized = _normalize_inventory_role(role)
    return DOMAIN_CATEGORY_BY_INVENTORY_ROLE.get(normalized, "local_client")


def _implementation_label_for_kind(kind: Any) -> str:
    normalized = str(kind or "").strip().lower()
    return IMPLEMENTATION_LABELS.get(normalized, str(kind or "").strip())


def _display_system_id_for_external_network_source(value: Any) -> str:
    normalized = str(value or "").strip().lower()
    contract = external_network_source_display_contract(normalized)
    if contract:
        return str(contract["system_id"])
    slug = "".join(character if character.isalnum() else "-" for character in normalized).strip("-")
    return f"external-network-{slug}" if slug else "external_network_source"


def _normalize_inventory_role(role: Any) -> str:
    normalized = str(role or "all").strip().lower()
    if normalized in {"", "all"}:
        return "all"
    return INVENTORY_ROLE_ALIASES.get(normalized, normalized)


def _month_key(timestamp: datetime | None = None) -> str:
    current = timestamp or datetime.now(timezone.utc)
    return current.strftime("%Y-%m")


def _parse_ui_timestamp(value: Any) -> datetime | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _subscription_group_token(group_subject_id: str) -> str:
    normalized = str(group_subject_id or "").strip().lower()
    if not normalized.startswith(XRAY_SUBSCRIPTION_GROUP_PREFIX):
        return ""
    return normalized[len(XRAY_SUBSCRIPTION_GROUP_PREFIX):].strip()


def _subscription_client_for_group(group_subject_id: str, subscription_map: dict[str, dict[str, Any]]) -> dict[str, Any]:
    key = _subscription_group_token(group_subject_id)
    if key.startswith("sub-") and len(key) == 14:
        for token, client in subscription_map.items():
            if hashlib.sha1(token.encode("utf-8")).hexdigest()[:10] == key[4:]:
                return client
    return subscription_map.get(key, {})


def _subscription_client_recent(subscription_client: dict[str, Any]) -> bool:
    if not subscription_client or not bool(subscription_client.get("enabled")):
        return False
    seen_at = _parse_ui_timestamp(subscription_client.get("last_seen_at"))
    if seen_at is None:
        return False
    age = datetime.now(timezone.utc) - seen_at
    return timedelta(seconds=0) <= age <= timedelta(seconds=XRAY_SUBSCRIPTION_ACTIVE_WINDOW_SECONDS)


def _timestamp_age_ok(timestamp: datetime | None) -> bool:
    if timestamp is None:
        return False
    age = datetime.now(timezone.utc) - timestamp
    return timedelta(seconds=0) <= age <= timedelta(seconds=XRAY_SUBSCRIPTION_ACTIVE_WINDOW_SECONDS)


def _latest_timestamp(values: list[datetime | None]) -> datetime | None:
    present = [value for value in values if value is not None]
    return max(present) if present else None


def _confirmed_activity_state(
    *,
    enabled: bool = True,
    runtime_present: bool = False,
    last_seen_at: Any = None,
    last_traffic_at: Any = None,
    subscription_client: dict[str, Any] | None = None,
    subscription_group: bool = False,
) -> dict[str, Any]:
    traffic_at = _parse_ui_timestamp(last_traffic_at)
    subscription_seen_at = None
    if subscription_client and bool(subscription_client.get("enabled")):
        subscription_seen_at = _parse_ui_timestamp(subscription_client.get("last_seen_at"))

    last_activity = _latest_timestamp([traffic_at, subscription_seen_at])
    online = bool(enabled) and _timestamp_age_ok(last_activity)
    if not enabled:
        reason = "disabled"
    elif online and traffic_at is not None and traffic_at == last_activity:
        reason = "traffic_seen"
    elif online and subscription_group:
        reason = "profile_seen_24h"
    elif online:
        reason = "profile_seen_24h"
    elif last_activity is not None:
        reason = "stale_seen"
    elif runtime_present:
        reason = "runtime_present"
    else:
        reason = "unknown"

    return {
        "online": online,
        "is_active": online,
        "runtime_present": bool(runtime_present),
        "last_activity_at": last_activity.isoformat() if last_activity else None,
        "activity_reason": reason,
        "activity_reason_label": _ui_text_title("inventory.activity", reason) or reason,
    }


def _activity_state(
    *,
    is_active: bool,
    last_seen_at: Any = None,
    last_traffic_at: Any = None,
    enabled: bool = True,
    subscription_recent: bool = False,
    subscription_client: dict[str, Any] | None = None,
    subscription_group: bool = False,
) -> dict[str, Any]:
    if subscription_client is None and subscription_recent:
        subscription_client = {"enabled": True, "last_seen_at": last_seen_at}
    return _confirmed_activity_state(
        enabled=enabled,
        runtime_present=is_active,
        last_seen_at=last_seen_at,
        last_traffic_at=last_traffic_at,
        subscription_client=subscription_client,
        subscription_group=subscription_group,
    )


def _xray_subject_recent_activity_ids() -> set[str]:
    subscription_map = _subscription_client_map()
    with db_session() as connection:
        rows = connection.execute(
            """
            SELECT
                s.subject_id,
                s.display_name,
                s.alias,
                s.is_active,
                s.last_seen_at,
                s.last_traffic_at,
                json_extract(s.metadata_json, '$.detail.email') AS email,
                json_extract(s.metadata_json, '$.detail.enabled') AS enabled
            FROM subjects AS s
            WHERE s.implementation_kind = 'xray'
              AND s.is_deleted = 0
              AND s.is_active = 1
              AND COALESCE(json_extract(s.metadata_json, '$.detail.enabled'), 1) = 1
            """,
        ).fetchall()
    result: set[str] = set()
    for row in rows:
        group = _xray_subscription_group(row)
        subscription_client = (
            _subscription_client_for_group(group[0], subscription_map)
            if group is not None
            else subscription_map.get(_localpart(str(row["email"] or "")))
        )
        activity = _confirmed_activity_state(
            enabled=_row_bool(row, "enabled"),
            runtime_present=_row_bool(row, "is_active"),
            last_seen_at=row["last_seen_at"],
            last_traffic_at=row["last_traffic_at"],
            subscription_client=subscription_client,
            subscription_group=group is not None,
        )
        if activity["online"]:
            result.add(str(row["subject_id"]))
    return result



def _normalize_traffic_metric_keys(value: Any) -> list[str]:
    if not isinstance(value, list):
        return list(DEFAULT_TRAFFIC_PANEL_KEYS)
    normalized: list[str] = []
    for item in value:
        key = str(item or "").strip()
        if key not in TRAFFIC_METRIC_KEYS:
            continue
        if key in normalized:
            continue
        normalized.append(key)
        if len(normalized) >= 2:
            break
    if len(normalized) == 2:
        return normalized
    return list(DEFAULT_TRAFFIC_PANEL_KEYS)


def _subject_traffic_metric_keys(subject_id: str, display_settings: dict[str, Any]) -> list[str]:
    preferences = display_settings.get("subject_traffic_preferences")
    if isinstance(preferences, dict):
        keys = preferences.get(subject_id)
        return _normalize_traffic_metric_keys(keys)
    return list(DEFAULT_TRAFFIC_PANEL_KEYS)


def _panel_traffic_metrics(subject_id: str, month_breakdown: dict[str, Any], display_settings: dict[str, Any],
                           *, source_meta: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    metric_keys = _subject_traffic_metric_keys(subject_id, display_settings)
    meta = source_meta or month_breakdown
    external = bool(meta.get("traffic_external", meta.get("traffic_source") not in {None, "fwrouter"}))
    result = []
    for key in metric_keys:
        value = month_breakdown.get(key, None if external else 0)
        available = type(value) is int and value >= 0 and meta.get("traffic_state", "available") == "available"
        result.append({
            "key": key,
            "label": _ui_text_title("traffic.metric", key) or key,
            "bytes": value if available else None,
            "available": available,
        })
    return result


def _traffic_maps() -> tuple[dict[str, int], dict[str, int], dict[str, dict[str, int]]]:
    from fwrouter_api.services.traffic import _traffic_owner_identity
    def selected_identity() -> str:
        try:
            return _traffic_owner_identity(get_external_traffic_accounting_owner())
        except ExternalTrafficOwnerConflict:
            return "owner_conflict"
    source_key = selected_identity()
    def load_selected():
        if selected_identity() != source_key:
            raise ExternalTrafficSourceUnavailable("Traffic source changed before projection.")
        result = _load_traffic_maps()
        if selected_identity() != source_key:
            raise ExternalTrafficSourceUnavailable("Traffic source changed during projection.")
        return result
    try:
        result = get_live_probe_cache("ui_state.traffic_maps." + source_key, ttl_seconds=5.0, loader=load_selected)
        if selected_identity() == source_key:
            return result
    except ExternalTrafficSourceUnavailable:
        pass
    return {}, {}, {"_traffic_source_meta": {"traffic_source": "external_metrics", "traffic_external": True,
                                              "traffic_state": "unavailable", "traffic_available": False}}


def _load_traffic_maps() -> tuple[dict[str, int], dict[str, int], dict[str, dict[str, int]]]:
    current_month = _month_key()
    try:
        accounting_owner = get_external_traffic_accounting_owner()
    except ExternalTrafficOwnerConflict:
        accounting_owner = True
    if accounting_owner:
        try:
            payload = get_external_traffic_monthly()
            rows = payload.get("traffic_monthly", [])
            state = str(payload.get("source_state") or "available")
            source_meta = {
                "traffic_source": str(payload.get("source") or "external_metrics"),
                "traffic_external": True,
                "traffic_state": state,
                "traffic_accounting_epoch": payload.get("accounting_epoch"),
                "traffic_coverage_started_at": payload.get("coverage_started_at"),
                "traffic_period_timezone": payload.get("period_timezone"),
                "traffic_available": state == "available" and bool(rows),
            }
        except (ExternalTrafficOwnerConflict, ExternalTrafficSourceUnavailable):
            rows = []
            source_meta = {"traffic_source": "external_metrics", "traffic_external": True,
                           "traffic_state": "unavailable", "traffic_available": False}
        total_map: dict[str, int] = {}
        month_map: dict[str, int] = {}
        month_breakdown_map: dict[str, dict[str, Any]] = {}
        incomplete: set[str] = set()
        for row in rows:
            subject_id = str(row["subject_id"])
            current = row.get("period_month") == current_month
            values = [row.get(key) for key in ("total_direct_bytes", "total_vpn_bytes", "total_blocked_bytes")]
            if all(type(value) is int for value in values):
                total_map[subject_id] = total_map.get(subject_id, 0) + sum(values)
                if current:
                    month_map[subject_id] = sum(values)
            else:
                incomplete.add(subject_id)
            month_breakdown = month_breakdown_map.setdefault(subject_id, {
                "direct_rx_bytes": None, "direct_tx_bytes": None, "vpn_rx_bytes": None, "vpn_tx_bytes": None,
                "direct_rx_total_bytes": None, "direct_tx_total_bytes": None,
                "vpn_rx_total_bytes": None, "vpn_tx_total_bytes": None,
            })
            if current:
                month_breakdown["traffic_blocked_observed"] = type(row.get("total_blocked_bytes")) is int
            for key in TRAFFIC_METRIC_KEYS:
                value = row.get(key)
                if type(value) is int:
                    total_key = key.replace("_bytes", "_total_bytes")
                    month_breakdown[total_key] = (month_breakdown[total_key] or 0) + value
                    if current:
                        month_breakdown[key] = value
        for subject_id in incomplete:
            total_map.pop(subject_id, None)
        month_breakdown_map["_traffic_source_meta"] = source_meta
        return total_map, month_map, month_breakdown_map
    with db_session() as connection:
        rows = connection.execute(
            """
            SELECT
                subject_id,
                SUM(COALESCE(direct_rx_bytes, 0)) AS direct_rx_total_bytes,
                SUM(COALESCE(direct_tx_bytes, 0)) AS direct_tx_total_bytes,
                SUM(COALESCE(vpn_rx_bytes, 0)) AS vpn_rx_total_bytes,
                SUM(COALESCE(vpn_tx_bytes, 0)) AS vpn_tx_total_bytes,
                SUM(
                    COALESCE(direct_rx_bytes, 0) +
                    COALESCE(direct_tx_bytes, 0) +
                    COALESCE(vpn_rx_bytes, 0) +
                    COALESCE(vpn_tx_bytes, 0) +
                    COALESCE(blocked_rx_bytes, 0) +
                    COALESCE(blocked_tx_bytes, 0)
                ) AS total_bytes,
                SUM(CASE WHEN period_month = ? THEN COALESCE(direct_rx_bytes, 0) ELSE 0 END) AS direct_rx_month_bytes,
                SUM(CASE WHEN period_month = ? THEN COALESCE(direct_tx_bytes, 0) ELSE 0 END) AS direct_tx_month_bytes,
                SUM(CASE WHEN period_month = ? THEN COALESCE(vpn_rx_bytes, 0) ELSE 0 END) AS vpn_rx_month_bytes,
                SUM(CASE WHEN period_month = ? THEN COALESCE(vpn_tx_bytes, 0) ELSE 0 END) AS vpn_tx_month_bytes,
                SUM(
                    CASE WHEN period_month = ? THEN
                        COALESCE(direct_rx_bytes, 0) +
                        COALESCE(direct_tx_bytes, 0) +
                        COALESCE(vpn_rx_bytes, 0) +
                        COALESCE(vpn_tx_bytes, 0) +
                        COALESCE(blocked_rx_bytes, 0) +
                        COALESCE(blocked_tx_bytes, 0)
                    END
                ) AS current_month_bytes
            FROM traffic_monthly
            GROUP BY subject_id
            """,
            (current_month, current_month, current_month, current_month, current_month),
        ).fetchall()

    total_map: dict[str, int] = {}
    month_map: dict[str, int] = {}
    month_breakdown_map: dict[str, dict[str, int]] = {}
    for row in rows:
        subject_id = str(row["subject_id"])
        total_map[subject_id] = int(row["total_bytes"] or 0)
        if row["current_month_bytes"] is not None:
            month_map[subject_id] = int(row["current_month_bytes"])
        month_breakdown_map[subject_id] = {
            "direct_rx_bytes": int(row["direct_rx_month_bytes"] or 0),
            "direct_tx_bytes": int(row["direct_tx_month_bytes"] or 0),
            "vpn_rx_bytes": int(row["vpn_rx_month_bytes"] or 0),
            "vpn_tx_bytes": int(row["vpn_tx_month_bytes"] or 0),
            "direct_rx_total_bytes": int(row["direct_rx_total_bytes"] or 0),
            "direct_tx_total_bytes": int(row["direct_tx_total_bytes"] or 0),
            "vpn_rx_total_bytes": int(row["vpn_rx_total_bytes"] or 0),
            "vpn_tx_total_bytes": int(row["vpn_tx_total_bytes"] or 0),
        }
    return total_map, month_map, month_breakdown_map


def _traffic_source_meta(month_breakdown_map: dict[str, dict[str, int]]) -> dict[str, Any]:
    value = month_breakdown_map.get("_traffic_source_meta")
    return value if isinstance(value, dict) else {"traffic_source": "fwrouter", "traffic_state": "available"}


def _populate_traffic(
    item: dict[str, Any], display_settings: dict[str, Any],
    total_map: dict[str, int], month_map: dict[str, int], breakdowns: dict[str, dict[str, Any]],
) -> None:
    """Keep missing external and system counters distinct from recorded zeroes."""
    subject_id = item["subject_id"]
    members = item.get("subject_ids") or [subject_id]
    meta = dict(_traffic_source_meta(breakdowns))
    external = meta.get("traffic_external", False)
    breakdown = (_sum_month_breakdowns(members, breakdowns) if item.get("subject_ids")
                 else dict(breakdowns.get(subject_id, {})))

    def aggregate(values: dict[str, int]) -> int | None:
        if external and (meta.get("traffic_state") != "available" or any(key not in values for key in members)):
            return None
        return sum(values.get(key, 0) for key in members)

    if not external and item.get("inventory_role") in {"docker_runtime", "host_runtime", "router_core"}:
        total, month = total_map.get(subject_id), month_map.get(subject_id)
        meta["traffic_available"] = month is not None or total is not None
        if month is None:
            breakdown.update(dict.fromkeys(TRAFFIC_METRIC_KEYS))
        elif item.get("inventory_role") == "docker_runtime" and month > 0:
            # Native deltas write only their path. In a positive Docker month
            # zero directions cannot be distinguished from SQLite defaults.
            for key in TRAFFIC_METRIC_KEYS:
                if breakdown.get(key) in (None, 0):
                    breakdown[key] = None
    else:
        total, month = aggregate(total_map), aggregate(month_map)
    if external:
        meta["traffic_available"] = month is not None or total is not None
        meta["traffic_blocked_observed"] = all(
            breakdowns.get(key, {}).get("traffic_blocked_observed", False) for key in members
        )
        meta["traffic_total_quality"] = "full" if total is not None else "partial_or_unobserved"
        breakdown.update(meta)
    item.update(meta, traffic_total_bytes=total, traffic_month_bytes=month, traffic_month=breakdown,
                traffic_panel_metric_keys=_subject_traffic_metric_keys(subject_id, display_settings),
                traffic_panel_metrics=_panel_traffic_metrics(subject_id, breakdown, display_settings, source_meta=meta))


def _subscription_client_map() -> dict[str, dict[str, Any]]:
    return get_live_probe_cache(
        "ui_state.subscription_clients",
        ttl_seconds=5.0,
        loader=_load_subscription_client_map,
    )


def _load_subscription_client_map() -> dict[str, dict[str, Any]]:
    with db_session() as connection:
        rows = connection.execute(
            """
            SELECT client_id, account_id, token, app_type, enabled, display_name, last_seen_at, last_user_agent
            FROM subscription_clients
            """
        ).fetchall()

    result: dict[str, dict[str, Any]] = {}
    for row in rows:
        token = str(row["token"] or "").strip().lower()
        if not token:
            continue
        result[token] = {
            "subscription_client_id": row["client_id"],
            "subscription_account_id": row["account_id"],
            "token": row["token"],
            "app_type": row["app_type"],
            "enabled": bool(row["enabled"]),
            "display_name": row["display_name"],
            "last_seen_at": row["last_seen_at"],
            "last_user_agent": row["last_user_agent"],
        }
    return result


def _list_effective_subjects_for_ui() -> list[dict[str, Any]]:
    return list_subjects_with_effective_state(include_deleted=False, limit=1000)


def _effective_state_by_subject_for_ui() -> dict[str, dict[str, Any]]:
    effective_subjects = get_live_probe_cache(
        "ui_state.effective_subjects",
        ttl_seconds=15.0,
        loader=_list_effective_subjects_for_ui,
    )
    return {
        str(item["subject_id"]): dict(item.get("effective_state") or {})
        for item in effective_subjects
    }


def _subject_health_by_subject_for_ui(*, blocking: bool = True) -> dict[str, dict[str, Any]]:
    def _load() -> dict[str, dict[str, Any]]:
        from fwrouter_api.services.state_projection import build_subject_state_projection

        projection = build_subject_state_projection(limit=1000)
        items = projection.get("items") if isinstance(projection.get("items"), list) else []
        result: dict[str, dict[str, Any]] = {}
        for item in items:
            if not isinstance(item, dict):
                continue
            entity = item.get("entity") if isinstance(item.get("entity"), dict) else {}
            observation = item.get("observation") if isinstance(item.get("observation"), dict) else {}
            reason = item.get("reason") if isinstance(item.get("reason"), dict) else {}
            projection_state = item.get("projection") if isinstance(item.get("projection"), dict) else {}
            reconcile = item.get("reconcile") if isinstance(item.get("reconcile"), dict) else {}
            subject_id = str(entity.get("id") or "")
            if not subject_id:
                continue
            result[subject_id] = {
                "state": normalize_health_state(projection_state.get("state")),
                "reason": reason.get("code"),
                "projection": projection_state,
                "reconcile": reconcile,
                "last_observation": observation.get("observed_at"),
            }
        return result

    if not blocking:
        cached = peek_live_probe_cache("ui_state.subject_health")
        return cached if isinstance(cached, dict) else {}
    return get_live_probe_cache(
        "ui_state.subject_health",
        ttl_seconds=5.0,
        loader=_load,
    )


def _aggregate_subject_health(values: list[Any]) -> dict[str, str]:
    if not values:
        return {"state": "unknown"}
    states = [
        normalize_health_state(value.get("state") if isinstance(value, dict) else value)
        for value in values
    ]
    if all(state == "disabled" for state in states):
        return {"state": "disabled"}
    participating = [state for state in states if state not in {"inactive", "disabled"}]
    if not participating:
        return {"state": "inactive"}
    state = max_health(participating, ignore_inactive=False)
    pending = any(
        isinstance(value, dict) and value.get("reason") == "HEALTH_EVIDENCE_NOT_LOADED"
        for value in values
    )
    return {
        "state": state,
        **({"reason": "HEALTH_EVIDENCE_NOT_LOADED"} if pending and state == "unknown" else {}),
    }


def _active_user_override_modes(subject_ids: list[str]) -> dict[str, str]:
    normalized = [str(subject_id).strip() for subject_id in subject_ids if str(subject_id).strip()]
    if not normalized:
        return {}
    placeholders = ", ".join("?" for _ in normalized)
    with db_session() as connection:
        rows = connection.execute(
            f"""
            SELECT subject_id, override_mode
            FROM subject_user_overrides
            WHERE subject_id IN ({placeholders})
              AND override_mode IS NOT NULL
              AND override_until > CURRENT_TIMESTAMP
            """,
            tuple(normalized),
        ).fetchall()
    return {
        str(row["subject_id"]): str(row["override_mode"])
        for row in rows
        if str(row["override_mode"] or "").strip()
    }


def _human_xray_email(email: str) -> bool:
    normalized = str(email or "").strip().lower()
    return bool(normalized) and not normalized.startswith(XRAY_INTERNAL_PREFIXES)


def _xray_internal(email: str) -> bool:
    normalized = str(email or "").strip().lower()
    return normalized.startswith(XRAY_INTERNAL_PREFIXES)


def _xray_service_subject(email: str) -> bool:
    normalized = str(email or "").strip().lower()
    return normalized.startswith("vpn-auto-")


def _xray_legacy_subscription_shadow(email: str, subscription_map: dict[str, dict[str, Any]]) -> bool:
    normalized = str(email or "").strip().lower()
    if not normalized or normalized.startswith(XRAY_INTERNAL_PREFIXES):
        return False
    return _localpart(normalized) in subscription_map


def _localpart(email: str) -> str:
    return str(email or "").split("@", 1)[0].strip().lower()


def _xray_subscription_group(row: Any) -> tuple[str, str] | None:
    return xray_subscription_group_from_row(row)


def _sum_month_breakdowns(subject_ids: list[str], month_breakdown_map: dict[str, dict[str, int]]) -> dict[str, int]:
    meta = _traffic_source_meta(month_breakdown_map)
    external = bool(meta.get("traffic_external", meta.get("traffic_source") not in {None, "fwrouter"}))
    if external:
        result = {}
        for key in TRAFFIC_METRIC_KEYS:
            values = [month_breakdown_map.get(subject_id, {}).get(key) for subject_id in subject_ids]
            result[key] = sum(values) if values and all(type(value) is int for value in values) else None
        return result
    result = {key: 0 for key in TRAFFIC_METRIC_KEYS}
    for subject_id in subject_ids:
        breakdown = month_breakdown_map.get(subject_id, {})
        for key in TRAFFIC_METRIC_KEYS:
            result[key] += int(breakdown.get(key, 0))
    return result


def _latest_text(values: list[Any]) -> Any:
    present = [value for value in values if value]
    return max(present) if present else None


def _xray_group_mode(values: list[Any], default: str = "enabled") -> str:
    present = [
        "vpn" if str(value or default).strip().lower() == "enabled"
        else str(value or default).strip().lower()
        for value in values if str(value or "").strip()
    ]
    if not present:
        return ("VPN" if str(default).strip().lower() == "enabled" else default.upper())
    if len(set(present)) == 1:
        return present[0].upper()
    return "MIXED"


def _xray_opaque_subscription_label(label: Any) -> bool:
    return str(label or "").strip().lower().startswith("sub-")


def _row_bool(row: Any, key: str) -> bool:
    return bool(int(row[key] or 0))


def _active_job(lock_key: str) -> dict[str, Any] | None:
    lease = get_active_lock_lease(lock_key)
    if lease is None:
        return None
    job_id = str(lease.get("owner_job_id") or "").strip()
    if not job_id:
        return None
    return get_job_without_cleanup(job_id)


def _job_summary(job: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(job, dict):
        return None
    return {
        "job_id": job.get("job_id"),
        "job_type": job.get("job_type"),
        "status": job.get("status"),
        "requested_by": job.get("requested_by"),
        "created_at": job.get("created_at"),
        "started_at": job.get("started_at"),
        "error_code": job.get("error_code"),
        "error_message": job.get("error_message"),
    }


def _summarize_system_subject(subject: dict[str, Any]) -> dict[str, Any]:
    detail = subject.get("detail") if isinstance(subject.get("detail"), dict) else {}
    metadata = subject.get("metadata") if isinstance(subject.get("metadata"), dict) else {}
    return {
        "subject_id": subject.get("subject_id"),
        "subject_type": subject.get("subject_type"),
        "display_name": subject.get("display_name"),
        "alias": subject.get("alias"),
        "desired_mode": subject.get("desired_mode"),
        "applied_mode": subject.get("applied_mode"),
        "apply_state": subject.get("apply_state"),
        "runtime_state": subject.get("runtime_state"),
        "visibility": subject.get("visibility"),
        "is_active": bool(subject.get("is_active")),
        "is_deleted": bool(subject.get("is_deleted")),
        "can_delete": bool(subject.get("can_delete")),
        "last_seen_at": subject.get("last_seen_at"),
        "updated_at": subject.get("updated_at"),
        "detail": {
            "container_name": detail.get("container_name"),
            "project": detail.get("project"),
            "service": detail.get("service"),
            "host": detail.get("host"),
            "port": detail.get("port"),
            "protocol": detail.get("protocol"),
            "status": detail.get("status"),
        },
        "metadata": {
            "component_name": metadata.get("component_name"),
            "source": metadata.get("source"),
        },
    }


def _system_subject_counts() -> dict[str, int]:
    with db_session() as connection:
        rows = connection.execute(
            """
            SELECT subject_type, subject_role, COUNT(*) AS count
            FROM subjects
            WHERE is_deleted = 0
              AND subject_type IN ('docker', 'host', 'fwrouter')
            GROUP BY subject_type, subject_role
            """
        ).fetchall()

    counts = {
        "docker": 0,
        "host": 0,
        "fwrouter": 0,
        "docker_runtime": 0,
        "host_runtime": 0,
        "router_core": 0,
        "service": 0,
        "infrastructure": 0,
    }
    for row in rows:
        subject_type = str(row["subject_type"] or "")
        if subject_type in counts:
            value = int(row["count"] or 0)
            counts[subject_type] = value
            inventory_role = str(row["subject_role"] or _inventory_role_for_kind(subject_type))
            if inventory_role in counts:
                counts[inventory_role] = value
            domain_category = _domain_category_for_inventory_role(inventory_role)
            if domain_category in counts:
                counts[domain_category] += value
    return counts
