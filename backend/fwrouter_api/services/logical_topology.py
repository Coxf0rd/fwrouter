from __future__ import annotations

import json
import hashlib
import httpx
from contextlib import nullcontext
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

from fwrouter_api.db.connection import db_session
from fwrouter_api.services.runtime_adapters import (
    RUNTIME_CAPABILITY_LOGICAL_GROUP_PROBE,
    RUNTIME_CAPABILITY_LOGICAL_GROUP_PROBE_MANY,
    RUNTIME_CAPABILITY_LOGICAL_GROUP_STATE,
    RUNTIME_CAPABILITY_LOGICAL_GROUP_STATE_MANY,
    RUNTIME_CAPABILITY_LOGICAL_MEMBER_PROBE,
    RUNTIME_CAPABILITY_LIST_SERVERS,
    RUNTIME_ROLE_VPN_DATAPLANE,
    active_runtime_adapter,
    runtime_capabilities as _runtime_capabilities,
    runtime_adapter_operations,
)
from fwrouter_api.services.logs import write_operational_log_in_connection
from fwrouter_api.services.events import safe_human_label


PROVIDER_ROLE_VPN_DATAPLANE = "vpn_dataplane"
DEFAULT_STALE_TTL_SECONDS = 1800
_PROVIDER_APPLIED_MATERIAL = "private_provider_applied_material"
_PROVIDER_WITNESS = "provider_material_witness"
_PROVIDER_RUNTIME_SCOPE = "provider_runtime_material_scope"
_ProviderHealthOwner = tuple[str, float]
_ProviderObservationScope = tuple[str, _ProviderHealthOwner | None]
# Scoped to one synchronous Provider verifier call, not stored with the ping.
_PROVIDER_VERIFICATION_DELAYS: ContextVar[tuple[str, str, str, set[int]] | None] = ContextVar(
    "provider_verification_delays", default=None,
)


def _runtime_context() -> tuple[dict[str, Any], Any | None, set[str]]:
    adapter = active_runtime_adapter(RUNTIME_ROLE_VPN_DATAPLANE)
    operations = runtime_adapter_operations(adapter)
    capabilities = _runtime_capabilities(adapter)
    return adapter, operations, capabilities


def _runtime_group_state_available(
    operations: Any | None,
    capabilities: set[str],
) -> bool:
    return (
        RUNTIME_CAPABILITY_LOGICAL_GROUP_STATE in capabilities
        and callable(getattr(operations, "get_logical_group_state", None))
    )


def _runtime_group_probe_available(
    operations: Any | None,
    capabilities: set[str],
) -> bool:
    return (
        RUNTIME_CAPABILITY_LOGICAL_GROUP_PROBE in capabilities
        and callable(getattr(operations, "probe_logical_group", None))
    )


def _runtime_member_probe_available(
    operations: Any | None,
    capabilities: set[str],
) -> bool:
    return (
        RUNTIME_CAPABILITY_LOGICAL_MEMBER_PROBE in capabilities
        and callable(getattr(operations, "probe_logical_member", None))
    )


def _native_health_available(
    operations: Any | None,
    capabilities: set[str],
) -> bool:
    return _runtime_group_state_available(operations, capabilities) and (
        _runtime_group_probe_available(operations, capabilities)
        or _runtime_member_probe_available(operations, capabilities)
    )


def _canonical_timestamp(value: Any) -> str | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return raw
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _utc_timestamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _runtime_failure_snapshot(
    logical_runtime_target: str,
    *,
    error_code: str,
    error_message: str,
) -> dict[str, Any]:
    return {
        "ok": False,
        "logical_runtime_target": logical_runtime_target,
        "effective_member_runtime_identity": None,
        "observed_at": _utc_timestamp(),
        "evidence_source": "runtime_native",
        "members": [],
        "error_code": error_code,
        "error_message": error_message,
        "probe_outcome": _probe_outcome(error_code, error_message),
    }


def _probe_outcome(error_code: Any, error_message: Any = None, *, ok: bool = False) -> str:
    if ok:
        return "success"
    code = str(error_code or "").upper()
    message = str(error_message or "").lower()
    if "TIMEOUT" in code or "504" in code or "timeout" in message or "timed out" in message:
        return "timeout"
    if "404" in code or "NOT_FOUND" in code or "MISSING" in code:
        return "runtime_missing"
    return "transport_error"


def _probe_error_code(exc: Exception, prefix: str) -> str:
    if isinstance(exc, httpx.TimeoutException):
        return f"{prefix}_TIMEOUT"
    if isinstance(exc, httpx.HTTPStatusError):
        if exc.response.status_code == 504:
            return f"{prefix}_TIMEOUT"
        if exc.response.status_code == 404:
            return f"{prefix}_RUNTIME_MISSING"
    return f"{prefix}_TRANSPORT_ERROR"


def _group_probe_outcome(snapshot: dict[str, Any]) -> str:
    outcome = str(snapshot.get("probe_outcome") or _probe_outcome(
        snapshot.get("error_code"), snapshot.get("error_message"), ok=bool(snapshot.get("ok")),
    ))
    return outcome if outcome in {"success", "timeout", "transport_error", "runtime_missing"} else "transport_error"


def _persist_group_probe_outcome(
    connection: Any, logical_server_id: str, snapshot: dict[str, Any], adapter: dict[str, Any],
    *, provider_scope: _ProviderObservationScope | None = None, provider_witness: str | None = None,
) -> None:
    outcome = _group_probe_outcome(snapshot)
    checked_at = _canonical_timestamp(snapshot.get("checked_at") or snapshot.get("observed_at")) or _utc_timestamp()
    previous_row = connection.execute(
        "SELECT outcome, checked_at, error_code, error_message, evidence_json FROM logical_server_group_probe_outcome "
        "WHERE logical_server_id = ? AND provider_role = ?",
        (logical_server_id, PROVIDER_ROLE_VPN_DATAPLANE),
    ).fetchone()
    previous = str(previous_row["outcome"]) if previous_row is not None else None
    evidence = {"adapter_id": adapter.get("adapter_id"), "evidence_source": snapshot.get("evidence_source") or "runtime_native",
                "logical_runtime_target": snapshot.get("logical_runtime_target")}
    previous_evidence = None
    if previous_row and (previous, previous_row["checked_at"], previous_row["error_code"], previous_row["error_message"]) == (
        outcome, checked_at, snapshot.get("error_code"), snapshot.get("error_message"),
    ):
        old = _json(previous_row["evidence_json"])
        if all(old.get(key) == value for key, value in evidence.items()):
            previous_evidence = previous_row["evidence_json"]
    evidence = _private_probe_evidence(evidence, provider_scope, provider_witness, previous_evidence)
    connection.execute(
        """INSERT INTO logical_server_group_probe_outcome
        (logical_server_id, provider_role, outcome, checked_at, error_code, error_message, evidence_json)
        VALUES (?, ?, ?, ?, ?, ?, json(?))
        ON CONFLICT(logical_server_id, provider_role) DO UPDATE SET outcome=excluded.outcome,
        checked_at=excluded.checked_at, error_code=excluded.error_code, error_message=excluded.error_message,
        evidence_json=excluded.evidence_json
        WHERE excluded.checked_at >= logical_server_group_probe_outcome.checked_at""",
        (logical_server_id, PROVIDER_ROLE_VPN_DATAPLANE, outcome, checked_at, snapshot.get("error_code"),
         snapshot.get("error_message"), json.dumps(evidence, ensure_ascii=False)),
    )
    current_row = connection.execute(
        "SELECT outcome, checked_at FROM logical_server_group_probe_outcome WHERE logical_server_id = ? AND provider_role = ?",
        (logical_server_id, PROVIDER_ROLE_VPN_DATAPLANE),
    ).fetchone()
    accepted = bool(current_row is not None and str(current_row["checked_at"]) == checked_at)
    changed = accepted and previous != outcome and (outcome != "success" or previous is not None)
    if changed:
        severity = "warning" if outcome != "success" else "info"
        write_operational_log_in_connection(
            connection,
            event_type="logical_group_probe_transition",
            message="Logical group probe outcome changed.",
            level=severity,
            component="health-runtime",
            details={
                "event_code": "HEALTH_GROUP_PROBE_TRANSITION",
                "operation": "logical_group_probe",
                "outcome": outcome,
                "logical_server_id": logical_server_id,
                "adapter_id": adapter.get("adapter_id"),
                "evidence_source": snapshot.get("evidence_source") or "runtime_native",
                "checked_at": checked_at,
                "old_outcome": previous,
                "new_outcome": outcome,
                "error_code": snapshot.get("error_code"),
                "error_reason": snapshot.get("error_reason") or snapshot.get("error_message"),
                "error_message": snapshot.get("error_message"),
                "runtime_target": snapshot.get("logical_runtime_target"),
            },
        )


def sync_logical_topology(connection: Any, servers: list[Any]) -> None:
    for server in servers:
        raw = getattr(server, "raw", {}) if not isinstance(server, dict) else server.get("raw", {})
        if not isinstance(raw, dict):
            continue
        logical_server_id = str(getattr(server, "server_id", "") if not isinstance(server, dict) else server.get("server_id", ""))
        if not logical_server_id:
            continue
        topology = raw.get("_fwrouter_topology") if isinstance(raw.get("_fwrouter_topology"), dict) else {}
        endpoints = topology.get("endpoints") if isinstance(topology.get("endpoints"), list) else []
        kind = "structured_profile" if topology.get("kind") == "logical_profile" else "concrete_single"
        source_semantic = str(topology.get("source_semantic") or "unspecified")
        policy = "source_defined" if kind == "structured_profile" and source_semantic != "unspecified" else ("fallback" if kind == "structured_profile" and len(endpoints) > 1 else "single")
        members: list[tuple[str, str, dict[str, Any], int]] = []
        logical_name = str(raw.get("_fwrouter_runtime_name") or raw.get("name") or logical_server_id)
        for index, endpoint in enumerate(endpoints):
            if not isinstance(endpoint, dict) or not isinstance(endpoint.get("runtime"), dict):
                continue
            member_id = str(endpoint.get("identity") or f"{logical_server_id}:{index}")
            members.append((member_id, f"{logical_name} :: {member_id.removeprefix('sub:')[:12] or index + 1}", endpoint["runtime"], index))
        if not members:
            members.append((logical_server_id, logical_name, raw, 0))
        encoded_members = [
            (member_id, runtime_name, json.dumps(config, ensure_ascii=False, sort_keys=True, separators=(",", ":")), order)
            for member_id, runtime_name, config, order in members
        ]
        metadata = {"parser_topology": True, "source_semantic": source_semantic, "runtime_policy": topology.get("runtime_policy") or policy}
        if source_semantic == "provider_managed" and len(encoded_members) == 1 and len(endpoints) == 1:
            member_id, runtime_name, encoded, _ = encoded_members[0]
            fingerprint = hashlib.sha256(encoded.encode()).hexdigest()
            metadata["_provider_material"] = {
                "signature": _material_signature(member_id, runtime_name, fingerprint),
                "incarnation": uuid4().hex,
                "ordinal": 1,
            }
        connection.execute(
            """
            INSERT INTO logical_server_topology (logical_server_id, topology_kind, selection_policy, source_metadata_json)
            VALUES (?, ?, ?, json(?))
            ON CONFLICT(logical_server_id) DO UPDATE SET topology_kind = excluded.topology_kind,
              selection_policy = excluded.selection_policy,
              source_metadata_json = CASE
                WHEN json_type(excluded.source_metadata_json, '$._provider_material') IS NOT 'object'
                  THEN excluded.source_metadata_json
                WHEN NOT COALESCE(json_valid(logical_server_topology.source_metadata_json), 0)
                  THEN excluded.source_metadata_json
                WHEN json_type(logical_server_topology.source_metadata_json, '$._provider_material.incarnation') IS NOT 'text'
                  OR length(json_extract(logical_server_topology.source_metadata_json, '$._provider_material.incarnation')) != 32
                  OR json_extract(logical_server_topology.source_metadata_json, '$._provider_material.incarnation') GLOB '*[^0-9a-f]*'
                  OR json_type(logical_server_topology.source_metadata_json, '$._provider_material.ordinal') IS NOT 'integer'
                  OR json_extract(logical_server_topology.source_metadata_json, '$._provider_material.ordinal') < 1
                  THEN excluded.source_metadata_json
                WHEN json_extract(logical_server_topology.source_metadata_json, '$._provider_material.signature')
                    = json_extract(excluded.source_metadata_json, '$._provider_material.signature')
                  THEN json_set(excluded.source_metadata_json, '$._provider_material',
                    json_extract(logical_server_topology.source_metadata_json, '$._provider_material'))
                WHEN json_extract(logical_server_topology.source_metadata_json, '$._provider_material.ordinal') = 9223372036854775807
                  THEN excluded.source_metadata_json
                ELSE json_set(excluded.source_metadata_json,
                    '$._provider_material.incarnation',
                    json_extract(logical_server_topology.source_metadata_json, '$._provider_material.incarnation'),
                    '$._provider_material.ordinal',
                    json_extract(logical_server_topology.source_metadata_json, '$._provider_material.ordinal') + 1)
              END,
              last_seen_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP
            """,
            (logical_server_id, kind, policy, json.dumps(metadata, ensure_ascii=False)),
        )
        member_ids = {member[0] for member in members}
        for member_id, runtime_name, encoded, member_order in encoded_members:
            connection.execute(
                """
                INSERT INTO logical_server_members (logical_server_id, member_id, member_runtime_name, member_config_json, transport_fingerprint, member_order, is_active)
                VALUES (?, ?, ?, json(?), ?, ?, 1)
                ON CONFLICT(logical_server_id, member_id) DO UPDATE SET member_runtime_name = excluded.member_runtime_name,
                  member_config_json = excluded.member_config_json, transport_fingerprint = excluded.transport_fingerprint,
                  member_order = excluded.member_order, is_active = 1, last_seen_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP
                """,
                (logical_server_id, member_id, runtime_name, encoded, hashlib.sha256(encoded.encode()).hexdigest(), member_order),
            )
        placeholders = ", ".join("?" for _ in member_ids)
        connection.execute(f"UPDATE logical_server_members SET is_active = 0, updated_at = CURRENT_TIMESTAMP WHERE logical_server_id = ? AND member_id NOT IN ({placeholders})", (logical_server_id, *sorted(member_ids)))


def _json(value: Any) -> dict[str, Any]:
    if not value:
        return {}
    try:
        result = json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return {}
    return result if isinstance(result, dict) else {}


def _material_signature(member_id: str, runtime_name: str, fingerprint: str) -> str:
    return hashlib.sha256(json.dumps([member_id, runtime_name, fingerprint], separators=(",", ":")).encode()).hexdigest()


