"""Private, bounded observations. DNS has no authority over traffic accounting."""
from __future__ import annotations

from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
from typing import Any

from fwrouter_api.adapters.dns_events_contract import (
    DnsEventsAdapterError, MAX_COUNTER, OBSERVATION_WINDOW_SECONDS, decode_dns_event_batch, normalize_dns_event, normalize_timestamp,
)
from fwrouter_api.core.config import get_settings
from fwrouter_api.db.connection import db_session, readonly_db_session_scope
from fwrouter_api.services.artifacts import atomic_write_text, decode_artifact_json, read_regular_artifact
from fwrouter_api.services.external_connections_registry import collection_identity, get_external_connection
from fwrouter_api.services.jsonl_io import jsonl_lease

MAX_STORE_BYTES = 16 * 1024 * 1024
MAX_WEEKS = 12
MAX_QUERY_LIMIT = 500
MAX_SAMPLE_AGE = OBSERVATION_WINDOW_SECONDS


class DnsSourceUnavailable(RuntimeError):
    """Missing, changed or stale observation source."""


def dns_event_path() -> Path:
    return get_settings().paths.state_dir / "dns" / "events.jsonl"


def dns_owner(connections: list[dict[str, Any]]) -> dict[str, Any] | None:
    sources = [item for item in connections if item.get("enabled") is True
               and item.get("connection_type") == "external_network_source"
               and (item.get("collector_config") or {}).get("dns_events_source") is True]
    return sources[0] if len(sources) == 1 else None


def _snapshot(path: Path, identity: str | None = None) -> tuple[dict, list[dict]]:
    # GET and dry runs never create directories or a lease. Writers publish by rename.
    try:
        if path.parent.is_symlink():
            raise ValueError("Invalid DNS directory")
        raw = read_regular_artifact(path, maximum_bytes=MAX_STORE_BYTES)
    except FileNotFoundError:
        return {}, []
    lines = raw.splitlines()
    if not lines:
        raise ValueError("Empty DNS store")
    header = decode_artifact_json(lines[0])
    if (not isinstance(header, dict) or header.get("version") != 1
            or not isinstance(header.get("identity"), str)
            or not all(isinstance(header.get(key), str) for key in ("first_sample", "sampled_at"))):
        raise ValueError("Invalid DNS header")
    if identity is not None and header["identity"] != identity:
        return {}, []
    rows = []
    for line in lines[1:]:
        row = decode_artifact_json(line)
        if not isinstance(row, dict):
            raise ValueError("Invalid DNS event store")
        source, epoch = row.pop("source", None), row.pop("source_epoch", None)
        if not isinstance(source, str) or not isinstance(epoch, str):
            raise ValueError("Invalid stored event identity")
        # Revalidate stored records too. Previously recorded SNI-only flows
        # retain measured bytes without republishing a guessed site name.
        try:
            rows.append(normalize_dns_event(row, source=source, source_epoch=epoch))
        except DnsEventsAdapterError as exc:
            raise ValueError("Invalid stored observation") from exc
    return header, rows


def _fresh(sampled_at: str, now: datetime) -> bool:
    return -15 <= (now - datetime.fromisoformat(sampled_at)).total_seconds() <= MAX_SAMPLE_AGE


def _line(item: dict) -> str:
    return json.dumps(item, separators=(",", ":"), sort_keys=True) + "\n"


def cleanup_dns_history(*, dry_run: bool, now: datetime | None = None) -> dict[str, Any]:
    """Expire observations even after polling has stopped. Never log client data."""
    target = dns_event_path()
    result = {"candidates_count": 0, "deleted_count": 0}
    try:
        if not target.exists():
            return result
        cutoff = (now or datetime.now(UTC)) - timedelta(weeks=MAX_WEEKS)
        with nullcontext() if dry_run else jsonl_lease(target):
            header, rows = _snapshot(target)
            kept = [row for row in rows if datetime.fromisoformat(row["observed_at"]) >= cutoff]
            result["candidates_count"] = len(rows) - len(kept)
            if not dry_run and len(rows) != len(kept):
                atomic_write_text(target, _line(header) + "".join(map(_line, kept)))
                result["deleted_count"] = result["candidates_count"]
    except (ValueError, KeyError, TypeError, OSError):
        return {**result, "error_code": "DNS_EVENTS_STORE"}
    return result


