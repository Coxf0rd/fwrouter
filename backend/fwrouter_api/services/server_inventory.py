from __future__ import annotations

import json

import httpx
import yaml
from typing import Any

from fwrouter_api.db.connection import db_session
from fwrouter_api.services.auto_eligibility import (
    exclusive_pool_sql,
    exclusive_source_ref_sql,
    is_auto_eligible,
    provider_managed_legacy_sql,
    provider_internal_member_sql,
    source_refs_sql,
)
from fwrouter_api.services.logical_topology import (
    get_logical_topology,
    get_logical_topologies,
    get_runtime_logical_topology,
    get_runtime_logical_topologies,
)
from fwrouter_api.services.subject_taxonomy import explicit_external_client_allows_virtual_vpn_auto as explicit_external_client_allows_virtual_vpn_auto


VIRTUAL_XRAY_VPN_AUTO_SERVER_ID = "virtual:xray:vpn-auto"
MANUAL_SERVER_TTL_HOURS = 24
GLOBAL_FIXED_SERVER_TTL_HOURS = 24


def _json_loads(value: str | None) -> dict[str, Any] | None:
    if not value:
        return None

    loaded = json.loads(value)
    if isinstance(loaded, dict):
        return loaded

    return {"value": loaded}


def _json_dumps(value: dict[str, Any] | None) -> str | None:
    if value is None:
        return None

    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _row_to_server(row: Any, *, observe_runtime: bool = False, topology: dict[str, Any] | None = None) -> dict[str, Any]:
    server = {
        "server_id": row["server_id"],
        "server_name": row["server_name"],
        "kind": "vpn_server",
        "provider_name": row["provider_name"],
        "country_code": row["country_code"],
        "region": row["region"],
        "inventory_state": row["inventory_state"],
        "raw": _json_loads(row["raw_json"]),
        "first_seen_at": row["first_seen_at"],
        "last_seen_at": row["last_seen_at"],
        "missing_since": row["missing_since"],
        "updated_at": row["updated_at"],
        "preferences_version_supported": True,
        "preferences": {
            "vpn_auto": bool(row["vpn_auto"]) if row["vpn_auto"] is not None else False,
            "vpn_auto_priority": int(row["vpn_auto_priority"] or 0),
            "vpn_auto_priority_origin": row["vpn_auto_priority_origin"] or "legacy",
            "global_list": (
                bool(row["global_list"]) if row["global_list"] is not None else True
            ),
            "remembered_until": row["remembered_until"],
            "manually_deleted_at": row["manually_deleted_at"],
        },
        "ping": {
            "status": row["manual_ping_status"] or "unknown",
            "last_ping_ms": row["manual_ping_ms"],
            "latency_ms": row["manual_ping_ms"],
            "checked_at": row["manual_checked_at"],
            "checked_by": row["manual_checked_by"],
            "source": "manual",
            "error_code": row["manual_ping_error_code"],
            "error_message": row["manual_ping_error_message"],
            "metadata": _json_loads(row["manual_ping_metadata_json"]),
            "manual": {
                "status": row["manual_ping_status"] or "unknown",
                "last_ping_ms": row["manual_ping_ms"],
                "latency_ms": row["manual_ping_ms"],
                "checked_at": row["manual_checked_at"],
                "checked_by": row["manual_checked_by"],
                "source": "manual",
                "error_code": row["manual_ping_error_code"],
                "error_message": row["manual_ping_error_message"],
                "metadata": _json_loads(row["manual_ping_metadata_json"]),
            },
            "background": {
                "status": row["ping_status"] or "unknown",
                "last_ping_ms": row["last_ping_ms"],
                "latency_ms": row["last_ping_ms"],
                "checked_at": row["checked_at"],
                "checked_by": row["checked_by"],
                "source": row["ping_source"] or "background",
                "error_code": row["ping_error_code"],
                "error_message": row["ping_error_message"],
                "metadata": _json_loads(row["ping_metadata_json"]),
            },
        },
    }
    legacy = bool(row["provider_managed_legacy"])
    internal = bool(row["provider_internal_member"])
    server["source_refs"] = json.loads(row["source_refs_json"] or "[]")
    server["provider_managed_legacy"] = legacy
    server["provider_internal_member"] = internal
    preferences = server["preferences"]
    base_auto_eligible = is_auto_eligible(
        vpn_auto=preferences["vpn_auto"], vpn_auto_priority=preferences["vpn_auto_priority"],
        inventory_state=server["inventory_state"], manually_deleted_at=preferences["manually_deleted_at"],
        provider_managed_legacy=legacy, provider_internal_member=internal)
    exclusive_ref = str(row["vpn_auto_exclusive_source_ref"] or "").strip() or None
    in_exclusive_pool = bool(row["in_vpn_auto_exclusive_pool"])
    server["vpn_auto_exclusive_source_ref"] = exclusive_ref
    server["vpn_auto_excluded"] = bool(
        exclusive_ref
        and server["inventory_state"] == "active"
        and not preferences["manually_deleted_at"]
        and not legacy
        and not internal
        and not in_exclusive_pool
    )
    server["auto_eligible"] = bool(base_auto_eligible and in_exclusive_pool)
    server["selectable"] = bool(not legacy and not internal and server["inventory_state"] == "active"
        and not preferences["manually_deleted_at"] and (preferences["global_list"] or base_auto_eligible))
    if topology is None:
        topology = (
            get_runtime_logical_topology(str(row["server_id"]))
            if observe_runtime
            else get_logical_topology(str(row["server_id"]))
        )
    if topology is not None:
        server["topology"] = {
            "kind": topology["topology_kind"],
            "selection_policy": topology["selection_policy"],
            "active_member_id": topology["active_member_id"],
            "active_member_source": topology.get("active_member_source", "persisted"),
            "runtime_observation_ok": topology.get("runtime_observation_ok"),
            "effective_latency_ms": topology.get("effective_latency_ms"),
            "usable_members": topology["health"]["usable_members"],
            "total_members": topology["health"]["total_members"],
            "health_status": topology["health"]["status"],
            "health_reason": topology.get("health_reason"),
            "evidence_source": topology.get("evidence_source"),
            "checked_at": topology.get("checked_at"),
            "freshness": topology.get("freshness"),
            "breakdown": topology.get("breakdown"),
            "group_probe_outcome": topology.get("group_probe_outcome"),
        }
    return server