def _provider_material_digest(row: Any) -> str | None:
    metadata = _json(row["source_metadata_json"])
    stamp = metadata.get("_provider_material")
    if (
        metadata.get("source_semantic") != "provider_managed"
        or not isinstance(stamp, dict)
        or not isinstance(stamp.get("incarnation"), str)
        or len(stamp["incarnation"]) != 32
        or any(c not in "0123456789abcdef" for c in stamp["incarnation"])
        or type(stamp.get("ordinal")) is not int
        or stamp["ordinal"] < 1
        or not all(row[name] for name in ("source_ref", "resource_id", "current_member_id", "observed_protocol",
                                          "member_id", "runtime_name", "transport_fingerprint"))
        or not row["enabled"]
        or row["inventory_state"] != "active"
        or row["observed_protocol"] != row["protocol"]
        or stamp.get("signature") != _material_signature(row["member_id"], row["runtime_name"], row["transport_fingerprint"])
    ):
        return None
    data = (
        row["logical_server_id"], row["source_ref"], row["provider_id"], row["resource_id"], row["binding_revision"],
        row["current_member_id"], row["current_location_id"], row["observed_protocol"], stamp,
    )
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _provider_material_rows(connection: Any, ids: list[str], *, verified_raw: bool = False) -> dict[str, list[Any]]:
    if not ids:
        return {}
    slots = ", ".join("?" for _ in ids)
    raw = (
        ", s.raw_json, EXISTS(SELECT 1 FROM subscription_server_memberships membership "
        "WHERE membership.source_id = b.source_ref AND membership.server_id = s.server_id "
        "AND membership.is_active = 1) AS source_member"
        if verified_raw else ""
    )
    rows = connection.execute(
        f"""SELECT t.logical_server_id, t.source_metadata_json, s.inventory_state, b.source_ref, b.provider_id,
                    b.enabled, b.resource_id, b.binding_revision, b.protocol, b.current_member_id,
                    b.current_location_id, b.observed_protocol, b.applied_member_id, b.applied_protocol,
                    b.applied_revision, m.member_id, m.member_runtime_name AS runtime_name,
                    m.transport_fingerprint, p.binding_revision AS receipt_revision, p.safe_json AS receipt_json,
                    p.observed_at AS receipt_observed_at
                    {raw}
             FROM logical_server_topology t
             JOIN servers s ON s.server_id = t.logical_server_id
             LEFT JOIN provider_bindings b ON b.logical_server_id = t.logical_server_id
             LEFT JOIN logical_server_members m ON m.logical_server_id = t.logical_server_id AND m.is_active = 1
             LEFT JOIN provider_evidence p ON p.source_ref = b.source_ref
               AND p.evidence_kind = ? AND p.scope_key = 'current' AND p.outcome = 'success'
             WHERE t.logical_server_id IN ({slots})
               AND CASE
                 WHEN b.source_ref IS NOT NULL THEN 1
                 WHEN (CASE WHEN json_valid(t.source_metadata_json)
                       THEN json_extract(t.source_metadata_json, '$.source_semantic') END) = 'provider_managed' THEN 1
                 WHEN json_valid(s.raw_json) THEN json_extract(s.raw_json, '$._fwrouter_parser_format') = 'provider_managed'
                 ELSE 0
               END""",
        (_PROVIDER_APPLIED_MATERIAL, *ids),
    )
    result: dict[str, list[Any]] = {}
    for row in rows:
        result.setdefault(row["logical_server_id"], []).append(row)
    return result


def _provider_applied_row(row: Any) -> bool:
    return (
        row["applied_revision"] == row["binding_revision"]
        and row["applied_member_id"] == row["current_member_id"]
        and row["applied_protocol"] == row["observed_protocol"]
    )


def _provider_probe_scopes(connection: Any, ids: list[str]) -> dict[str, _ProviderObservationScope]:
    """Runtime ownership is independent of the optional receipt for displayed Health."""
    scopes: dict[str, _ProviderObservationScope] = {}
    now = datetime.now(timezone.utc).timestamp()
    for logical_id, rows in _provider_material_rows(connection, ids).items():
        identity = sorted({
            json.dumps([
                row["source_ref"], row["provider_id"], row["resource_id"], row["binding_revision"], row["enabled"],
                row["current_member_id"], row["current_location_id"], row["observed_protocol"], row["inventory_state"],
                row["member_id"], row["runtime_name"], row["transport_fingerprint"],
                _json(row["source_metadata_json"]).get("_provider_material"),
            ], sort_keys=True, separators=(",", ":"))
            for row in rows
        })
        structural = hashlib.sha256(json.dumps([logical_id, identity], separators=(",", ":")).encode()).hexdigest()
        owner = None
        if len(rows) == 1:
            row = rows[0]
            material = _provider_material_digest(row)
            if (material and _provider_applied_row(row) and row["receipt_revision"] == row["binding_revision"]
                    and _json(row["receipt_json"]).get("material") == material
                    and type(row["receipt_observed_at"]) in (int, float) and 0 < row["receipt_observed_at"] <= now):
                owner = (material, float(row["receipt_observed_at"]))
        scopes[logical_id] = (structural, owner)
    return scopes


def _provider_health_owners(connection: Any, ids: list[str]) -> dict[str, _ProviderHealthOwner]:
    # Missing ID: not provider-managed; empty digest: receipt not proved.
    return {logical_id: scope[1] or ("", 0.0) for logical_id, scope in _provider_probe_scopes(connection, ids).items()}


def _provider_runtime_token(scope: _ProviderObservationScope | None) -> str | None:
    return scope[0] if scope is not None else None


def _provider_local_owner(
    captured: _ProviderObservationScope | None, current: _ProviderObservationScope | None,
) -> _ProviderHealthOwner | None:
    return current[1] if captured is not None and current is not None and captured == current else None


def _provider_observation_matches(captured: _ProviderObservationScope | None, current: _ProviderObservationScope | None) -> bool:
    return _provider_runtime_token(captured) == _provider_runtime_token(current)


def _private_probe_evidence(
    evidence: dict[str, Any], scope: _ProviderObservationScope | None, witness: str | None,
    previous_evidence: Any = None,
) -> dict[str, Any]:
    out = {k: v for k, v in evidence.items() if k not in {_PROVIDER_WITNESS, _PROVIDER_RUNTIME_SCOPE}}
    if scope is not None:
        out[_PROVIDER_RUNTIME_SCOPE] = scope[0]
        if (witness is None and scope[1] is not None
                and _provider_runtime_sample_visible(previous_evidence, scope)
                and _provider_sample_visible(previous_evidence, scope[1])):
            # Repeated readback of the identical sample keeps existing evidence.
            witness = scope[1][0]
        if witness:
            out[_PROVIDER_WITNESS] = witness
    return out


def _provider_runtime_sample_visible(evidence_json: Any, scope: _ProviderObservationScope | None) -> bool:
    bound = _json(evidence_json).get(_PROVIDER_RUNTIME_SCOPE)
    # A legacy operational sample does not prove a material transition; a bound
    # sample does. Missing optional Health proof is not an operational failure.
    return bound is None or bound == _provider_runtime_token(scope)


def _provider_material_token(owner: _ProviderHealthOwner | None) -> str | None:
    return owner[0] if owner is not None else None


def _provider_sample_visible(evidence_json: Any, owner: _ProviderHealthOwner | str | None) -> bool:
    token = _provider_material_token(owner) if isinstance(owner, tuple) else owner
    return token is None or bool(token and _json(evidence_json).get(_PROVIDER_WITNESS) == token)


def _provider_checked_at(value: Any, owner: _ProviderHealthOwner) -> str | None:
    # Preserve timestamp precision for the ownership floor. The DB timestamp
    # remains second-precision for the existing R4 readback contract.
    now = datetime.now(timezone.utc)
    stamped = _native_bulk_timestamp(value, now=now)
    if stamped is None:
        return None
    precise = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if precise.tzinfo is None:
        precise = precise.replace(tzinfo=timezone.utc)
    return stamped if precise.timestamp() >= owner[1] else None


def _provider_sample_attributable(item: dict[str, Any], owner: _ProviderHealthOwner, started_at: str) -> bool:
    status, latency = item.get("status"), item.get("latency_ms")
    if not isinstance(status, str) or status not in {"healthy", "failed"}:
        return False
    checked_at = _provider_checked_at(item.get("_provider_checked_at", item.get("checked_at")), owner)
    return bool(checked_at and checked_at >= started_at
                and (status == "failed" and latency is None or type(latency) is int and 0 <= latency <= 65535))


def _provider_fallback_sample_typed(ok: Any, latency: Any) -> bool:
    return type(ok) is bool and (
        (ok is False and latency is None) or (type(latency) is int and 0 <= latency <= 65535)
    )


def _provider_fallback_witness(
    captured: _ProviderObservationScope | None, current: _ProviderObservationScope | None, *, typed: bool,
) -> str | None:
    # Empty explicitly suppresses reuse of a previous witness for an untyped input.
    return _provider_material_token(_provider_local_owner(captured, current)) if typed else ""


def _record_provider_verification_delay(logical_id: str, target: str, member: str, latency: Any) -> None:
    scope = _PROVIDER_VERIFICATION_DELAYS.get()
    if scope is not None and scope[:3] == (logical_id, target, member) and _provider_fallback_sample_typed(True, latency):
        scope[3].add(latency)


def _record_provider_verification_snapshot(
    logical_id: str, target: str, member: str, snapshot: Any, started_at: datetime,
) -> None:
    scope = _PROVIDER_VERIFICATION_DELAYS.get()
    if (scope is None or scope[:3] != (logical_id, target, member) or not isinstance(snapshot, dict)
            or snapshot.get("ok") is not True or snapshot.get("logical_runtime_target") != target
            or snapshot.get("effective_member_runtime_identity") != member):
        return
    members = snapshot.get("members")
    if not isinstance(members, list):
        return
    matched = [item for item in members if isinstance(item, dict) and item.get("runtime_identity") == member]
    if len(matched) != 1 or matched[0].get("status") != "healthy":
        return
    raw_checked_at = matched[0].get("checked_at")
    if not isinstance(raw_checked_at, str):
        return
    try:
        checked_at = datetime.fromisoformat(raw_checked_at.replace("Z", "+00:00"))
        if checked_at.tzinfo is None:
            return
        checked_at = checked_at.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return
    # The canonical seconds remain suitable for stored health but do not
    # prove that a member measurement happened after this particular call began.
    if started_at <= checked_at <= datetime.now(timezone.utc):
        _record_provider_verification_delay(logical_id, target, member, matched[0].get("latency_ms"))


def _without_member_health(row: Any) -> Any:
    return {**dict(row), "status": None, "latency_ms": None, "checked_at": None, "is_stale": False,
            "error_code": None, "error_message": None, "evidence_json": None}


def _provider_member_health(row: Any, owner: _ProviderHealthOwner | None) -> Any:
    return row if _provider_sample_visible(row["evidence_json"], owner) else _without_member_health(row)


def _member_status(row: Any) -> str:
    status = str(row["status"] or "unknown")
    if status in {"healthy", "failed"} and bool(row["is_stale"]):
        return "stale"
    if status in {"unknown", "healthy", "failed", "stale", "unsupported"}:
        return status
    return "unknown"


def _health_diagnostics(members: list[dict[str, Any]], probe: Any | None) -> dict[str, Any]:
    breakdown = {key: 0 for key in ("healthy", "failed", "stale", "unknown", "unsupported")}
    active_members = [member for member in members if member.get("is_active")]
    for member in active_members:
        status = member.get("status") if member.get("status") in breakdown else "unknown"
        breakdown[status] += 1
    if breakdown["healthy"]:
        reason = "effective_member_healthy" if any(m.get("is_effective_active") and m.get("status") == "healthy" for m in active_members) else "healthy_member_available"
    elif breakdown["failed"] and not any(breakdown[key] for key in ("stale", "unknown", "unsupported")):
        reason = "all_members_failed"
    else:
        reason = "health_evidence_incomplete"
    evidence = next((m for m in active_members if m.get("is_effective_active") and m.get("checked_at")), None)
    if evidence is None:
        evidence = max((m for m in active_members if m.get("checked_at")), key=lambda m: str(m.get("checked_at")), default=None)
    return {
        "health_reason": reason,
        "evidence_source": evidence.get("source") if evidence else None,
        "checked_at": evidence.get("checked_at") if evidence else None,
        "freshness": evidence.get("freshness") if evidence else "unknown",
        "breakdown": breakdown,
        "group_probe_outcome": (
            {
                "outcome": probe["outcome"],
                "checked_at": probe["checked_at"],
                "error_code": probe["error_code"],
                "error_message": probe["error_message"],
                "evidence": {k: v for k, v in _json(probe["evidence_json"]).items()
                             if k not in {_PROVIDER_WITNESS, _PROVIDER_RUNTIME_SCOPE}},
            }
            if probe is not None else None
        ),
    }


_LOGICAL_RUNTIME_NAME = """COALESCE(
    json_extract(s.raw_json, '$._fwrouter_runtime_name'),
    json_extract(s.raw_json, '$.name'), s.server_name, s.server_id
)"""


def _logical_runtime_name(connection: Any, logical_server_id: str) -> str:
    row = connection.execute(
        f"SELECT {_LOGICAL_RUNTIME_NAME} AS runtime_name FROM servers s WHERE s.server_id = ?",
        (logical_server_id,),
    ).fetchone()
    if row is None:
        return logical_server_id
    return str(row["runtime_name"] or logical_server_id)


_ACTIVE_LOGICAL_RUNTIME_TARGETS = f"""
    SELECT t.logical_server_id, t.active_member_id, {_LOGICAL_RUNTIME_NAME} AS target
    FROM logical_server_topology t JOIN servers s ON s.server_id = t.logical_server_id
    WHERE s.inventory_state = 'active'
"""


def _unique_active_targets(connection: Any, targets: list[str], *, logical_only: bool = True) -> set[str]:
    if not targets:
        return set()
    slots = ", ".join("?" for _ in targets)
    owners = (
        _ACTIVE_LOGICAL_RUNTIME_TARGETS if logical_only
        else f"SELECT {_LOGICAL_RUNTIME_NAME} AS target FROM servers s WHERE s.inventory_state = 'active'"
    )
    return {row["target"] for row in connection.execute(
        f"SELECT target FROM ({owners}) WHERE target IN ({slots}) GROUP BY target HAVING COUNT(*) = 1",
        targets,
    )}


def _recovery_auto_targets(connection: Any, logical_server_id: str | None = None) -> list:
    return connection.execute(
        f"""SELECT DISTINCT m.logical_server_id, {_LOGICAL_RUNTIME_NAME} AS target
            FROM logical_server_members m
            JOIN servers s ON s.server_id = m.logical_server_id
            JOIN server_preferences sp ON sp.server_id = s.server_id
            WHERE m.is_active = 1 AND s.inventory_state = 'active' AND sp.vpn_auto = 1
              {"AND m.logical_server_id = ?" if logical_server_id is not None else ""}
            ORDER BY m.logical_server_id""",
        () if logical_server_id is None else (logical_server_id,),
    ).fetchall()


def list_recovery_vpn_auto_targets() -> list[tuple[str, str | None]]:
    with db_session() as connection:
        connection.execute("BEGIN")
        rows = _recovery_auto_targets(connection)
        targets = list(dict.fromkeys(row["target"] for row in rows if isinstance(row["target"], str) and row["target"]))
        unique = _unique_active_targets(connection, targets, logical_only=False)
    return [(row["logical_server_id"], row["target"] if row["target"] in unique else None) for row in rows]


def _native_bulk_owners(connection: Any, ids: list[str]) -> dict[str, tuple]:
    """Read only the active alias, roster and canonical effective member."""
    slots = ", ".join("?" for _ in ids)
    requested = connection.execute(
        f"{_ACTIVE_LOGICAL_RUNTIME_TARGETS} AND t.logical_server_id IN ({slots})", ids,
    ).fetchall()
    unique = _unique_active_targets(
        connection, sorted({row["target"] for row in requested if row["target"]}), logical_only=False,
    )
    if not unique:
        return {}
    roster: dict[str, list[tuple[str, str, str]]] = {item: [] for item in ids}
    usable: dict[str, str] = {}
    for row in connection.execute(
        f"""SELECT m.logical_server_id, m.member_id, m.member_runtime_name, m.transport_fingerprint,
              h.status = 'healthy' AND (h.checked_at IS NULL OR h.checked_at > datetime('now', ?)) AS usable
            FROM logical_server_members m
            LEFT JOIN logical_server_member_health h ON h.logical_server_id = m.logical_server_id
              AND h.member_id = m.member_id AND h.provider_role = ?
            WHERE m.is_active = 1 AND m.logical_server_id IN ({slots})
            ORDER BY m.member_order, m.member_id""",
        (f"-{DEFAULT_STALE_TTL_SECONDS} seconds", PROVIDER_ROLE_VPN_DATAPLANE, *ids),
    ):
        logical_id = row["logical_server_id"]
        roster[logical_id].append((row["member_id"], row["member_runtime_name"], row["transport_fingerprint"]))
        if row["usable"]:
            usable.setdefault(logical_id, row["member_id"])
    result = {}
    for row in requested:
        logical_id = row["logical_server_id"]
        members = roster[logical_id]
        if row["target"] in unique and members and len({name for _, name, _ in members if name}) == len(members):
            result[logical_id] = (
                str(row["target"]), tuple(sorted(members)), row["active_member_id"] or usable.get(logical_id),
            )
    return result