def ingest_dns_events(payload: dict, *, system: dict, expected_source: str,
                      dry_run: bool = True, now: datetime | None = None) -> dict[str, int]:
    if (not isinstance(payload, dict) or payload.get("source_complete") is not True
            or payload.get("status") != "ok"):
        raise DnsEventsAdapterError("Incomplete DNS source.", code="DNS_EVENTS_SOURCE_INCOMPLETE")
    source, epoch, events = decode_dns_event_batch(payload)
    identity = collection_identity(system)
    if source != expected_source or not identity or system.get("enabled") is not True:
        raise DnsEventsAdapterError("Unexpected DNS source.", code="DNS_EVENTS_SOURCE")
    current = (now or datetime.now(UTC)).astimezone(UTC)
    sampled = normalize_timestamp(payload.get("sampled_at"))
    if not _fresh(sampled, current):
        raise DnsEventsAdapterError("Stale DNS sample.", code="DNS_EVENTS_FRESHNESS")
    cutoff = current - timedelta(weeks=MAX_WEEKS)
    latest = min(current, datetime.fromisoformat(sampled)) + timedelta(seconds=15)
    target = dns_event_path()
    with nullcontext() if dry_run else jsonl_lease(target):
        header, previous = _snapshot(target, identity)
        if header and datetime.fromisoformat(sampled) < datetime.fromisoformat(header["sampled_at"]):
            raise DnsEventsAdapterError("Regressing DNS sample.", code="DNS_EVENTS_FRESHNESS")
        with readonly_db_session_scope(), db_session() as connection:
            subjects = {row[0] for row in connection.execute("SELECT subject_id FROM subjects WHERE is_deleted=0")}
        seen = {(row["source_epoch"], row["event_id"]): row for row in previous
                if row["subject_id"] in subjects and datetime.fromisoformat(row["observed_at"]) >= cutoff}
        accepted = 0
        for event in events:
            if event["subject_id"] not in subjects:
                raise DnsEventsAdapterError("Unknown DNS subject.", code="DNS_EVENTS_SUBJECT_UNKNOWN")
            if not cutoff <= datetime.fromisoformat(event["observed_at"]) <= latest:
                raise DnsEventsAdapterError("Invalid event time.", code="DNS_EVENTS_FRESHNESS")
            key = (epoch, event["event_id"])
            if key in seen:
                if seen[key] != event:
                    raise DnsEventsAdapterError("Conflicting DNS event.", code="DNS_EVENTS_CONFLICT")
                continue
            seen[key] = event
            accepted += 1
        if not dry_run and (accepted or sampled != header.get("sampled_at") or len(seen) != len(previous)):
            # Keep the newest observations under both bounds. Mark any lost coverage.
            # A backfilled event cannot establish continuous observation before
            # the first sample, or bridge an outage longer than the freshness window.
            meta = {"version": 1, "identity": identity, "sampled_at": sampled,
                    "first_sample": header.get("first_sample", sampled),
                    "clipped_at": header.get("clipped_at")}
            if header and not _fresh(header["sampled_at"], datetime.fromisoformat(sampled)):
                meta["clipped_at"] = sampled
            remaining = MAX_STORE_BYTES - 512
            lines = []
            for row in sorted(seen.values(), key=lambda e: (e["observed_at"], e["source_epoch"], e["event_id"]), reverse=True):
                line = _line(row)
                remaining -= len(line)  # ASCII JSON
                if remaining < 0:
                    meta["clipped_at"] = max(meta["clipped_at"] or "", row["observed_at"])
                    break
                lines.append(line)
            if collection_identity(get_external_connection(system["connection_id"])) != identity:
                raise DnsEventsAdapterError("DNS source changed.", code="DNS_EVENTS_SOURCE")
            atomic_write_text(target, _line(meta) + "".join(lines))
    return {"accepted": accepted, "skipped": len(events) - accepted}