class StoredServerInventoryPage(list[dict[str, Any]]):
    def __init__(self, servers: list[dict[str, Any]], *, has_more: bool) -> None:
        super().__init__(servers)
        self.has_more = has_more


def list_servers(
    *,
    inventory_state: str | None = None,
    vpn_auto: bool | None = None,
    global_list: bool | None = None,
    limit: int = 500,
    include_provider_legacy: bool = False,
    observe_runtime: bool = False,
    server_ids: set[str] | list[str] | tuple[str, ...] | None = None,
    catalog_order: bool = False,
) -> list[dict[str, Any]]:
    """Return VPN server inventory with preferences and ping state.

    This is read-only and does not refresh subscription or run ping checks.
    Opt into the business catalog order before limiting its filtered page.
    """

    safe_limit = max(1, min(limit, 1000))

    where: list[str] = []
    params: list[Any] = []

    if inventory_state:
        where.append(f"(s.inventory_state = ? OR ({provider_managed_legacy_sql()}))" if include_provider_legacy else "s.inventory_state = ?")
        params.append(inventory_state)

    if vpn_auto is not None:
        where.append("COALESCE(p.vpn_auto, 0) = ?")
        params.append(1 if vpn_auto else 0)

    if vpn_auto is True or global_list is True:
        where.append(f"NOT ({provider_managed_legacy_sql()} OR {provider_internal_member_sql()})")
    if global_list is not None:
        where.append("COALESCE(p.global_list, 1) = ?")
        params.append(1 if global_list else 0)

    selected_ids = sorted({str(item).strip() for item in (server_ids or ()) if str(item).strip()})
    if selected_ids:
        where.append(f"s.server_id IN ({', '.join('?' for _ in selected_ids)})")
        params.extend(selected_ids)

    where_sql = f"WHERE {' AND '.join(where)}" if where else ""
    return _read_server_page(
        where_sql, params, safe_limit, observe_runtime=observe_runtime, catalog_order=catalog_order,
    )


def list_servers_for_readonly_inventory(
    *, limit: int = 1000, observe_runtime: bool = False,
) -> list[dict[str, Any]]:
    """Return a bounded, unfiltered page and proof of overflow from the same stored read."""
    if observe_runtime:
        raise ValueError("Readonly inventory does not observe runtime")
    return _read_server_page("", [], max(1, min(limit, 1000)), include_overflow=True)