_NATIVE_AUTO_BULK = "native_auto_bulk"


def _native_bulk_runtime_owner(adapter: dict[str, Any], incarnation: str) -> tuple[str, str, str]:
    source = adapter.get("source")
    owner = (source.get("connection_id") or source.get("module")) if isinstance(source, dict) else None
    return (str(adapter.get("adapter_id") or "unknown"), str(owner or ""), incarnation)


def _native_bulk_timestamp(value: Any, *, now: datetime) -> str | None:
    if not isinstance(value, str) or ("T" not in value and " " not in value):
        return None
    try:
        timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        utc = (timestamp.replace(tzinfo=timezone.utc) if timestamp.tzinfo is None else timestamp).astimezone(timezone.utc)
        return utc.strftime("%Y-%m-%d %H:%M:%S") if utc <= now else None
    except (ValueError, OverflowError):
        return None


def _native_bulk_fresh(checked_at: str, now: datetime) -> bool:
    cutoff = now - timedelta(seconds=DEFAULT_STALE_TTL_SECONDS)
    return cutoff.strftime("%Y-%m-%d %H:%M:%S") < checked_at <= now.strftime("%Y-%m-%d %H:%M:%S")


def _native_probe_error_fields_valid(value: dict[str, Any]) -> bool:
    return all(value.get(key) is None or isinstance(value[key], str) for key in ("error_code", "error_message"))


def _active_direct_target_ids(connection: Any, logical_ids: list[str]) -> set[str]:
    slots = ", ".join("?" for _ in logical_ids)
    return {row["server_id"] for row in connection.execute(
        f"""SELECT s.server_id FROM servers s WHERE s.inventory_state = 'active' AND s.server_id IN ({slots})
            AND NOT EXISTS (SELECT 1 FROM logical_server_topology t WHERE t.logical_server_id = s.server_id)""",
        logical_ids,
    )}


def get_logical_runtime_name(logical_server_id: str) -> str:
    """Return the provider-neutral runtime target for a logical server."""
    with db_session() as connection:
        return _logical_runtime_name(connection, logical_server_id)


def capture_provider_observation_scopes(logical_server_ids: list[str]) -> dict[str, _ProviderObservationScope]:
    with db_session() as connection:
        return _provider_probe_scopes(connection, logical_server_ids)


def import_runtime_health_snapshot(
    logical_server_id: str,
    snapshot: dict[str, Any],
    *,
    adapter: dict[str, Any],
    probe_reason: str = "runtime_health_refresh",
    probe_lane: str = "recovery",
    expected_runtime_target: str | None = None,
    provider_scope: _ProviderObservationScope | None = None,
    provider_started_at: str | None = None,
) -> dict[str, Any]:
    """Persist an adapter health snapshot through the canonical health store."""
    return _import_runtime_snapshot(
        logical_server_id,
        snapshot,
        adapter=adapter,
        probe_reason=probe_reason,
        probe_lane=probe_lane,
        record_probe_outcome=True,
        recovery_target=expected_runtime_target,
        provider_scope=provider_scope,
        provider_started_at=provider_started_at,
    )


def _persist_member_health(
    connection: Any,
    *,
    logical_server_id: str,
    member_id: str,
    status: str,
    latency_ms: int | None,
    error_code: str | None,
    error_message: str | None,
    evidence: dict[str, Any],
    checked_at: str | None = None,
    provider_scope: _ProviderObservationScope | None = None,
    provider_witness: str | None = None,
) -> None:
    checked_at_value = _canonical_timestamp(checked_at)
    previous_row = connection.execute(
        """SELECT status, latency_ms, checked_at, error_code, error_message, evidence_json
        FROM logical_server_member_health WHERE logical_server_id = ? AND member_id = ? AND provider_role = ?""",
        (logical_server_id, member_id, PROVIDER_ROLE_VPN_DATAPLANE),
    ).fetchone()
    # Event transition identity uses persisted raw status, not TTL-projected
    # stale status. A healthy/failed sample aging past the TTL is not itself a
    # new member transition and must not create repeat events on every poll.
    previous_status = str(previous_row["status"] or "unknown") if previous_row is not None else None
    previous_evidence = None
    if previous_row and checked_at_value is not None and type(previous_row["latency_ms"]) is type(latency_ms) and (
        previous_row["status"], previous_row["latency_ms"], previous_row["checked_at"],
        previous_row["error_code"], previous_row["error_message"],
    ) == (status, latency_ms, checked_at_value, error_code, error_message):
        old = _json(previous_row["evidence_json"])
        if old.get("adapter_id") == evidence.get("adapter_id"):
            previous_evidence = previous_row["evidence_json"]
    private_evidence = _private_probe_evidence(evidence, provider_scope, provider_witness, previous_evidence)
    connection.execute(
        """
        INSERT INTO logical_server_member_health (logical_server_id, member_id, provider_role, status, latency_ms, checked_at, error_code, error_message, evidence_json, consecutive_failures)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, json(?), ?)
        ON CONFLICT(logical_server_id, member_id, provider_role) DO UPDATE SET
          status = excluded.status, latency_ms = excluded.latency_ms, checked_at = excluded.checked_at,
          error_code = excluded.error_code, error_message = excluded.error_message, evidence_json = excluded.evidence_json,
          consecutive_failures = CASE
            WHEN excluded.status = 'healthy' THEN 0
            WHEN excluded.status = 'failed' THEN logical_server_member_health.consecutive_failures + 1
            ELSE logical_server_member_health.consecutive_failures
          END
        WHERE logical_server_member_health.checked_at IS NULL
           OR (excluded.checked_at IS NOT NULL AND excluded.checked_at >= logical_server_member_health.checked_at)
        """,
        (
            logical_server_id,
            member_id,
            PROVIDER_ROLE_VPN_DATAPLANE,
            status,
            latency_ms,
            checked_at_value,
            error_code,
            error_message,
            json.dumps(private_evidence, ensure_ascii=False, sort_keys=True),
            1 if status == "failed" else 0,
        ),
    )
    resulting = connection.execute(
        "SELECT status, checked_at FROM logical_server_member_health WHERE logical_server_id = ? AND member_id = ? AND provider_role = ?",
        (logical_server_id, member_id, PROVIDER_ROLE_VPN_DATAPLANE),
    ).fetchone()
    if resulting is not None and previous_status != resulting["status"] and resulting["checked_at"] == checked_at_value:
        changed_status = str(resulting["status"])
        member_label = connection.execute(
            """SELECT s.server_name, m.member_order
               FROM logical_server_members m
               LEFT JOIN servers s ON s.server_id = m.logical_server_id
               WHERE m.logical_server_id = ? AND m.member_id = ?""",
            (logical_server_id, member_id),
        ).fetchone()
        safe_server_name = safe_human_label(
            str(member_label["server_name"] or "") if member_label else "",
            entity_id=logical_server_id,
        ) or ""
        write_operational_log_in_connection(
            connection,
            event_type="logical_member_health_transition",
            message="Logical member health state changed.",
            level="warning" if changed_status == "failed" else "info",
            component="health-runtime",
            details={
                **evidence,
                "event_code": "HEALTH_MEMBER_RECOVERED" if changed_status == "healthy" and previous_status in {"failed", "stale"} else "HEALTH_MEMBER_STATE_CHANGED",
                "operation": "member_health_check",
                "outcome": changed_status,
                "logical_server_id": logical_server_id,
                "member_id": member_id,
                "entity_type": "vpn_member",
                "entity_id": member_id,
                "logical_server_label": safe_server_name,
                "member_number": int(member_label["member_order"]) + 1 if member_label and member_label["member_order"] is not None else None,
                "adapter_id": evidence.get("adapter_id"),
                "evidence_source": evidence.get("evidence_source") or evidence.get("source"),
                "checked_at": checked_at_value,
                "last_observation_at": checked_at_value,
                "old_status": previous_status,
                "new_status": changed_status,
                "error_code": error_code,
                "error_reason": error_code,
                "error_message": error_message,
            },
        )


def _runtime_snapshot(
    logical_server_id: str,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    adapter, operations, capabilities = _runtime_context()
    if not _native_health_available(operations, capabilities):
        return adapter, None
    with db_session() as connection:
        logical_runtime_name = _logical_runtime_name(connection, logical_server_id)
    try:
        snapshot = operations.get_logical_group_state(logical_runtime_name)
    except Exception as exc:
        snapshot = {
            "ok": False,
            "logical_runtime_target": logical_runtime_name,
            "members": [],
            "error_code": "RUNTIME_LOGICAL_STATE_UNAVAILABLE",
            "error_message": str(exc),
        }
    return adapter, snapshot if isinstance(snapshot, dict) else None


def _revalidate_native_bulk(
    connection: Any, logical_id: str, pending: dict[str, Any], snapshot: dict[str, Any],
    observations: list[dict[str, Any]], owner: tuple, *, provider_scope: _ProviderObservationScope | None = None,
) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]]] | None:
    now = datetime.now(timezone.utc)
    if (
        owner[:2] != pending["owner"][:2]
        or not _native_bulk_fresh(pending["checked_at"], now) or not _native_bulk_fresh(snapshot["checked_at"], now)
    ):
        return None
    target, roster, current = owner
    if target != snapshot["logical_runtime_target"]:
        return None
    by_runtime = {name: {"member_id": member_id} for member_id, name, _ in roster}
    sampled = by_runtime.get(snapshot.get("effective_member_runtime_identity"), {}).get("member_id")
    if current != pending["owner"][2] and (sampled is None or current != sampled):
        return None

    selected = connection.execute(
        """SELECT outcome, checked_at, error_code, error_message, evidence_json FROM logical_server_group_probe_outcome
           WHERE logical_server_id = ? AND provider_role = ?""",
        (logical_id, PROVIDER_ROLE_VPN_DATAPLANE),
    ).fetchone()
    group_time = snapshot["checked_at"]
    equal = selected is not None and str(selected["checked_at"]) == group_time
    if selected is not None and (str(selected["checked_at"]) > group_time or equal and (
        (selected["outcome"], selected["error_code"], selected["error_message"])
        != (_group_probe_outcome(snapshot), snapshot.get("error_code"), snapshot.get("error_message"))
        or sampled is not None and current != sampled
        or not _provider_runtime_sample_visible(selected["evidence_json"], provider_scope)
    )):
        return None
    seen = {row["member_id"]: row for row in connection.execute(
        """SELECT member_id, checked_at, status, latency_ms, error_code, error_message, evidence_json
           FROM logical_server_member_health WHERE logical_server_id = ? AND provider_role = ?""",
        (logical_id, PROVIDER_ROLE_VPN_DATAPLANE),
    )}
    fresh = []
    for item in observations:
        checked_at = item.get("checked_at")
        if _native_bulk_timestamp(checked_at, now=now) is None and checked_at is not None:
            return None
        if not checked_at or not _native_bulk_fresh(checked_at, now):
            continue
        member_id = by_runtime[item["runtime_identity"]]["member_id"]
        old = seen.get(member_id)
        stored_at = str(old["checked_at"] or "") if old else ""
        if stored_at > checked_at:
            if member_id == sampled:
                return None
            continue
        if stored_at == checked_at:
            if (not _provider_runtime_sample_visible(old["evidence_json"], provider_scope)
                    or any(old[field] != item.get(field) for field in ("status", "latency_ms", "error_code", "error_message"))):
                return None
            continue
        fresh.append(item)
    if equal and fresh:
        return None

    return {"active_member_id": current, "reused": equal}, by_runtime, fresh


def _recovery_snapshot_topology(
    connection: Any, logical_server_id: str, expected_target: str, snapshot: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]] | None:
    if (
        snapshot.get("logical_runtime_target") != expected_target
        or type(snapshot.get("ok")) is not bool
        or snapshot.get("error_code") == "RUNTIME_INVALID_HEALTH_REFRESH"
        or not _native_probe_error_fields_valid(snapshot)
    ):
        return None
    allowed_outcomes = ("success",) if snapshot["ok"] else ("timeout", "transport_error", "runtime_missing")
    if (
        ("probe_outcome" in snapshot and snapshot["probe_outcome"] not in allowed_outcomes)
        or (snapshot["ok"] and (snapshot.get("error_code") or "").strip())
    ):
        return None
    now = datetime.now(timezone.utc)
    group_at = None
    for key in ("checked_at", "observed_at"):
        value = snapshot.get(key)
        if value is None:
            continue
        timestamp = _native_bulk_timestamp(value, now=now)
        if timestamp is None:
            return None
        group_at = group_at or timestamp
    if snapshot["ok"] and (group_at is None or not _native_bulk_fresh(group_at, now)):
        return None
    rows = _recovery_auto_targets(connection, logical_server_id)
    if (
        not rows or rows[0]["target"] != expected_target
        or expected_target not in _unique_active_targets(connection, [expected_target], logical_only=False)
    ):
        return None
    topology = _read_logical_topology(connection, logical_server_id)
    if topology is None:
        return None
    active = [member for member in topology["members"] if member["is_active"]]
    by_runtime = {member["runtime_name"]: member for member in active if member["runtime_name"]}
    members = snapshot.get("members")
    effective = snapshot.get("effective_member_runtime_identity")
    if (
        not by_runtime or len(by_runtime) != len(active) or not isinstance(members, list)
        or (effective is not None and (not isinstance(effective, str) or effective not in by_runtime))
    ):
        return None
    seen: set[str] = set()
    has_fresh_observation = False
    for member in members:
        identity = member.get("runtime_identity") if isinstance(member, dict) else None
        if not isinstance(identity, str) or identity not in by_runtime or identity in seen:
            return None
        if not _native_probe_error_fields_valid(member):
            return None
        status = str(member.get("status") or "unknown").strip().lower()
        observed = status in {"healthy", "failed"}
        delay = member.get("latency_ms")
        checked_at = member.get("checked_at")
        if (status == "healthy" or delay is not None) and (type(delay) is not int or not 0 <= delay <= 65535):
            return None
        if observed or checked_at is not None:
            sampled_at = _native_bulk_timestamp(checked_at, now=now)
            if sampled_at is None:
                return None
            if observed and _native_bulk_fresh(sampled_at, now):
                has_fresh_observation = True
        seen.add(identity)
    if snapshot["ok"] and not has_fresh_observation:
        return None
    return topology, by_runtime