def domain_report(*, system: dict, clients: dict[str, str], client_id: str | None,
                  weeks: int = 1, limit: int = 100, sort: str = "queries", direction: str = "desc",
                  client_names: dict[str, str] | None = None,
                  now: datetime | None = None) -> dict[str, Any]:
    fields = {"domain": "domain", "queries": "queries", "traffic_bytes": "trafficBytes",
              "last_seen_at": "lastSeenAt"}
    if client_id is None:
        fields["client"] = "clientId"
    if (type(limit) is not int or not 1 <= limit <= MAX_QUERY_LIMIT
            or type(weeks) is not int or not 1 <= weeks <= MAX_WEEKS
            or sort not in fields or direction not in ("asc", "desc")):
        raise DnsEventsAdapterError("Invalid DNS report parameters.")
    end = (now or datetime.now(UTC)).astimezone(UTC)
    start = end - timedelta(weeks=weeks)
    header, events = _snapshot(dns_event_path(), collection_identity(system) or "")
    if not header or not _fresh(header["sampled_at"], end):
        raise DnsSourceUnavailable()
    grouped: dict[tuple[str, str], dict] = {}
    for event in events:
        public_id = clients.get(event["subject_id"])
        if not public_id or (client_id is not None and public_id != client_id):
            continue
        if not start <= datetime.fromisoformat(event["observed_at"]) < end:
            continue
        domain = event["domain"]
        item = grouped.setdefault((public_id, domain or ""), {
            "domain": domain, "queries": 0, "lastSeenAt": "", "trafficBytes": 0,
            **({"clientId": public_id} if client_id is None else {}),
        })
        item["queries"] += event["queries"]
        item["lastSeenAt"] = max(item["lastSeenAt"], event["observed_at"])
        if event.get("kind") == "flow":
            item["_flow_bytes"] = item.get("_flow_bytes", 0) + event["traffic_bytes"]
        elif event["traffic_attribution"] != "measured":
            item.pop("trafficBytes", None)
        elif "trafficBytes" in item:
            item["trafficBytes"] += event["traffic_bytes"]
            if item["trafficBytes"] > MAX_COUNTER:
                item.pop("trafficBytes")
    items = [grouped[key] for key in sorted(grouped)]
    for item in items:
        # Flow observations are independent of DNS query counts. Never add
        # per-query attribution to flows that may represent the same bytes.
        if client_id is None and client_names is not None:
            item["clientName"] = client_names[item["clientId"]]
        if "_flow_bytes" in item:
            total = item.pop("_flow_bytes")
            item.pop("trafficBytes", None)
            if total <= MAX_COUNTER:
                item["trafficBytes"] = total
                item["trafficScope"] = "observed_flows" if item["domain"] else "unattributed_flows"
            elif not item["queries"]:
                raise DnsSourceUnavailable()
        if "trafficBytes" in item:
            item["trafficAttribution"] = "measured"
    field = fields[sort]

    def sort_key(item: dict) -> Any:
        if sort == "client" and "clientName" in item:
            return item["clientName"].casefold(), item["clientId"]
        return item[field]

    ranked = sorted((item for item in items if item.get(field) is not None),
                    key=sort_key, reverse=direction == "desc")
    ranked.extend(item for item in items if item.get(field) is None)
    coverage_start = max(header["first_sample"], header.get("clipped_at") or "")
    measured = sum("trafficBytes" in item for item in items)
    unattributed = any(item.get("trafficScope") == "unattributed_flows" for item in items)
    return {
        **({"clientId": client_id} if client_id is not None else {}),
        "period": {"weeks": weeks, "startAt": start.isoformat(), "endAt": end.isoformat()},
        "complete": len(items) <= limit,
        "dns": {"items": ranked[:limit], "truncated": len(items) > limit,
                "sampledAt": header["sampled_at"],
                "coverageLimited": datetime.fromisoformat(coverage_start) > start,
                "hasMeasuredTraffic": measured > 0,
                "hasObservedFlows": any("trafficScope" in item for item in items),
                "hasUnattributedFlows": unattributed,
                "trafficAttribution": "measured" if measured and not unattributed and measured == len(items) else "unavailable"},
    }