def _read_server_page(
    where_sql: str,
    params: list[Any],
    safe_limit: int,
    *,
    observe_runtime: bool = False,
    include_overflow: bool = False,
    catalog_order: bool = False,
) -> list[dict[str, Any]]:
    # The unfiltered read needs only the existence of one more base row, not its data.
    overflow_column = "EXISTS (SELECT 1 FROM servers LIMIT 1 OFFSET ?) AS inventory_overflow," if include_overflow else ""
    query_params = (safe_limit, *params, safe_limit) if include_overflow else (*params, safe_limit)
    order_by = "s.inventory_state = 'active' DESC, s.server_name ASC"
    with db_session() as connection:
        if catalog_order:
            # Match the catalog's Python lower(), not SQLite's ASCII-only lower().
            connection.create_function(
                "fwrouter_catalog_lower", 1, lambda name: str(name or "").lower(), deterministic=True,
            )
            # Existing projection identifies Custom by owner row, not the ID prefix.
            # Keep the original raw ordering as the secondary tie-break.
            order_by = f"""
                EXISTS (
                    SELECT 1 FROM server_custom_https_proxy c WHERE c.server_id = s.server_id
                ) DESC,
                fwrouter_catalog_lower(s.server_name) ASC,
                {order_by},
                s.server_id ASC
            """
        rows = connection.execute(
            f"""
            SELECT
                {overflow_column}
                s.server_id,
                ({exclusive_source_ref_sql()}) AS vpn_auto_exclusive_source_ref,
                ({exclusive_pool_sql()}) AS in_vpn_auto_exclusive_pool,
                ({source_refs_sql()}) AS source_refs_json,
                ({provider_managed_legacy_sql()}) AS provider_managed_legacy,
                ({provider_internal_member_sql()}) AS provider_internal_member,
                s.server_name,
                s.provider_name,
                s.country_code,
                s.region,
                s.raw_json,
                s.inventory_state,
                s.first_seen_at,
                s.last_seen_at,
                s.missing_since,
                s.updated_at,
                p.vpn_auto,
                p.vpn_auto_priority,
                p.vpn_auto_priority_origin,
                p.global_list,
                p.remembered_until,
                p.manually_deleted_at,
                ps.status AS ping_status,
                ps.last_ping_ms,
                ps.checked_at,
                ps.checked_by,
                ps.error_code AS ping_error_code,
                ps.error_message AS ping_error_message,
                ps.metadata_json AS ping_metadata_json,
                COALESCE(json_extract(ps.metadata_json, '$.source'), 'background') AS ping_source,
                ps.manual_status AS manual_ping_status,
                ps.manual_ping_ms,
                ps.manual_checked_at,
                ps.manual_checked_by,
                ps.manual_error_code AS manual_ping_error_code,
                ps.manual_error_message AS manual_ping_error_message,
                ps.manual_metadata_json AS manual_ping_metadata_json
            FROM servers s
            LEFT JOIN server_preferences p ON p.server_id = s.server_id
            LEFT JOIN server_ping_state ps ON ps.server_id = s.server_id
            {where_sql}
            ORDER BY {order_by}
            LIMIT ?
            """,
            query_params,
        ).fetchall()

    topology_by_id = (
        get_runtime_logical_topologies([str(row["server_id"]) for row in rows])
        if observe_runtime
        else get_logical_topologies([str(row["server_id"]) for row in rows])
    )
    servers = [
        _row_to_server(
            row,
            observe_runtime=observe_runtime,
            topology=topology_by_id.get(str(row["server_id"])),
        )
        for row in rows
    ]
    if include_overflow:
        return StoredServerInventoryPage(servers, has_more=bool(rows and rows[0]["inventory_overflow"]))
    return servers


def get_server(server_id: str, *, observe_runtime: bool = False) -> dict[str, Any] | None:
    """Return one server by server_id."""

    if not server_id or server_id != server_id.strip():
        return None
    servers = list_servers(server_ids=[server_id], limit=1, observe_runtime=observe_runtime)
    for server in servers:
        if server["server_id"] == server_id:
            return server
    return None


class MihomoInventoryUnavailable(RuntimeError):
    """The controller did not supply a usable snapshot. Keep the prior selection."""