def _import_runtime_snapshot(
    logical_server_id: str,
    snapshot: dict[str, Any],
    *,
    adapter: dict[str, Any],
    probe_reason: str,
    probe_lane: str,
    update_active: bool = True,
    record_probe_outcome: bool = False,
    effective_only: bool = False,
    expected_selection_revision: int | None = None,
    native_bulk: dict[str, Any] | None = None,
    bulk_connection: Any | None = None,
    bulk_owner: tuple | None = None,
    validate_only: bool = False,
    recovery_target: str | None = None,
    provider_scope: _ProviderObservationScope | None = None,
    provider_started_at: str | None = None,
    bulk_provider_scope: _ProviderObservationScope | None = None,
) -> dict[str, Any]:
    strict_recovery = recovery_target is not None
    topology = get_logical_topology(logical_server_id) if native_bulk is None and not strict_recovery else {}
    if topology is None:
        return {"ok": False, "error_code": "LOGICAL_SERVER_NOT_FOUND"}
    by_runtime = {
        str(member["runtime_name"]): member
        for member in topology.get("members", [])
        if member["is_active"]
    }
    effective_runtime = str(snapshot.get("effective_member_runtime_identity") or "").strip()
    effective_member = by_runtime.get(effective_runtime)
    imported = 0
    observations = [] if strict_recovery else [item for item in snapshot.get("members") or [] if isinstance(item, dict)]
    if effective_only:
        observations = [item for item in observations if str(item.get("runtime_identity") or "") == effective_runtime]
    with (nullcontext(bulk_connection) if bulk_connection is not None else db_session()) as connection:
        if bulk_connection is None and (strict_recovery or expected_selection_revision is not None or provider_scope is not None):
            connection.execute("BEGIN IMMEDIATE")
        current_scope = (bulk_provider_scope if native_bulk is not None
                         else _provider_probe_scopes(connection, [logical_server_id]).get(logical_server_id))
        publish_observation = _provider_observation_matches(provider_scope, current_scope)
        if not publish_observation and not strict_recovery:
            return {"ok": False, "error_code": "VPN_AUTO_SELECTION_STALE_STATE"}
        local_owner = _provider_local_owner(provider_scope, current_scope)
        if recovery_target is not None:
            bound = _recovery_snapshot_topology(connection, logical_server_id, recovery_target, snapshot)
            if bound is None:
                return {"ok": False, "error_code": "RUNTIME_INVALID_HEALTH_REFRESH"}
            topology, by_runtime = bound
            observations = snapshot["members"]
            effective_runtime = (snapshot.get("effective_member_runtime_identity") or "") if snapshot["ok"] else ""
            effective_member = by_runtime.get(effective_runtime)
        if native_bulk is None and expected_selection_revision is not None:
            from fwrouter_api.services.vpn_auto_selection_state import read_selection_revision

            if read_selection_revision(connection) != expected_selection_revision:
                return {"ok": False, "error_code": "VPN_AUTO_SELECTION_STALE_STATE"}
        if native_bulk is not None:
            if bulk_connection is None or bulk_owner is None:
                return {"ok": False, "error_code": "VPN_AUTO_SELECTION_STALE_STATE"}
            checked = _revalidate_native_bulk(
                connection, logical_server_id, native_bulk, snapshot, observations, bulk_owner, provider_scope=current_scope,
            )
            if checked is None:
                return {"ok": False, "error_code": "VPN_AUTO_SELECTION_STALE_STATE"}
            topology, by_runtime, observations = checked
            effective_member = by_runtime.get(effective_runtime)
            if validate_only or topology["reused"]:
                return {"accepted": True, "reused": topology["reused"]}
        elif expected_selection_revision is not None:
            current_members = connection.execute(
                "SELECT member_id, member_runtime_name FROM logical_server_members WHERE logical_server_id = ? AND is_active = 1",
                (logical_server_id,),
            ).fetchall()
            current_runtime_names = {str(row["member_runtime_name"]) for row in current_members}
            if any(
                str(item.get("runtime_identity") or "") not in current_runtime_names
                for item in observations
                if str(item.get("runtime_identity") or "")
            ):
                return {"ok": False, "error_code": "VPN_AUTO_SELECTION_TOPOLOGY_CHANGED"}
            if record_probe_outcome and publish_observation:
                seen = connection.execute(
                    "SELECT checked_at, evidence_json FROM logical_server_group_probe_outcome "
                    "WHERE logical_server_id = ? AND provider_role = ?",
                    (logical_server_id, PROVIDER_ROLE_VPN_DATAPLANE),
                ).fetchone()
                sampled_at = _canonical_timestamp(snapshot.get("checked_at") or snapshot.get("observed_at"))
                if seen and sampled_at and str(seen["checked_at"]) >= sampled_at:
                    if not _provider_runtime_sample_visible(seen["evidence_json"], current_scope):
                        return {"ok": False, "error_code": "VPN_AUTO_SELECTION_STALE_STATE"}
                    return {"ok": True, "reused": True}

        def witnessed(item: dict[str, Any]) -> str | None:
            if (local_owner is not None and provider_started_at is not None
                    and _provider_sample_attributable(item, local_owner, provider_started_at)):
                return local_owner[0]
            return None

        if record_probe_outcome and publish_observation:
            group_witness = next((
                token for item in observations
                if str(item.get("runtime_identity") or "").strip() in by_runtime and (token := witnessed(item)) is not None
            ), None)
            if snapshot.get("ok") is False and local_owner is not None and provider_started_at is not None:
                stamp = _provider_checked_at(snapshot.get("checked_at") or snapshot.get("observed_at"), local_owner)
                if stamp is not None and stamp >= provider_started_at:
                    group_witness = local_owner[0]
            _persist_group_probe_outcome(connection, logical_server_id, snapshot, adapter, provider_scope=current_scope,
                                         provider_witness=group_witness)
        for observation in observations if publish_observation else ():
            runtime_identity = observation["runtime_identity"] if strict_recovery else str(observation.get("runtime_identity") or "").strip()
            member = by_runtime.get(runtime_identity)
            if member is None:
                continue
            status = str(observation.get("status") or "unknown").strip().lower()
            if status not in {"unknown", "healthy", "failed", "stale", "unsupported"}:
                status = "unknown"
            checked_at = _canonical_timestamp(observation.get("checked_at"))
            if status in {"healthy", "failed"} and checked_at is None:
                status = "unknown"
            _persist_member_health(
                connection,
                logical_server_id=logical_server_id,
                member_id=str(member["member_id"]),
                status=status,
                latency_ms=observation.get("latency_ms") if isinstance(observation.get("latency_ms"), int) else None,
                error_code=observation.get("error_code"),
                error_message=observation.get("error_message"),
                checked_at=checked_at,
                provider_scope=current_scope,
                provider_witness=witnessed(observation),
                evidence={
                    "adapter_id": adapter.get("adapter_id"),
                    "provider_role": PROVIDER_ROLE_VPN_DATAPLANE,
                    "evidence_source": snapshot.get("evidence_source") or "runtime_native",
                    "probe_reason": probe_reason,
                    "probe_lane": probe_lane,
                    "logical_runtime_target": snapshot.get("logical_runtime_target"),
                    "runtime_identity": runtime_identity,
                    "snapshot_observed_at": snapshot.get("observed_at"),
                    "snapshot_id": snapshot.get("snapshot_id"),
                },
            )
            imported += 1
        if update_active and effective_member is not None and publish_observation:
            previous_member_id = str(topology.get("active_member_id") or "") or None
            new_member_id = str(effective_member["member_id"])
            if native_bulk is None or previous_member_id != new_member_id:
                connection.execute(
                    "UPDATE logical_server_topology SET active_member_id = ?, updated_at = CURRENT_TIMESTAMP WHERE logical_server_id = ?",
                    (new_member_id, logical_server_id),
                )
            if previous_member_id != new_member_id:
                write_operational_log_in_connection(
                    connection,
                    event_type="logical_effective_member_changed",
                    message="Effective logical member changed.",
                    level="info",
                    component="health-runtime",
                    details={
                        "event_code": "HEALTH_EFFECTIVE_MEMBER_CHANGED",
                        "operation": "effective_member_observation",
                        "outcome": "changed",
                        "logical_server_id": logical_server_id,
                        "old_member_id": previous_member_id,
                        "member_id": new_member_id,
                        "new_member_id": new_member_id,
                        "adapter_id": adapter.get("adapter_id"),
                        "evidence_source": snapshot.get("evidence_source") or "runtime_native",
                        "checked_at": snapshot.get("checked_at") or snapshot.get("observed_at"),
                    },
                )
    return {
        "ok": bool(snapshot.get("ok")),
        "logical_server_id": logical_server_id,
        "logical_runtime_target": snapshot.get("logical_runtime_target"),
        "member_id": str(effective_member["member_id"]) if effective_member else None,
        "member_runtime_name": effective_runtime or None,
        "observed_at": snapshot.get("observed_at"),
        "evidence_source": snapshot.get("evidence_source") or "runtime_native",
        "imported": imported,
        "error_code": snapshot.get("error_code"),
        "error_message": snapshot.get("error_message"),
        **({"accepted": True} if native_bulk is not None else {}),
    }


def _accept_native_bulk_observations(
    samples: dict[str, tuple[str, dict[str, Any]]], *, runtime_owner: tuple[str, str, str] | None,
    revision: int | None, validate_only: bool,
) -> dict[str, dict[str, Any]]:
    """One alias lookup and one SQLite snapshot for the whole publication."""
    from fwrouter_api.services.vpn_auto_selection_state import read_selection_revision

    if type(revision) is not int or runtime_owner is None or not runtime_owner[2]:
        return {}
    bound = {
        server_id: pending for server_id, (target, pending) in samples.items()
        if pending.get("kind") == _NATIVE_AUTO_BULK and pending.get("runtime") == runtime_owner
        and pending.get("revision") == revision and isinstance(pending.get("snapshot"), dict)
        and pending["snapshot"]["logical_runtime_target"] == target
    }
    if not bound:
        return {}
    with db_session() as connection:
        connection.execute("BEGIN" if validate_only else "BEGIN IMMEDIATE")
        try:
            if read_selection_revision(connection) != revision:
                return {}
        except ValueError:
            return {}
        owners = _native_bulk_owners(connection, list(bound))
        current_provider_scopes = _provider_probe_scopes(connection, list(owners))
        receipts = {
            server_id: _import_runtime_snapshot(
                server_id, pending["snapshot"], adapter={"adapter_id": runtime_owner[0]},
                probe_reason=pending["reason"], probe_lane=pending["lane"], record_probe_outcome=True,
                native_bulk=pending, bulk_connection=connection, bulk_owner=owners[server_id],
                validate_only=validate_only, provider_scope=pending.get("provider_scope"),
                provider_started_at=pending.get("provider_started_at"), bulk_provider_scope=current_provider_scopes.get(server_id),
            )
            for server_id, pending in bound.items() if server_id in owners
        }
    return receipts


def persist_logical_server_probe_result(
    logical_server_id: str,
    pending: dict[str, Any],
    *,
    adapter_id: str,
    probe_reason: str,
    probe_lane: str,
    expected_selection_revision: int | None,
) -> dict[str, Any]:
    """Persist an automatic probe only after its caller revalidates ownership."""
    if str(pending.get("kind") or "") == "runtime_snapshot":
        return _import_runtime_snapshot(
            logical_server_id,
            pending.get("snapshot") if isinstance(pending.get("snapshot"), dict) else {},
            adapter={"adapter_id": adapter_id},
            probe_reason=probe_reason,
            probe_lane=probe_lane,
            record_probe_outcome=True,
            expected_selection_revision=expected_selection_revision,
            provider_scope=pending.get("provider_scope"),
            provider_started_at=pending.get("provider_started_at"),
        )
    if str(pending.get("kind") or "") != "member_health":
        return {"ok": False, "error_code": "LOGICAL_PROBE_RESULT_UNAVAILABLE"}

    with db_session() as connection:
        provider_scope = pending.get("provider_scope")
        if expected_selection_revision is not None or provider_scope is not None:
            connection.execute("BEGIN IMMEDIATE")
        current_scope = _provider_probe_scopes(connection, [logical_server_id]).get(logical_server_id)
        if not _provider_observation_matches(provider_scope, current_scope):
            return {"ok": False, "error_code": "VPN_AUTO_SELECTION_STALE_STATE"}
        if expected_selection_revision is not None:
            from fwrouter_api.services.vpn_auto_selection_state import read_selection_revision

            if read_selection_revision(connection) != expected_selection_revision:
                return {"ok": False, "error_code": "VPN_AUTO_SELECTION_STALE_STATE"}
        member = connection.execute(
            "SELECT member_runtime_name FROM logical_server_members WHERE logical_server_id = ? AND member_id = ? AND is_active = 1",
            (logical_server_id, pending.get("member_id")),
        ).fetchone()
        if member is None or str(member["member_runtime_name"]) != str(pending.get("member_runtime_name")):
            return {"ok": False, "error_code": "VPN_AUTO_SELECTION_TOPOLOGY_CHANGED"}
        topology = _read_logical_topology(connection, logical_server_id)
        if topology is None:
            return {"ok": False, "error_code": "VPN_AUTO_SELECTION_TOPOLOGY_CHANGED"}
        current = topology["active_member_id"]
        sampled = str(pending["member_id"])
        stale = {"ok": False, "error_code": "VPN_AUTO_SELECTION_STALE_STATE"}
        observation = pending["effective_observation"]
        observation_adapter_id = observation.get("runtime_adapter_id")
        if pending["evidence"].get("adapter_id") != adapter_id or (
            observation_adapter_id != adapter_id
            and (observation_adapter_id is not None or observation["source"] != "single_member")
        ):
            return stale
        if current not in (pending["baseline_member_id"], sampled):
            return stale

        seen = connection.execute(
            "SELECT checked_at, status, latency_ms, error_code, error_message, evidence_json FROM logical_server_member_health "
            "WHERE logical_server_id = ? AND member_id = ? AND provider_role = ?",
            (logical_server_id, sampled, PROVIDER_ROLE_VPN_DATAPLANE),
        ).fetchone()
        sampled_at = _canonical_timestamp(pending["checked_at"])
        if seen and sampled_at:
            seen_at = str(seen["checked_at"] or "")
            if seen_at > sampled_at:
                return stale
            if seen_at == sampled_at:
                # The store has second precision. Equal time alone does not identify a retry.
                if current != sampled or not _provider_runtime_sample_visible(seen["evidence_json"], current_scope) or any(
                    seen[field] != pending[field] for field in ("status", "latency_ms", "error_code", "error_message")
                ):
                    return stale
                return {"ok": True, "reused": True}

        changed = current != sampled
        if changed or pending["status"] == "healthy":
            connection.execute(
                "UPDATE logical_server_topology SET active_member_id = ?, updated_at = CURRENT_TIMESTAMP WHERE logical_server_id = ?",
                (sampled, logical_server_id),
            )
        if changed:
            write_operational_log_in_connection(
                connection,
                event_type="logical_effective_member_changed",
                message="Effective logical member changed.",
                level="info",
                component="health-runtime",
                details={
                    "event_code": "HEALTH_EFFECTIVE_MEMBER_CHANGED",
                    "operation": "effective_member_observation",
                    "outcome": "changed",
                    "logical_server_id": logical_server_id,
                    "old_member_id": current,
                    "member_id": sampled,
                    "new_member_id": sampled,
                    **({} if observation["source"] == "single_member" else {"adapter_id": observation["runtime_adapter_id"]}),
                    "evidence_source": observation["source"],
                    "checked_at": observation["observed_at"],
                },
            )
        _persist_member_health(
            connection,
            logical_server_id=logical_server_id,
            member_id=sampled,
            status=pending["status"],
            latency_ms=pending["latency_ms"],
            error_code=pending["error_code"],
            error_message=pending["error_message"],
            evidence=pending["evidence"],
            checked_at=sampled_at,
            provider_scope=current_scope,
            provider_witness=_provider_fallback_witness(
                provider_scope, current_scope, typed=pending.get("provider_fallback_typed") is True,
            ),
        )
    return {"ok": True, "member_id": sampled}


def _get_operational_topology(logical_server_id: str) -> dict[str, Any] | None:
    with db_session() as connection:
        if not connection.in_transaction:
            connection.execute("BEGIN")
        return _read_logical_topology(connection, logical_server_id)


def get_logical_topology(logical_server_id: str) -> dict[str, Any] | None:
    with db_session() as connection:
        if not connection.in_transaction:
            connection.execute("BEGIN")
        return _read_logical_topology(connection, logical_server_id, present_health=True)


def _read_logical_topology(
    connection: Any, logical_server_id: str, *, present_health: bool = False,
) -> dict[str, Any] | None:
    """R4 uses the internal view; the public view also requires the optional Health receipt."""
    topology = connection.execute(
        "SELECT logical_server_id, topology_kind, selection_policy, active_member_id FROM logical_server_topology WHERE logical_server_id = ?",
        (logical_server_id,),
    ).fetchone()
    if topology is None:
        return None
    group_probe = connection.execute(
        "SELECT outcome, checked_at, error_code, error_message, evidence_json FROM logical_server_group_probe_outcome WHERE logical_server_id = ? AND provider_role = ?",
        (logical_server_id, PROVIDER_ROLE_VPN_DATAPLANE),
    ).fetchone()
    members = connection.execute(
        """
        SELECT m.member_id, m.member_runtime_name, m.member_order, m.is_active,
               h.status, h.latency_ms, h.checked_at, h.error_code, h.error_message, h.evidence_json,
               CASE
                 WHEN h.checked_at IS NOT NULL AND h.checked_at <= datetime('now', ?) THEN 1
                 ELSE 0
               END AS is_stale
        FROM logical_server_members m
        LEFT JOIN logical_server_member_health h
          ON h.logical_server_id = m.logical_server_id
         AND h.member_id = m.member_id
         AND h.provider_role = ?
        WHERE m.logical_server_id = ?
        ORDER BY m.member_order, m.member_id
        """,
        (f"-{DEFAULT_STALE_TTL_SECONDS} seconds", PROVIDER_ROLE_VPN_DATAPLANE, logical_server_id),
    ).fetchall()
    active_member_id = topology["active_member_id"] or next(
        (row["member_id"] for row in members if row["is_active"] and _member_status(row) == "healthy"), None,
    )
    scope = _provider_probe_scopes(connection, [logical_server_id]).get(logical_server_id)
    if present_health:
        owner = (scope[1] or ("", 0.0)) if scope is not None else None
        members = [_provider_member_health(row, owner) for row in members]
        if group_probe is not None and not _provider_sample_visible(group_probe["evidence_json"], owner):
            group_probe = None
    else:
        members = [row if _provider_runtime_sample_visible(row["evidence_json"], scope)
                   else _without_member_health(row) for row in members]
        if group_probe is not None and not _provider_runtime_sample_visible(group_probe["evidence_json"], scope):
            group_probe = None
    active = [row for row in members if bool(row["is_active"])]
    usable = [row for row in active if _member_status(row) == "healthy"]
    status = "usable" if usable else ("unavailable" if active and all(_member_status(row) == "failed" for row in active) else "unknown")
    projected_members = [
            {
                "member_id": row["member_id"],
                "runtime_name": row["member_runtime_name"],
                "member_order": row["member_order"],
                "is_active": bool(row["is_active"]),
                "is_effective_active": row["member_id"] == active_member_id,
                "presentation_index": int(row["member_order"]) + 1,
                "status": _member_status(row),
                "fresh": _member_status(row) in {"healthy", "failed"},
                "stale": _member_status(row) == "stale",
                "latency_ms": row["latency_ms"],
                "checked_at": row["checked_at"],
                "source": (_json(row["evidence_json"]).get("evidence_source") or _json(row["evidence_json"]).get("source")),
                "probe_lane": _json(row["evidence_json"]).get("probe_lane"),
                "freshness": "fresh" if _member_status(row) in {"healthy", "failed"} else ("stale" if _member_status(row) == "stale" else "unknown"),
                "error_code": row["error_code"],
                "error_message": row["error_message"],
            }
            for row in members
        ]
    diagnostics = _health_diagnostics(projected_members, group_probe)
    return {
        "logical_server_id": topology["logical_server_id"],
        "topology_kind": topology["topology_kind"],
        "selection_policy": topology["selection_policy"],
        "active_member_id": active_member_id,
        "health": {"status": status, "usable_members": len(usable), "total_members": len(active)},
        "members": projected_members,
        **diagnostics,
    }


def _provider_members_for_logical_ids(logical_server_ids: list[str]) -> dict[str, list[dict[str, Any]]]:
    from fwrouter_api.services.provider_admin_projection import provider_members_by_logical_id

    return provider_members_by_logical_id(logical_server_ids)


def _provider_only_topology(logical_server_id: str, members: list[dict[str, Any]]) -> dict[str, Any]:
    active = [member for member in members if member.get("is_active", True)]
    for index, member in enumerate(members):
        member.update({
            "member_order": index,
            "presentation_index": index + 1,
            "status": "unknown",
            "fresh": False,
            "stale": False,
            "latency_ms": None,
            "checked_at": None,
            "source": None,
            "probe_lane": None,
            "freshness": "unknown",
            "is_effective_active": False,
        })
    return {
        "logical_server_id": logical_server_id,
        "topology_kind": "provider_managed",
        "selection_policy": "provider_managed",
        "active_member_id": None,
        "active_member_source": "runtime_unavailable",
        "runtime_observation_ok": False,
        "effective_latency_ms": None,
        "health": {"status": "unknown", "usable_members": 0, "total_members": len(active)},
        "members": members,
        "health_reason": "runtime_not_applied",
        "breakdown": {"healthy": 0, "failed": 0, "unknown": len(active), "stale": 0},
        "usable_members": 0,
        "total_members": len(active),
    }


def _merge_provider_members(
    topologies: dict[str, dict[str, Any]], logical_server_ids: list[str],
    *, provider_members: dict[str, list[dict[str, Any]]] | None = None,
) -> None:
    provider_by_id = provider_members if provider_members is not None else _provider_members_for_logical_ids(logical_server_ids)
    for logical_id, provider_members in provider_by_id.items():
        topology = topologies.get(logical_id)
        if topology is None:
            topologies[logical_id] = _provider_only_topology(logical_id, provider_members)
            continue
        members = topology.setdefault("members", [])
        by_id = {str(member.get("member_id") or ""): member for member in members}
        for provider_member in provider_members:
            member_id = str(provider_member.get("member_id") or "")
            existing = by_id.get(member_id)
            if existing is not None:
                # Provider current, locally applied, and effective runtime
                # identity are independent facts. Keep canonical local health
                # only when this exact provider identity was applied.
                effective = bool(existing.get("is_effective_active"))
                runtime_name = existing.get("runtime_name")
                is_active = existing.get("is_active")
                existing.update(provider_member)
                existing["runtime_name"] = runtime_name
                existing["is_active"] = is_active
                existing["is_effective_active"] = effective
                if not existing.get("is_provider_applied"):
                    existing.update({"status": "unknown", "fresh": False, "stale": False, "latency_ms": None,
                                     "checked_at": None, "source": None, "probe_lane": None, "freshness": "unknown"})
                continue
            provider_member.update({
                "member_order": len(members),
                "presentation_index": len(members) + 1,
                "status": "unknown",
                "fresh": False,
                "stale": False,
                "latency_ms": None,
                "checked_at": None,
                "source": None,
                "probe_lane": None,
                "freshness": "unknown",
                "is_effective_active": False,
            })
            members.append(provider_member)
            by_id[member_id] = provider_member
        active = [member for member in members if member.get("is_active", True)]
        usable = [member for member in active if member.get("status") == "healthy"]
        unavailable = bool(active) and all(member.get("status") == "failed" for member in active)
        topology["health"] = {
            "status": "usable" if usable else ("unavailable" if unavailable else "unknown"),
            "usable_members": len(usable),
            "total_members": len(active),
        }
        topology["usable_members"] = len(usable)
        topology["total_members"] = len(active)
        diagnostics = _health_diagnostics(members, None)
        if not topology.get("runtime_observation_ok") and topology.get("health_reason") == "runtime_not_applied":
            diagnostics["health_reason"] = "runtime_not_applied"
        group_probe_outcome = topology.get("group_probe_outcome")
        topology.update(diagnostics)
        topology["group_probe_outcome"] = group_probe_outcome
        effective_member = next((
            member for member in active
            if member.get("member_id") == topology.get("active_member_id")
        ), None)
        topology["effective_latency_ms"] = (
            effective_member.get("latency_ms")
            if effective_member and effective_member.get("fresh") and effective_member.get("status") == "healthy"
            else None
        )


def get_logical_topologies(
    logical_server_ids: list[str], *, _connection: Any = None,
) -> dict[str, dict[str, Any]]:
    ids = list(dict.fromkeys(str(item) for item in logical_server_ids if str(item).strip()))
    if not ids:
        return {}
    placeholders = ", ".join("?" for _ in ids)
    with (nullcontext(_connection) if _connection is not None else db_session()) as connection:
        if not connection.in_transaction:
            connection.execute("BEGIN")
        owners = _provider_health_owners(connection, ids)
        topology_rows = connection.execute(
            f"SELECT logical_server_id, topology_kind, selection_policy, active_member_id "
            f"FROM logical_server_topology WHERE logical_server_id IN ({placeholders})",
            tuple(ids),
        ).fetchall()
        member_rows = connection.execute(
            f"""
            SELECT m.logical_server_id, m.member_id, m.member_runtime_name, m.member_order, m.is_active,
                   h.status, h.latency_ms, h.checked_at, h.error_code, h.error_message, h.evidence_json,
                   CASE WHEN h.checked_at IS NOT NULL AND h.checked_at <= datetime('now', ?) THEN 1 ELSE 0 END AS is_stale
            FROM logical_server_members m
            LEFT JOIN logical_server_member_health h
              ON h.logical_server_id = m.logical_server_id
             AND h.member_id = m.member_id
             AND h.provider_role = ?
            WHERE m.logical_server_id IN ({placeholders})
            ORDER BY m.logical_server_id, m.member_order, m.member_id
            """,
            (f"-{DEFAULT_STALE_TTL_SECONDS} seconds", PROVIDER_ROLE_VPN_DATAPLANE, *ids),
        ).fetchall()
        probe_rows = connection.execute(
            f"SELECT logical_server_id, outcome, checked_at, error_code, error_message, evidence_json FROM logical_server_group_probe_outcome WHERE provider_role = ? AND logical_server_id IN ({placeholders})",
            (PROVIDER_ROLE_VPN_DATAPLANE, *ids),
        ).fetchall()
    members_by_id: dict[str, list[Any]] = {item: [] for item in ids}
    stored_usable: dict[str, str] = {}
    for row in member_rows:
        logical_id = str(row["logical_server_id"])
        if row["is_active"] and _member_status(row) == "healthy":
            stored_usable.setdefault(logical_id, row["member_id"])
        members_by_id.setdefault(logical_id, []).append(_provider_member_health(row, owners.get(logical_id)))
    probes_by_id = {str(row["logical_server_id"]): row for row in probe_rows
                    if _provider_sample_visible(row["evidence_json"], owners.get(str(row["logical_server_id"])))}
    result: dict[str, dict[str, Any]] = {}
    for row in topology_rows:
        server_id = str(row["logical_server_id"])
        members = members_by_id.get(server_id, [])
        active = [member for member in members if bool(member["is_active"])]
        usable = [member for member in active if _member_status(member) == "healthy"]
        active_member_id = row["active_member_id"] or stored_usable.get(server_id)
        status = "usable" if usable else ("unavailable" if active and all(_member_status(member) == "failed" for member in active) else "unknown")
        result[server_id] = {
            "logical_server_id": server_id,
            "topology_kind": row["topology_kind"],
            "selection_policy": row["selection_policy"],
            "active_member_id": active_member_id,
            "health": {"status": status, "usable_members": len(usable), "total_members": len(active)},
            "members": [
                {
                    "member_id": member["member_id"],
                    "runtime_name": member["member_runtime_name"],
                    "member_order": member["member_order"],
                    "is_active": bool(member["is_active"]),
                    "is_effective_active": member["member_id"] == active_member_id,
                    "presentation_index": int(member["member_order"]) + 1,
                    "status": _member_status(member),
                    "fresh": _member_status(member) in {"healthy", "failed"},
                    "stale": _member_status(member) == "stale",
                    "latency_ms": member["latency_ms"],
                    "checked_at": member["checked_at"],
                    "source": (_json(member["evidence_json"]).get("evidence_source") or _json(member["evidence_json"]).get("source")),
                    "probe_lane": _json(member["evidence_json"]).get("probe_lane"),
                    "freshness": "fresh" if _member_status(member) in {"healthy", "failed"} else ("stale" if _member_status(member) == "stale" else "unknown"),
                    "error_code": member["error_code"],
                    "error_message": member["error_message"],
                }
                for member in members
            ],
        }
        result[server_id].update(_health_diagnostics(result[server_id]["members"], probes_by_id.get(server_id)))
    return result


def get_runtime_logical_topology(logical_server_id: str) -> dict[str, Any] | None:
    return get_runtime_logical_topologies([logical_server_id]).get(str(logical_server_id))