def sync_servers_from_mihomo() -> dict[str, Any]:
    """Sync current read-only Mihomo inventory into SQLite.

    This does not refresh provider subscriptions, does not switch active server
    and does not apply dataplane changes.
    """

    from fwrouter_api.adapters.mihomo import DEFAULT_MIHOMO_ADAPTER
    from fwrouter_api.adapters.xray_common import xray_writer_guard
    from fwrouter_api.services.vpn_auto_selection_state import (
        advance_selection_revision,
        read_selection_revision,
        selection_pool_signature,
    )

    # Mihomo inventory is an external snapshot. Never hold the shared writer
    # guard while obtaining it; fence the snapshot against concurrent selector
    # decisions before applying it to persistent inventory.
    with db_session() as connection:
        snapshot_revision = read_selection_revision(connection)

    try:
        mihomo_servers = DEFAULT_MIHOMO_ADAPTER.list_servers()
    except (OSError, httpx.HTTPError, ValueError, yaml.YAMLError) as exc:
        raise MihomoInventoryUnavailable("MIHOMO_INVENTORY_UNAVAILABLE") from exc
    seen_ids = {server.server_id for server in mihomo_servers}

    with xray_writer_guard(timeout_seconds=5.0), db_session() as connection:
        connection.execute("BEGIN IMMEDIATE")
        if read_selection_revision(connection) != snapshot_revision:
            return {
                "ok": False,
                "source": "mihomo",
                "error_code": "VPN_AUTO_SELECTION_STALE_SNAPSHOT",
                "error_message": "VPN inventory changed while the Mihomo snapshot was being collected.",
                "retryable": True,
            }
        before_signature = selection_pool_signature(connection)
        for server in mihomo_servers:
            connection.execute(
                """
                INSERT INTO servers (
                    server_id,
                    server_name,
                    provider_name,
                    country_code,
                    region,
                    raw_json,
                    inventory_state,
                    missing_since
                )
                VALUES (?, ?, ?, ?, ?, ?, 'active', NULL)
                ON CONFLICT(server_id) DO UPDATE SET
                    server_name = excluded.server_name,
                    provider_name = excluded.provider_name,
                    country_code = excluded.country_code,
                    region = excluded.region,
                    raw_json = excluded.raw_json,
                    inventory_state = 'active',
                    last_seen_at = CURRENT_TIMESTAMP,
                    missing_since = NULL,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (
                    server.server_id,
                    server.server_name,
                    server.provider_name,
                    None,
                    None,
                    _json_dumps(server.raw),
                ),
            )

            connection.execute(
                "INSERT OR IGNORE INTO server_preferences (server_id) VALUES (?)",
                (server.server_id,),
            )
            connection.execute(
                "INSERT OR IGNORE INTO server_ping_state (server_id) VALUES (?)",
                (server.server_id,),
            )

        if seen_ids:
            placeholders = ", ".join("?" for _ in seen_ids)
            connection.execute(
                f"""
                UPDATE servers
                SET
                    inventory_state = 'missing',
                    missing_since = COALESCE(missing_since, CURRENT_TIMESTAMP),
                    updated_at = CURRENT_TIMESTAMP
                WHERE inventory_state = 'active'
                  AND server_id NOT IN ({placeholders})
                  AND server_id NOT IN (
                      SELECT server_id FROM server_custom_https_proxy
                  )
                """,
                tuple(sorted(seen_ids)),
            )
        else:
            connection.execute(
                """
                UPDATE servers
                SET
                    inventory_state = 'missing',
                    missing_since = COALESCE(missing_since, CURRENT_TIMESTAMP),
                    updated_at = CURRENT_TIMESTAMP
                WHERE inventory_state = 'active'
                  AND server_id NOT IN (
                      SELECT server_id FROM server_custom_https_proxy
                  )
                """
            )

        active_count = connection.execute(
            "SELECT COUNT(*) FROM servers WHERE inventory_state = 'active'"
        ).fetchone()[0]
        missing_count = connection.execute(
            "SELECT COUNT(*) FROM servers WHERE inventory_state = 'missing'"
        ).fetchone()[0]
        after_signature = selection_pool_signature(connection)
        if after_signature != before_signature:
            if advance_selection_revision(connection, expected_revision=snapshot_revision) is None:
                raise RuntimeError("VPN_AUTO_SELECTION_STALE_SNAPSHOT")

    return {
        "source": "mihomo",
        "seen_count": len(seen_ids),
        "active_count": active_count,
        "missing_count": missing_count,
        "servers": list_servers(limit=1000),
    }