def get_runtime_logical_topologies(logical_server_ids: list[str]) -> dict[str, dict[str, Any]]:
    topologies = get_logical_topologies(logical_server_ids)
    provider_members = _provider_members_for_logical_ids(logical_server_ids)
    if not topologies:
        return {
            logical_id: _provider_only_topology(logical_id, members)
            for logical_id, members in provider_members.items()
        }
    adapter, operations, capabilities = _runtime_context()
    runtime_targets: dict[str, str] = {}
    with db_session() as connection:
        for server_id, topology in topologies.items():
            if sum(1 for member in topology["members"] if member["is_active"]) > 1:
                runtime_targets[server_id] = _logical_runtime_name(connection, server_id)

    snapshots_by_target: dict[str, dict[str, Any]] = {}
    singleton_runtime_targets: set[str] = set()
    for server_id, topology in topologies.items():
        active_members = [member for member in topology["members"] if member["is_active"]]
        if len(active_members) == 1:
            singleton_runtime_targets.add(str(active_members[0].get("runtime_name") or ""))
    runtime_server_ids: set[str] | None = None
    runtime_server_inventory_read = False
    if singleton_runtime_targets:
        if RUNTIME_CAPABILITY_LIST_SERVERS in capabilities and callable(getattr(operations, "list_servers", None)):
            try:
                runtime_server_ids = set()
                for server in operations.list_servers():
                    server_id = (
                        server.get("server_id")
                        if isinstance(server, dict)
                        else getattr(server, "server_id", None)
                    )
                    server_name = (
                        server.get("server_name")
                        if isinstance(server, dict)
                        else getattr(server, "server_name", None)
                    )
                    for value in (server_id, server_name):
                        if str(value or "").strip():
                            runtime_server_ids.add(str(value))
                runtime_server_inventory_read = True
            except Exception:
                runtime_server_ids = None
    if runtime_targets:
        targets = list(runtime_targets.values())
        batch_state_supported = (
            RUNTIME_CAPABILITY_LOGICAL_GROUP_STATE_MANY in capabilities
            and callable(getattr(operations, "get_logical_groups_state", None))
        )
        if batch_state_supported:
            try:
                snapshots = operations.get_logical_groups_state(targets)
            except NotImplementedError:
                snapshots = []
                for target in targets:
                    try:
                        snapshots.append(operations.get_logical_group_state(target))
                    except Exception as exc:
                        snapshots.append(
                            _runtime_failure_snapshot(
                                target,
                                error_code="RUNTIME_LOGICAL_STATE_UNAVAILABLE",
                                error_message=str(exc),
                            )
                        )
            except Exception as exc:
                snapshots = [
                    _runtime_failure_snapshot(
                        target,
                        error_code="RUNTIME_LOGICAL_STATE_UNAVAILABLE",
                        error_message=str(exc),
                    )
                    for target in targets
                ]
        elif _runtime_group_state_available(operations, capabilities):
            snapshots = []
            for target in targets:
                try:
                    snapshots.append(operations.get_logical_group_state(target))
                except Exception as exc:
                        snapshots.append(
                            _runtime_failure_snapshot(
                                target,
                                error_code="RUNTIME_LOGICAL_STATE_UNAVAILABLE",
                                error_message=str(exc),
                            )
                        )
        else:
            snapshots = [
                _runtime_failure_snapshot(
                    target,
                    error_code="RUNTIME_PROXY_STATE_UNAVAILABLE",
                    error_message="Active runtime adapter does not expose logical group state.",
                )
                for target in targets
            ]
        snapshots_by_target = {
            str(snapshot.get("logical_runtime_target") or ""): snapshot
            for snapshot in snapshots
            if isinstance(snapshot, dict)
        }

    result: dict[str, dict[str, Any]] = {}
    for server_id, topology in topologies.items():
        active_members = [member for member in topology["members"] if member["is_active"]]
        if len(active_members) == 1:
            member = active_members[0]
            runtime_name = str(member.get("runtime_name") or "")
            if runtime_server_ids is not None:
                logical_label = runtime_name.split(" :: ", 1)[0]
                confirmed = (
                    runtime_name in runtime_server_ids
                    or logical_label in runtime_server_ids
                    or str(member.get("server_name") or "") in runtime_server_ids
                )
                observation = {
                    "ok": confirmed,
                    "not_applied": runtime_server_inventory_read and not confirmed,
                    "member_id": member["member_id"] if confirmed else None,
                    "source": "runtime_inventory" if confirmed else "runtime_not_applied",
                }
            elif _runtime_group_state_available(operations, capabilities):
                try:
                    with db_session() as connection:
                        runtime_target = _logical_runtime_name(connection, server_id)
                    snapshot = operations.get_logical_group_state(runtime_target)
                except Exception:
                    snapshot = None
                snapshot_members = {
                    str(item.get("runtime_identity") or "")
                    for item in (snapshot or {}).get("members") or []
                    if isinstance(item, dict)
                }
                confirmed = bool(snapshot and snapshot.get("ok") and runtime_name in snapshot_members)
                observation = {
                    "ok": confirmed,
                    "not_applied": bool(snapshot and snapshot.get("ok") and not confirmed),
                    "member_id": member["member_id"] if confirmed else None,
                    "source": "runtime_state" if confirmed else "runtime_not_applied" if snapshot and snapshot.get("ok") else "runtime_unavailable",
                }
            else:
                observation = {"ok": False, "not_applied": False, "member_id": None, "source": "runtime_unavailable"}
        else:
            snapshot = snapshots_by_target.get(runtime_targets.get(server_id, ""))
            if (
                (not snapshot or not snapshot.get("ok"))
                and (snapshot or {}).get("error_code") != "RUNTIME_LOGICAL_TARGET_NOT_FOUND"
            ):
                observation = observe_active_member(server_id, update_state=False)
                observation["not_applied"] = False
                snapshot = None
            else:
                observation = None
            selected = str((snapshot or {}).get("effective_member_runtime_identity") or "").strip()
            effective = next((member for member in active_members if member["runtime_name"] == selected), None)
            observation = observation or {
                "ok": bool(snapshot and snapshot.get("ok") and effective),
                "not_applied": bool(
                    snapshot
                    and (
                        (snapshot.get("ok") and not effective)
                        or snapshot.get("error_code") == "RUNTIME_LOGICAL_TARGET_NOT_FOUND"
                    )
                ),
                "member_id": effective["member_id"] if effective else None,
                "source": (snapshot or {}).get("evidence_source") if effective else "runtime_unavailable",
            }
        effective_member_id = str(observation.get("member_id") or "")
        effective_member = next(
            (member for member in active_members if member["member_id"] == effective_member_id),
            None,
        )
        topology["active_member_id"] = effective_member_id or None
        topology["active_member_source"] = observation.get("source") if observation.get("ok") else "runtime_unavailable"
        topology["runtime_observation_ok"] = bool(observation.get("ok"))
        topology["effective_latency_ms"] = (
            effective_member.get("latency_ms")
            if effective_member and effective_member.get("fresh") and effective_member.get("status") == "healthy"
            else None
        )
        if observation.get("not_applied"):
            topology["health"] = {
                "status": "unknown",
                "usable_members": 0,
                "total_members": len(active_members),
            }
            topology["health_reason"] = "runtime_not_applied"
        for member in topology["members"]:
            member["is_effective_active"] = member["member_id"] == effective_member_id
        result[server_id] = topology
    _merge_provider_members(result, logical_server_ids, provider_members=provider_members)
    return result


def observe_active_member(
    logical_server_id: str, *, update_state: bool = True,
    _bound_runtime: tuple[dict[str, Any], Any, tuple[str, str, str]] | None = None,
) -> dict[str, Any]:
    topology = get_logical_topology(logical_server_id)
    if topology is None:
        return {"ok": False, "logical_server_id": logical_server_id, "error_code": "LOGICAL_SERVER_NOT_FOUND"}
    active_members = [member for member in topology["members"] if member["is_active"]]
    if len(active_members) == 1:
        member = active_members[0]
        if update_state and topology.get("active_member_id") != member["member_id"]:
            with db_session() as connection:
                connection.execute(
                    "UPDATE logical_server_topology SET active_member_id = ?, updated_at = CURRENT_TIMESTAMP WHERE logical_server_id = ?",
                    (member["member_id"], logical_server_id),
                )
                write_operational_log_in_connection(
                    connection,
                    event_type="logical_effective_member_changed",
                    message="Effective logical member changed.",
                    level="info",
                    component="health-runtime",
                    details={
                        "event_code": "HEALTH_EFFECTIVE_MEMBER_CHANGED",
                        "operation": "effective_member_observation",
                        "outcome": "changed",
                        "logical_server_id": logical_server_id,
                        "old_member_id": topology.get("active_member_id"),
                        "member_id": member["member_id"],
                        "new_member_id": member["member_id"],
                        "evidence_source": "single_member",
                        "checked_at": _utc_timestamp(),
                    },
                )
        return {
            "ok": True,
            "logical_server_id": logical_server_id,
            "member_id": member["member_id"],
            "member_runtime_name": member["runtime_name"],
            "runtime_name": member["runtime_name"],
            "source": "single_member",
        }
    if _bound_runtime is None:
        adapter, operations, capabilities = _runtime_context()
    else:
        adapter, operations, _ = _bound_runtime
        capabilities = _runtime_capabilities(adapter)
    with db_session() as connection:
        logical_runtime_name = _logical_runtime_name(connection, logical_server_id)
    if _runtime_group_state_available(operations, capabilities):
        try:
            snapshot = operations.get_logical_group_state(logical_runtime_name)
        except Exception as exc:
            return {
                "ok": False,
                "logical_server_id": logical_server_id,
                "runtime_name": logical_runtime_name,
                "error_code": "RUNTIME_LOGICAL_STATE_UNAVAILABLE",
                "error_message": str(exc),
            }
        selected = str(snapshot.get("effective_member_runtime_identity") or "").strip()
        source = str(snapshot.get("evidence_source") or "runtime_native")
        observed_at = snapshot.get("observed_at")
    elif callable(getattr(operations, "get_proxy_state", None)):
        try:
            proxy_state = operations.get_proxy_state(logical_runtime_name)
        except Exception as exc:
            return {
                "ok": False,
                "logical_server_id": logical_server_id,
                "runtime_name": logical_runtime_name,
                "error_code": "RUNTIME_PROXY_STATE_UNAVAILABLE",
                "error_message": str(exc),
            }
        selected = str(proxy_state.get("now") or "").strip()
        source = "runtime_state"
        observed_at = _utc_timestamp()
    else:
        return {
            "ok": False,
            "logical_server_id": logical_server_id,
            "runtime_name": logical_runtime_name,
            "error_code": "RUNTIME_PROXY_STATE_UNAVAILABLE",
            "error_message": "Active runtime adapter does not expose logical group state.",
        }
    member = next((item for item in active_members if item["runtime_name"] == selected), None)
    if member is None:
        return {
            "ok": False,
            "logical_server_id": logical_server_id,
            "runtime_name": logical_runtime_name,
            "selected_runtime_name": selected or None,
            "error_code": "LOGICAL_ACTIVE_MEMBER_UNKNOWN",
            "error_message": "Mihomo selected member is not in logical topology.",
        }
    if update_state and topology.get("active_member_id") != member["member_id"]:
        with db_session() as connection:
            connection.execute(
                "UPDATE logical_server_topology SET active_member_id = ?, updated_at = CURRENT_TIMESTAMP WHERE logical_server_id = ?",
                (member["member_id"], logical_server_id),
            )
            write_operational_log_in_connection(
                connection,
                event_type="logical_effective_member_changed",
                message="Effective logical member changed.",
                level="info",
                component="health-runtime",
                details={
                    "event_code": "HEALTH_EFFECTIVE_MEMBER_CHANGED",
                    "operation": "effective_member_observation",
                    "outcome": "changed",
                    "logical_server_id": logical_server_id,
                    "old_member_id": topology.get("active_member_id"),
                    "member_id": member["member_id"],
                    "new_member_id": member["member_id"],
                    "adapter_id": adapter.get("adapter_id"),
                    "evidence_source": source,
                    "checked_at": observed_at,
                },
            )
    return {
        "ok": True,
        "logical_server_id": logical_server_id,
        "member_id": member["member_id"],
        "member_runtime_name": member["runtime_name"],
        "runtime_name": logical_runtime_name,
        "selected_runtime_name": selected,
        "source": source,
        "observed_at": observed_at,
        "runtime_adapter_id": adapter.get("adapter_id"),
    }


def observe_effective_members() -> dict[str, Any]:
    with db_session() as connection:
        logical_rows = [
            (
                str(row["logical_server_id"]),
                _logical_runtime_name(connection, str(row["logical_server_id"])),
            )
            for row in connection.execute(
                """
                SELECT m.logical_server_id
                FROM logical_server_members m
                JOIN servers s ON s.server_id = m.logical_server_id
                WHERE m.is_active = 1
                  AND s.inventory_state = 'active'
                GROUP BY m.logical_server_id
                ORDER BY m.logical_server_id
                """
            ).fetchall()
        ]
        provider_scopes = _provider_probe_scopes(connection, [logical_id for logical_id, _ in logical_rows])
    results: list[dict[str, Any]] = []
    adapter, operations, capabilities = _runtime_context()
    if (
        _native_health_available(operations, capabilities)
        and RUNTIME_CAPABILITY_LOGICAL_GROUP_STATE_MANY in capabilities
        and callable(getattr(operations, "get_logical_groups_state", None))
    ):
        try:
            snapshots = operations.get_logical_groups_state(
                [runtime_name for _, runtime_name in logical_rows]
            )
        except Exception as exc:
            snapshots = [
                _runtime_failure_snapshot(
                    runtime_name,
                    error_code="RUNTIME_LOGICAL_STATE_UNAVAILABLE",
                    error_message=str(exc),
                )
                for _, runtime_name in logical_rows
            ]
        snapshots_by_target = {
            str(snapshot.get("logical_runtime_target") or ""): snapshot
            for snapshot in snapshots
            if isinstance(snapshot, dict)
        }
        for logical_server_id, runtime_name in logical_rows:
            snapshot = snapshots_by_target.get(runtime_name)
            if snapshot is None:
                results.append(
                    {
                        "ok": False,
                        "logical_server_id": logical_server_id,
                        "error_code": "RUNTIME_LOGICAL_STATE_UNAVAILABLE",
                    }
                )
                continue
            results.append(
                _import_runtime_snapshot(
                    logical_server_id,
                    snapshot,
                    adapter=adapter,
                    probe_reason="background_observation",
                    probe_lane="background",
                    provider_scope=provider_scopes.get(logical_server_id),
                )
            )
    else:
        for logical_server_id, _runtime_name in logical_rows:
            item_adapter, snapshot = _runtime_snapshot(logical_server_id)
            if snapshot is not None:
                results.append(
                    _import_runtime_snapshot(
                        logical_server_id,
                        snapshot,
                        adapter=item_adapter,
                        probe_reason="background_observation",
                        probe_lane="background",
                        provider_scope=provider_scopes.get(logical_server_id),
                    )
                )
            else:
                results.append(observe_active_member(logical_server_id, update_state=True))
    return {
        "observed": len(results),
        "mapped": sum(1 for result in results if result.get("ok")),
        "results": results,
    }


def observe_active_paths() -> dict[str, Any]:
    """Refresh only the effective member path for each active logical server.

    This is the short (about one minute) observation lane.  The existing
    ``probe_members`` scheduler remains responsible for the bounded rotating
    all-member sweep.
    """
    # The short lane follows the current routing target only.  The rotating
    # member scheduler remains the owner of broader inventory coverage.
    with db_session() as connection:
        row = connection.execute(
            """
            SELECT CASE
                WHEN server_mode = 'fixed' THEN COALESCE(applied_fixed_server_id, desired_fixed_server_id)
                ELSE active_auto_server_id
            END AS logical_server_id
            FROM routing_global_state
            WHERE id = 1
            """
        ).fetchone()
        current_id = str(row["logical_server_id"] or "").strip() if row else ""
        logical_ids = []
        if current_id:
            valid = connection.execute(
                """
                SELECT 1 FROM logical_server_members m
                JOIN servers s ON s.server_id = m.logical_server_id
                WHERE m.logical_server_id = ? AND m.is_active = 1 AND s.inventory_state = 'active'
                LIMIT 1
                """,
                (current_id,),
            ).fetchone()
            if valid:
                logical_ids = [current_id]
    adapter, operations, capabilities = _runtime_context()
    results: list[dict[str, Any]] = []
    if not _runtime_group_state_available(operations, capabilities):
        return {"observed": 0, "mapped": 0, "results": [], "skipped": "runtime_group_state_unsupported"}
    for logical_server_id in logical_ids:
        with db_session() as connection:
            runtime_name = _logical_runtime_name(connection, logical_server_id)
            provider_scope = _provider_probe_scopes(connection, [logical_server_id]).get(logical_server_id)
        try:
            snapshot = operations.get_active_member_state(runtime_name) if callable(getattr(operations, "get_active_member_state", None)) else operations.get_logical_group_state(runtime_name)
        except Exception as exc:
            snapshot = _runtime_failure_snapshot(
                runtime_name,
                error_code="RUNTIME_ACTIVE_OBSERVATION_FAILED",
                error_message=str(exc),
            )
        results.append(
            _import_runtime_snapshot(
                logical_server_id,
                snapshot if isinstance(snapshot, dict) else {},
                adapter=adapter,
                probe_reason="active_observation",
                probe_lane="active",
                effective_only=True,
                provider_scope=provider_scope,
            )
        )
    return {
        "observed": len(results),
        "mapped": sum(1 for result in results if result.get("ok")),
        "results": results,
    }


def check_logical_server_delay(
    logical_server_id: str,
    *,
    test_url: str = "https://www.gstatic.com/generate_204",
    timeout_ms: int = 10000,
    probe_reason: str = "logical_ping",
    probe_lane: str = "manual",
    persist_observation: bool = True,
    expected_selection_revision: int | None = None,
    _direct_fallback_only: bool = False,
    _bound_runtime: tuple[dict[str, Any], Any, tuple[str, str, str]] | None = None,
) -> dict[str, Any]:
    topology = get_logical_topology(logical_server_id)
    if topology is None:
        return {"ok": False, "logical_server_id": logical_server_id, "error_code": "LOGICAL_SERVER_NOT_FOUND"}
    if _direct_fallback_only:
        return {"ok": False, "error_code": "VPN_AUTO_SELECTION_TOPOLOGY_CHANGED"}
    active_members = [member for member in topology["members"] if member["is_active"]]
    if _bound_runtime is None:
        adapter, operations, capabilities = _runtime_context()
    else:
        adapter, operations, _ = _bound_runtime
        capabilities = _runtime_capabilities(adapter)
    with db_session() as connection:
        logical_runtime_name = _logical_runtime_name(connection, logical_server_id)
        provider_scope = _provider_probe_scopes(connection, [logical_server_id]).get(logical_server_id)
    if _native_health_available(operations, capabilities):
        provider_started_at = None
        try:
            if len(active_members) > 1 and _runtime_group_probe_available(operations, capabilities):
                provider_started_at = _utc_timestamp()
                snapshot = operations.probe_logical_group(
                    logical_runtime_name,
                    test_url=test_url,
                    timeout_ms=timeout_ms,
                )
            elif _runtime_member_probe_available(operations, capabilities):
                observation = observe_active_member(logical_server_id, update_state=False, _bound_runtime=_bound_runtime)
                if not observation.get("ok"):
                    return {
                        "ok": False,
                        "logical_server_id": logical_server_id,
                        "status": "failed",
                        "latency_ms": None,
                        "member_id": None,
                        "member_runtime_name": None,
                        "error_code": observation.get("error_code"),
                        "error_message": observation.get("error_message"),
                        "observation": observation,
                    }
                provider_started_at = _utc_timestamp()
                member_runtime_name = str(observation["member_runtime_name"])
                verification_started_at = (
                    datetime.now(timezone.utc)
                    if len(active_members) == 1 and _PROVIDER_VERIFICATION_DELAYS.get() is not None else None
                )
                snapshot = operations.probe_logical_member(
                    logical_runtime_name,
                    member_runtime_name,
                    test_url=test_url,
                    timeout_ms=timeout_ms,
                )
                if verification_started_at is not None:
                    _record_provider_verification_snapshot(
                        logical_server_id, logical_runtime_name, member_runtime_name, snapshot, verification_started_at,
                    )
            else:
                snapshot = operations.get_logical_group_state(logical_runtime_name)
        except Exception as exc:
            snapshot = _runtime_failure_snapshot(
                logical_runtime_name,
                error_code=_probe_error_code(exc, "RUNTIME_LOGICAL_PROBE"),
                error_message=str(exc),
            )
        if persist_observation:
            imported = _import_runtime_snapshot(
                logical_server_id, snapshot, adapter=adapter,
                probe_reason=probe_reason, probe_lane=probe_lane,
                record_probe_outcome=True,
                expected_selection_revision=expected_selection_revision,
                provider_scope=provider_scope, provider_started_at=provider_started_at,
            )
            refreshed = _get_operational_topology(logical_server_id)
            effective = next(
                (member for member in (refreshed or {}).get("members", [])
                 if member.get("member_id") == imported.get("member_id") and member.get("is_active")),
                None,
            )
        else:
            effective_runtime = str(snapshot.get("effective_member_runtime_identity") or "")
            effective = next(
                (member for member in active_members if str(member.get("runtime_name") or "") == effective_runtime),
                None,
            )
            imported = {
                "member_id": effective.get("member_id") if effective else None,
                "member_runtime_name": effective_runtime or None,
            }
        effective_status = next(
            (str(item.get("status") or "unknown") for item in snapshot.get("members", [])
             if str(item.get("runtime_identity") or "") == str(snapshot.get("effective_member_runtime_identity") or "")),
            "unknown",
        )
        sampled_effective = next(
            (item for item in snapshot.get("members", [])
             if str(item.get("runtime_identity") or "") == str(snapshot.get("effective_member_runtime_identity") or "")),
            {},
        )
        ok = bool(
            snapshot.get("ok")
            and effective
            and (effective.get("fresh") and effective.get("status") == "healthy" if persist_observation else effective_status == "healthy")
        )
        # A deferred write must describe the new sample. The previous database
        # row can carry a different error, including on the first failed read.
        error_sample = (effective or {}) if persist_observation else sampled_effective
        return {
            "ok": ok,
            "logical_server_id": logical_server_id,
            "status": "success" if ok else "failed",
            "latency_ms": (effective.get("latency_ms") if persist_observation and effective else sampled_effective.get("latency_ms")) if ok else None,
            "member_id": imported.get("member_id"),
            "member_runtime_name": imported.get("member_runtime_name"),
            "error_code": None if ok else snapshot.get("error_code") or error_sample.get("error_code") or "RUNTIME_LOGICAL_PROBE_FAILED",
            "error_message": None if ok else snapshot.get("error_message") or error_sample.get("error_message"),
            "observation": imported,
            "group_delay": None,
            "probe_backend": "runtime_native",
            "runtime_adapter_id": adapter.get("adapter_id"),
            "pending_observation": {
                "kind": "runtime_snapshot", "snapshot": snapshot,
                **({"provider_scope": provider_scope, "provider_started_at": provider_started_at}
                   if provider_scope is not None else {}),
            } if not persist_observation else None,
        }
    if not callable(getattr(operations, "check_delay", None)):
        return {
            "ok": False,
            "logical_server_id": logical_server_id,
            "status": "failed",
            "latency_ms": None,
            "member_id": None,
            "member_runtime_name": None,
            "error_code": "RUNTIME_LOCAL_PROBE_UNAVAILABLE",
            "error_message": "Active runtime adapter exposes neither native member health nor local delay probes.",
        }
    group_delay = None
    if len(active_members) > 1:
        group_delay = operations.check_delay(logical_runtime_name, test_url=test_url, timeout_ms=timeout_ms)
    observation = observe_active_member(logical_server_id, update_state=persist_observation, _bound_runtime=_bound_runtime)
    if not observation.get("ok"):
        return {
            "ok": False,
            "logical_server_id": logical_server_id,
            "status": "failed",
            "latency_ms": None,
            "member_id": None,
            "member_runtime_name": None,
            "error_code": observation.get("error_code"),
            "error_message": observation.get("error_message"),
            "observation": observation,
        }
    member_runtime_name = str(observation["member_runtime_name"])
    observed_at = observation.get("observed_at")
    if not persist_observation and observation["source"] == "single_member":
        observed_at = _utc_timestamp()
    result = operations.check_delay(member_runtime_name, test_url=test_url, timeout_ms=timeout_ms)
    typed_provider_sample = provider_scope is not None and _provider_fallback_sample_typed(result.ok, result.delay_ms)
    if typed_provider_sample and result.ok is True and len(active_members) == 1:
        _record_provider_verification_delay(logical_server_id, logical_runtime_name, member_runtime_name, result.delay_ms)
    status = "healthy" if result.ok else "failed"
    evidence = {
        "provider_role": PROVIDER_ROLE_VPN_DATAPLANE,
        "adapter_id": adapter.get("adapter_id"),
        "evidence_source": "local_fallback",
        "probe_reason": probe_reason,
        "probe_lane": probe_lane,
        "runtime_name": member_runtime_name,
        "logical_runtime_name": observation.get("runtime_name"),
    }
    if group_delay is not None:
        evidence["group_delay"] = group_delay.to_dict()
    extra = {}
    if persist_observation:
        with db_session() as connection:
            if provider_scope is not None:
                connection.execute("BEGIN IMMEDIATE")
            current_scope = _provider_probe_scopes(connection, [logical_server_id]).get(logical_server_id)
            if not _provider_observation_matches(provider_scope, current_scope):
                return {"ok": False, "logical_server_id": logical_server_id, "status": "unknown",
                        "latency_ms": None, "error_code": "VPN_AUTO_SELECTION_STALE_STATE"}
            _persist_member_health(
                connection,
                logical_server_id=logical_server_id,
                member_id=str(observation["member_id"]),
                provider_scope=current_scope,
                provider_witness=_provider_fallback_witness(provider_scope, current_scope, typed=typed_provider_sample),
                status=status,
                latency_ms=result.delay_ms,
                error_code=result.error_code,
                error_message=result.error_message,
                evidence=evidence,
                checked_at=_utc_timestamp(),
            )
            if result.ok:
                connection.execute(
                    "UPDATE logical_server_topology SET active_member_id = ?, updated_at = CURRENT_TIMESTAMP WHERE logical_server_id = ?",
                    (str(observation["member_id"]), logical_server_id),
                )
    else:
        extra["pending_observation"] = {
            "kind": "member_health",
            **({"provider_scope": provider_scope, "provider_fallback_typed": typed_provider_sample}
               if provider_scope is not None else {}),
            "baseline_member_id": topology["active_member_id"],
            "member_id": observation["member_id"],
            "member_runtime_name": member_runtime_name,
            "status": status,
            "latency_ms": result.delay_ms,
            "error_code": result.error_code,
            "error_message": result.error_message,
            "evidence": evidence,
            "checked_at": _utc_timestamp(),
            "effective_observation": {
                "source": observation["source"],
                "observed_at": observed_at,
                "runtime_adapter_id": observation.get("runtime_adapter_id"),
            },
        }
    return {
        **extra,
        "ok": result.ok,
        "logical_server_id": logical_server_id,
        "status": "success" if result.ok else "failed",
        "latency_ms": result.delay_ms,
        "member_id": str(observation["member_id"]),
        "member_runtime_name": member_runtime_name,
        "error_code": result.error_code,
        "error_message": result.error_message,
        "observation": observation,
        "group_delay": group_delay.to_dict() if group_delay is not None else None,
        "probe_backend": "local_fallback",
        "runtime_adapter_id": adapter.get("adapter_id"),
    }


def _bound_native_bulk_delays(
    logical_ids: list[str], *, operations: Any, runtime_owner: tuple[str, str, str], revision: int,
    test_url: str, timeout_ms: int, probe_reason: str, probe_lane: str,
) -> list[dict[str, Any]]:
    def unavailable(logical_id: str) -> dict[str, Any]:
        return {
            "logical_server_id": logical_id, "ok": False, "status": "unknown", "checked_at": None,
            "error_code": "RUNTIME_LOGICAL_PROBE_FAILED", "probe_backend": "runtime_native",
            "runtime_adapter_id": runtime_owner[0], "pending_observation": {"kind": _NATIVE_AUTO_BULK},
        }

    results = {logical_id: unavailable(logical_id) for logical_id in logical_ids}
    if not results or not runtime_owner[2]:
        return list(results.values())
    from fwrouter_api.services.vpn_auto_selection_state import read_selection_revision

    try:
        with db_session() as connection:
            connection.execute("BEGIN")
            if read_selection_revision(connection) != revision:
                return list(results.values())
            owners = _native_bulk_owners(connection, logical_ids)
            provider_scopes = _provider_probe_scopes(connection, list(owners))
            direct_ids = _active_direct_target_ids(connection, logical_ids)
    except ValueError:
        return list(results.values())
    for item in direct_ids:
        results[item]["direct_fallback"] = True
    if not owners:
        return list(results.values())
    provider_started_at = _utc_timestamp()
    try:
        snapshots = operations.probe_logical_groups(
            [owners[item][0] for item in logical_ids if item in owners], test_url=test_url, timeout_ms=timeout_ms,
        )
    except Exception:
        # A failed batch transport witnesses no individual group's state.
        return list(results.values())

    by_target: dict[str, list[dict[str, Any]]] = {}
    for snapshot in snapshots if isinstance(snapshots, list) else []:
        target = snapshot.get("logical_runtime_target") if isinstance(snapshot, dict) else None
        if isinstance(target, str):
            by_target.setdefault(target, []).append(snapshot)
    now = datetime.now(timezone.utc)
    for logical_id, owner in owners.items():
        target, roster, _ = owner
        matches = by_target.get(target, [])
        if len(matches) != 1:
            continue
        snapshot = matches[0]
        group_stamp = snapshot.get("checked_at")
        group_time = _native_bulk_timestamp(snapshot.get("observed_at") if group_stamp is None else group_stamp, now=now)
        members = snapshot.get("members")
        if (
            not group_time or not _native_bulk_fresh(group_time, now) or not isinstance(members, list)
            or type(snapshot.get("ok")) is not bool or not _native_probe_error_fields_valid(snapshot)
            or snapshot.get("probe_outcome") not in (None, "success", "timeout")
        ):
            continue

        by_name = {name: member_id for member_id, name, _ in roster}
        effective_name = snapshot.get("effective_member_runtime_identity")
        observed: dict[str, dict[str, Any]] = {}
        for member in members:
            name = member.get("runtime_identity") if isinstance(member, dict) else None
            if not isinstance(name, str) or name not in by_name or name in observed:
                break
            sample_time = _native_bulk_timestamp(member.get("checked_at"), now=now)
            status = member.get("status")
            latency = member.get("latency_ms")
            if (
                status not in ("healthy", "failed", "unknown", "stale", "unsupported")
                or not _native_probe_error_fields_valid(member)
                or ((status == "healthy" or latency is not None) and (type(latency) is not int or not 0 <= latency <= 65535))
                or (not sample_time and (member.get("checked_at") is not None or status in ("healthy", "failed")))
            ):
                break
            observed[name] = {
                "runtime_identity": name, "checked_at": sample_time, "status": status, "latency_ms": latency,
                "error_code": member.get("error_code"), "error_message": member.get("error_message"),
                **({"_provider_checked_at": member.get("checked_at")} if logical_id in provider_scopes else {}),
            }
        if len(observed) != len(members):
            continue
        effective = observed.get(effective_name) if isinstance(effective_name, str) else None
        timeout = (
            snapshot["ok"] is False and not members and effective_name in (None, "")
            and snapshot.get("error_code") == "RUNTIME_LOGICAL_GROUP_PROBE_TIMEOUT"
            and snapshot.get("probe_outcome") in (None, "timeout")
        )
        if timeout:
            checked_at = group_time
        elif (
            snapshot["ok"] is True and snapshot.get("probe_outcome") in (None, "success")
            and effective and effective.get("status") in ("healthy", "failed")
        ):
            checked_at = effective["checked_at"]
        else:
            continue
        if not checked_at or not _native_bulk_fresh(checked_at, now):
            continue
        ok = not timeout and effective["status"] == "healthy"
        latency = effective.get("latency_ms") if ok else None
        results[logical_id] = {
            **results[logical_id], "ok": ok, "status": "success" if ok else "failed",
            "latency_ms": latency, "checked_at": checked_at,
            "member_id": by_name[effective_name] if effective else None, "member_runtime_name": effective_name,
            "error_code": None if ok else (
                snapshot.get("error_code") or (effective or {}).get("error_code") or "RUNTIME_LOGICAL_PROBE_FAILED"
            ),
            "error_message": None if ok else snapshot.get("error_message") or (effective or {}).get("error_message"),
            "pending_observation": {
                "kind": _NATIVE_AUTO_BULK,
                "snapshot": {
                    "ok": snapshot["ok"], "logical_runtime_target": target,
                    "effective_member_runtime_identity": effective_name, "checked_at": group_time,
                    "observed_at": group_time, "members": list(observed.values()),
                    "probe_outcome": _group_probe_outcome(snapshot),
                    "error_code": snapshot.get("error_code"), "error_message": snapshot.get("error_message"),
                },
                "owner": owner, "revision": revision, "checked_at": checked_at, "runtime": runtime_owner,
                "reason": probe_reason, "lane": probe_lane,
                **({"provider_scope": provider_scopes[logical_id], "provider_started_at": provider_started_at}
                   if logical_id in provider_scopes else {}),
            },
        }
    return list(results.values())


def check_logical_server_delays(
    logical_server_ids: list[str],
    *,
    test_url: str = "https://www.gstatic.com/generate_204",
    timeout_ms: int = 10000,
    probe_reason: str = "logical_ping",
    probe_lane: str = "manual",
    persist_observation: bool = True,
    expected_selection_revision: int | None = None,
    _bound_runtime: tuple[dict[str, Any], Any, tuple[str, str, str]] | None = None,
) -> list[dict[str, Any]] | None:
    ordered_ids = list(dict.fromkeys(str(item) for item in logical_server_ids if str(item).strip()))
    if _bound_runtime is None:
        adapter, operations, capabilities = _runtime_context()
    else:
        adapter, operations, runtime_owner = _bound_runtime
        capabilities = _runtime_capabilities(adapter)
    if not (
        _native_health_available(operations, capabilities)
        and RUNTIME_CAPABILITY_LOGICAL_GROUP_PROBE_MANY in capabilities
        and callable(getattr(operations, "probe_logical_groups", None))
    ):
        return None
    if _bound_runtime is not None and not persist_observation and probe_lane != "manual" and type(expected_selection_revision) is int:
        return _bound_native_bulk_delays(
            ordered_ids, operations=operations, runtime_owner=runtime_owner, revision=expected_selection_revision,
            test_url=test_url, timeout_ms=timeout_ms, probe_reason=probe_reason, probe_lane=probe_lane,
        )
    with db_session() as connection:
        if not ordered_ids:
            return []
        placeholders = ", ".join("?" for _ in ordered_ids)
        rows = connection.execute(
            f"SELECT logical_server_id FROM logical_server_topology WHERE logical_server_id IN ({placeholders})",
            tuple(ordered_ids),
        ).fetchall()
        existing_ids = {str(row["logical_server_id"]) for row in rows}
        runtime_names = {
            logical_id: _logical_runtime_name(connection, logical_id)
            for logical_id in ordered_ids
            if logical_id in existing_ids
        }
        provider_scopes = _provider_probe_scopes(connection, ordered_ids)
    if len(runtime_names) != len(ordered_ids):
        return None
    provider_started_at = _utc_timestamp()
    try:
        snapshots = operations.probe_logical_groups(
            [runtime_names[logical_id] for logical_id in ordered_ids],
            test_url=test_url,
            timeout_ms=timeout_ms,
        )
    except Exception as exc:
        snapshots = [
            _runtime_failure_snapshot(
                runtime_names[logical_id],
                error_code=_probe_error_code(exc, "RUNTIME_LOGICAL_GROUP_PROBE"),
                error_message=str(exc),
            )
            for logical_id in ordered_ids
        ]
    snapshots_by_target = {
        str(snapshot.get("logical_runtime_target") or ""): snapshot
        for snapshot in snapshots
        if isinstance(snapshot, dict)
    }
    results: list[dict[str, Any]] = []
    for logical_id in ordered_ids:
        snapshot = snapshots_by_target.get(runtime_names[logical_id]) or {}
        if persist_observation:
            imported = _import_runtime_snapshot(
                logical_id,
                snapshot,
                adapter=adapter,
                probe_reason=probe_reason,
                probe_lane=probe_lane,
                record_probe_outcome=True,
                expected_selection_revision=expected_selection_revision,
                provider_scope=provider_scopes.get(logical_id), provider_started_at=provider_started_at,
            )
            refreshed = _get_operational_topology(logical_id)
            current_members = (refreshed or {}).get("members", [])
        else:
            # Use the fresh native snapshot for health, but map its effective
            # identity against the current active SQLite topology. The batch
            # path must not require a persisted observation to prove that the
            # runtime's effective member is still an owned active member.
            current_members = (get_logical_topology(logical_id) or {}).get("members", [])
            effective_runtime = str(snapshot.get("effective_member_runtime_identity") or "")
            imported_member = next(
                (member for member in current_members
                 if member.get("runtime_name") == effective_runtime and member.get("is_active")),
                None,
            )
            imported = {
                "member_id": imported_member.get("member_id") if imported_member else None,
                "member_runtime_name": effective_runtime or None,
            }
        effective = next(
            (
                member
                for member in current_members
                if member.get("member_id") == imported.get("member_id") and member.get("is_active")
            ),
            None,
        )
        ok = bool(
            snapshot.get("ok")
            and effective
            and (effective.get("fresh") and effective.get("status") == "healthy" if persist_observation else any(
                item.get("runtime_identity") == snapshot.get("effective_member_runtime_identity") and item.get("status") == "healthy"
                for item in snapshot.get("members", [])
            ))
        )
        sampled_effective = next(
            (item for item in snapshot.get("members", [])
             if item.get("runtime_identity") == snapshot.get("effective_member_runtime_identity")),
            {},
        )
        results.append(
            {
                "ok": ok,
                "logical_server_id": logical_id,
                "status": "success" if ok else "failed",
                "latency_ms": (effective.get("latency_ms") if persist_observation and effective else sampled_effective.get("latency_ms")) if ok else None,
                "member_id": imported.get("member_id"),
                "member_runtime_name": imported.get("member_runtime_name"),
                "error_code": None if ok else snapshot.get("error_code") or (effective or {}).get("error_code") or "RUNTIME_LOGICAL_PROBE_FAILED",
                "error_message": None if ok else snapshot.get("error_message") or (effective or {}).get("error_message"),
                "observation": imported,
                "group_delay": None,
                "probe_backend": "runtime_native",
                "runtime_adapter_id": adapter.get("adapter_id"),
                "pending_observation": {
                    "kind": "runtime_snapshot", "snapshot": snapshot,
                    **({"provider_scope": provider_scopes[logical_id], "provider_started_at": provider_started_at}
                       if logical_id in provider_scopes else {}),
                } if not persist_observation else None,
            }
        )
    return results


def check_member_delay(
    logical_server_id: str,
    member_id: str,
    *,
    timeout_ms: int = 10000,
    probe_reason: str = "member_ping",
    probe_lane: str = "manual",
) -> dict[str, Any]:
    topology = get_logical_topology(logical_server_id)
    if topology is None:
        return {"ok": False, "error_code": "LOGICAL_SERVER_NOT_FOUND"}
    member = next((item for item in topology["members"] if item["member_id"] == member_id and item["is_active"]), None)
    if member is None:
        return {"ok": False, "error_code": "LOGICAL_MEMBER_NOT_FOUND"}
    adapter, operations, capabilities = _runtime_context()
    with db_session() as connection:
        logical_runtime_name = _logical_runtime_name(connection, logical_server_id)
        provider_scope = _provider_probe_scopes(connection, [logical_server_id]).get(logical_server_id)
    if _native_health_available(operations, capabilities):
        provider_started_at = None
        try:
            if _runtime_member_probe_available(operations, capabilities):
                provider_started_at = _utc_timestamp()
                snapshot = operations.probe_logical_member(
                    logical_runtime_name,
                    member["runtime_name"],
                    timeout_ms=timeout_ms,
                )
            elif _runtime_group_probe_available(operations, capabilities):
                provider_started_at = _utc_timestamp()
                snapshot = operations.probe_logical_group(
                    logical_runtime_name,
                    timeout_ms=timeout_ms,
                )
            else:
                snapshot = operations.get_logical_group_state(logical_runtime_name)
        except Exception as exc:
            snapshot = _runtime_failure_snapshot(
                logical_runtime_name,
                error_code=_probe_error_code(exc, "RUNTIME_LOGICAL_MEMBER_PROBE"),
                error_message=str(exc),
            )
        imported = _import_runtime_snapshot(
            logical_server_id,
            snapshot,
            adapter=adapter,
            probe_reason=probe_reason,
            probe_lane=probe_lane,
            update_active=True,
            provider_scope=provider_scope, provider_started_at=provider_started_at,
        )
        if provider_scope is not None and imported.get("error_code") == "VPN_AUTO_SELECTION_STALE_STATE":
            return {"ok": False, "logical_server_id": logical_server_id, "member_id": member_id,
                    "status": "unknown", "latency_ms": None, "error_code": "VPN_AUTO_SELECTION_STALE_STATE"}
        refreshed = _get_operational_topology(logical_server_id)
        current = next(
            (item for item in (refreshed or {}).get("members", []) if item.get("member_id") == member_id),
            None,
        )
        ok = bool(
            snapshot.get("ok")
            and current
            and current.get("fresh")
            and current.get("status") == "healthy"
        )
        return {
            "ok": ok,
            "logical_server_id": logical_server_id,
            "member_id": member_id,
            "status": "healthy" if ok else str((current or {}).get("status") or "unknown"),
            "latency_ms": current.get("latency_ms") if ok and current else None,
            "error_code": None if ok else snapshot.get("error_code") or (current or {}).get("error_code"),
            "error_message": None if ok else snapshot.get("error_message") or (current or {}).get("error_message"),
            "probe_backend": "runtime_native",
            "runtime_adapter_id": adapter.get("adapter_id"),
        }
    if not callable(getattr(operations, "check_delay", None)):
        return {"ok": False, "error_code": "RUNTIME_LOCAL_PROBE_UNAVAILABLE"}
    result = operations.check_delay(member["runtime_name"], timeout_ms=timeout_ms)
    status = "healthy" if result.ok else "failed"
    with db_session() as connection:
        if provider_scope is not None:
            connection.execute("BEGIN IMMEDIATE")
        current_scope = _provider_probe_scopes(connection, [logical_server_id]).get(logical_server_id)
        if not _provider_observation_matches(provider_scope, current_scope):
            return {"ok": False, "logical_server_id": logical_server_id, "member_id": member_id,
                    "status": "unknown", "latency_ms": None, "error_code": "VPN_AUTO_SELECTION_STALE_STATE"}
        _persist_member_health(
            connection,
            logical_server_id=logical_server_id,
            member_id=member_id,
            status=status,
            latency_ms=result.delay_ms,
            provider_scope=current_scope,
            provider_witness=_provider_fallback_witness(
                provider_scope, current_scope, typed=_provider_fallback_sample_typed(result.ok, result.delay_ms),
            ),
            error_code=result.error_code,
            error_message=result.error_message,
            evidence={
                "provider_role": PROVIDER_ROLE_VPN_DATAPLANE,
                "adapter_id": adapter.get("adapter_id"),
                "evidence_source": "local_fallback",
                "probe_reason": probe_reason,
                "probe_lane": probe_lane,
                "runtime_identity": member["runtime_name"],
            },
            checked_at=_utc_timestamp(),
        )
    return {"ok": result.ok, "logical_server_id": logical_server_id, "member_id": member_id, "status": status, "latency_ms": result.delay_ms, "error_code": result.error_code, "error_message": result.error_message, "probe_backend": "local_fallback", "runtime_adapter_id": adapter.get("adapter_id")}


def _rotate_probe_rows(rows: list[Any], cursor: tuple[str, str]) -> list[Any]:
    return [row for row in rows if (str(row["logical_server_id"]), str(row["member_id"])) > cursor] + [
        row for row in rows if (str(row["logical_server_id"]), str(row["member_id"])) <= cursor
    ]


def probe_members(*, budget: int = 12, timeout_ms: int = 5000, healthy_ttl_seconds: int = 1800, failed_ttl_seconds: int = 120) -> dict[str, Any]:
    safe_budget = max(1, min(int(budget), 20))
    observations = observe_effective_members()
    with db_session() as connection:
        rows = connection.execute(
            """
            SELECT m.logical_server_id, m.member_id, m.member_order,
                   t.active_member_id, h.status, h.checked_at
            FROM logical_server_members m
            JOIN logical_server_topology t ON t.logical_server_id = m.logical_server_id
            JOIN servers s ON s.server_id = m.logical_server_id
            LEFT JOIN logical_server_member_health h
              ON h.logical_server_id = m.logical_server_id AND h.member_id = m.member_id AND h.provider_role = ?
            WHERE m.is_active = 1
              AND s.inventory_state = 'active'
              AND (
                  h.checked_at IS NULL
                  OR (h.status = 'healthy' AND h.checked_at <= datetime('now', ?))
                  OR (h.status != 'healthy' AND h.checked_at <= datetime('now', ?))
              )
            ORDER BY m.logical_server_id, m.member_order, m.member_id
            """,
            (PROVIDER_ROLE_VPN_DATAPLANE, f"-{max(1, int(healthy_ttl_seconds))} seconds", f"-{max(1, int(failed_ttl_seconds))} seconds"),
        ).fetchall()
        state = connection.execute(
            "SELECT cursor_logical_server_id, cursor_member_id FROM logical_server_probe_state WHERE id = 1"
        ).fetchone()
        cursor = (str(state["cursor_logical_server_id"] or ""), str(state["cursor_member_id"] or "")) if state else ("", "")
    active_rows = _rotate_probe_rows(
        [row for row in rows if row["active_member_id"] == row["member_id"]],
        cursor,
    )
    selected_rows = active_rows[: max(1, safe_budget // 3)]
    selected_keys = {
        (str(row["logical_server_id"]), str(row["member_id"])) for row in selected_rows
    }
    remaining = [
        row
        for row in rows
        if (str(row["logical_server_id"]), str(row["member_id"])) not in selected_keys
    ]
    categories = [
        _rotate_probe_rows([row for row in remaining if row["checked_at"] is None], cursor),
        _rotate_probe_rows([row for row in remaining if row["checked_at"] is not None and row["status"] != "healthy"], cursor),
        _rotate_probe_rows([row for row in remaining if row["checked_at"] is not None and row["status"] == "healthy"], cursor),
    ]
    while len(selected_rows) < safe_budget and any(categories):
        for category in categories:
            if category and len(selected_rows) < safe_budget:
                selected_rows.append(category.pop(0))
    selected = [
        (str(row["logical_server_id"]), str(row["member_id"])) for row in selected_rows
    ]
    adapter, operations, capabilities = _runtime_context()
    probe_backend = (
        "runtime_native"
        if _native_health_available(operations, capabilities)
        else "local_fallback"
    )
    if (
        probe_backend == "runtime_native"
        and RUNTIME_CAPABILITY_LOGICAL_GROUP_PROBE_MANY in capabilities
        and callable(getattr(operations, "probe_logical_groups", None))
    ):
        logical_ids = list(dict.fromkeys(logical_server_id for logical_server_id, _ in selected))
        with db_session() as connection:
            runtime_names = {
                logical_server_id: _logical_runtime_name(connection, logical_server_id)
                for logical_server_id in logical_ids
            }
            provider_scopes = _provider_probe_scopes(connection, logical_ids)
        provider_started_at = _utc_timestamp()
        try:
            snapshots = operations.probe_logical_groups(
                [runtime_names[logical_server_id] for logical_server_id in logical_ids],
                timeout_ms=timeout_ms,
            )
        except Exception as exc:
            snapshots = [
                _runtime_failure_snapshot(
                    runtime_names[logical_server_id],
                    error_code=_probe_error_code(exc, "RUNTIME_LOGICAL_GROUP_PROBE"),
                    error_message=str(exc),
                )
                for logical_server_id in logical_ids
            ]
        snapshots_by_target = {
            str(snapshot.get("logical_runtime_target") or ""): snapshot
            for snapshot in snapshots
            if isinstance(snapshot, dict)
        }
        for logical_server_id in logical_ids:
            snapshot = snapshots_by_target.get(runtime_names[logical_server_id])
            if snapshot is not None:
                _import_runtime_snapshot(
                    logical_server_id,
                    snapshot,
                    adapter=adapter,
                    probe_reason="background_member_probe",
                    probe_lane="background",
                    record_probe_outcome=True, provider_scope=provider_scopes.get(logical_server_id),
                    provider_started_at=provider_started_at,
                )
        results = []
        for logical_server_id, member_id in selected:
            topology = _get_operational_topology(logical_server_id)
            snapshot = snapshots_by_target.get(runtime_names[logical_server_id]) or {}
            member = next(
                (item for item in (topology or {}).get("members", []) if item.get("member_id") == member_id),
                None,
            )
            results.append(
                {
                    "ok": bool(snapshot.get("ok") and member and member.get("fresh") and member.get("status") == "healthy"),
                    "logical_server_id": logical_server_id,
                    "member_id": member_id,
                    "status": str((member or {}).get("status") or "unknown"),
                    "latency_ms": (member or {}).get("latency_ms"),
                    "probe_backend": "runtime_native",
                    "runtime_adapter_id": adapter.get("adapter_id"),
                }
            )
    else:
        results = [
            check_member_delay(
                logical_server_id,
                member_id,
                timeout_ms=timeout_ms,
                probe_reason="background_member_probe",
                probe_lane="background",
            )
            for logical_server_id, member_id in selected
        ]
    if selected:
        with db_session() as connection:
            connection.execute(
                """
                INSERT INTO logical_server_probe_state (id, cursor_logical_server_id, cursor_member_id)
                VALUES (1, ?, ?)
                ON CONFLICT(id) DO UPDATE SET cursor_logical_server_id = excluded.cursor_logical_server_id,
                  cursor_member_id = excluded.cursor_member_id, updated_at = CURRENT_TIMESTAMP
                """,
                selected[-1],
            )
    return {
        "ok": all(item["ok"] for item in results),
        "budget": safe_budget,
        "probed": len(results),
        "probe_backend": probe_backend,
        "runtime_adapter_id": adapter.get("adapter_id"),
        "runtime_observations": observations,
        "results": results,
    }
