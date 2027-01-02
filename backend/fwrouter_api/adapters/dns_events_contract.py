"""Standalone DNS event adapter contract.

The contract carries query observations bound to a stable FWRouter subject.
It never infers domains from rules or IP counters and grants no routing authority.
"""
from __future__ import annotations

from datetime import UTC, datetime
import ipaddress
import json
import re
from typing import Any

SCHEMA_VERSION = 1
MAX_BATCH_EVENTS = 4096
OBSERVATION_WINDOW_SECONDS = 180
MAX_BATCH_BYTES = 2 * 1024 * 1024
MAX_COUNTER = 2**53 - 1
MAX_EVENT_BYTES = 16 * 1024
MAX_DOMAIN_LENGTH = 253
_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,159}")
_SUBJECT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,255}")
_LABEL = re.compile(r"[a-z0-9_-]{1,63}")


class DnsEventsAdapterError(ValueError):
    def __init__(self, message: str, *, code: str = "DNS_EVENTS_INVALID") -> None:
        super().__init__(message)
        self.code = code


def _object_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise DnsEventsAdapterError("Duplicate DNS event field.", code="DNS_EVENTS_DUPLICATE_FIELD")
        value[key] = item
    return value


def decode_dns_events_json(raw: bytes) -> dict[str, Any]:
    if len(raw) > MAX_BATCH_BYTES:
        raise DnsEventsAdapterError("DNS event batch exceeds size bound.", code="DNS_EVENTS_SIZE")
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=_object_pairs)
    except DnsEventsAdapterError:
        raise
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise DnsEventsAdapterError("Invalid DNS event JSON.", code="DNS_EVENTS_JSON") from exc
    if not isinstance(value, dict):
        raise DnsEventsAdapterError("DNS event payload must be an object.")
    return value


def normalize_timestamp(value: Any) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 64:
        raise DnsEventsAdapterError("DNS event timestamp is required.", code="DNS_EVENTS_TIMESTAMP")
    raw = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise DnsEventsAdapterError("DNS event timestamp is invalid.", code="DNS_EVENTS_TIMESTAMP") from exc
    if parsed.tzinfo is None:
        raise DnsEventsAdapterError("DNS event timestamp needs a timezone.", code="DNS_EVENTS_TIMESTAMP")
    try:
        return parsed.astimezone(UTC).isoformat()
    except OverflowError as exc:
        raise DnsEventsAdapterError("Invalid DNS event time.", code="DNS_EVENTS_TIMESTAMP") from exc


def normalize_domain(value: Any) -> str:
    if not isinstance(value, str):
        raise DnsEventsAdapterError("DNS event domain is required.", code="DNS_EVENTS_DOMAIN")
    if len(value) > MAX_DOMAIN_LENGTH + 1 or value != value.strip():
        raise DnsEventsAdapterError("Invalid domain length or whitespace.", code="DNS_EVENTS_DOMAIN")
    raw = value.removesuffix(".").lower()
    if not raw or len(raw) > MAX_DOMAIN_LENGTH:
        raise DnsEventsAdapterError("DNS event domain is invalid.", code="DNS_EVENTS_DOMAIN")
    try:
        ascii_domain = raw.encode("idna").decode("ascii")
    except UnicodeError as exc:
        raise DnsEventsAdapterError("DNS event domain is invalid.", code="DNS_EVENTS_DOMAIN") from exc
    try:
        ipaddress.ip_address(ascii_domain)
    except ValueError:
        pass
    else:
        raise DnsEventsAdapterError("DNS event domain must be a name.", code="DNS_EVENTS_DOMAIN")
    labels = ascii_domain.split(".")
    if len(ascii_domain) > MAX_DOMAIN_LENGTH or any(not _LABEL.fullmatch(label) or label.startswith("-") or label.endswith("-") for label in labels):
        raise DnsEventsAdapterError("DNS event domain is invalid.", code="DNS_EVENTS_DOMAIN")
    return ascii_domain


def normalize_dns_event(item: Any, *, source: str, source_epoch: str) -> dict[str, Any]:
    if not isinstance(item, dict):
        raise DnsEventsAdapterError("DNS event must be an object.")
    if item.keys() - {"event_id", "subject_id", "domain", "observed_at", "queries",
                      "traffic_bytes", "traffic_attribution", "route", "kind", "domain_attribution"}:
        raise DnsEventsAdapterError("Unexpected DNS event field.")
    event_id = item.get("event_id")
    subject_id = item.get("subject_id")
    if not isinstance(event_id, str) or not _TOKEN.fullmatch(event_id):
        raise DnsEventsAdapterError("DNS event ID is invalid.", code="DNS_EVENTS_ID")
    if not isinstance(subject_id, str) or not _SUBJECT.fullmatch(subject_id):
        raise DnsEventsAdapterError("DNS event subject ID is invalid.", code="DNS_EVENTS_SUBJECT")
    kind = item.get("kind", "query")
    if kind not in ("query", "flow"):
        raise DnsEventsAdapterError("Invalid domain observation kind.")
    queries = item.get("queries", 1)
    if type(queries) is not int or not (queries == 0 if kind == "flow" else 1 <= queries <= 1_000_000):
        raise DnsEventsAdapterError("DNS event counters are invalid.", code="DNS_EVENTS_COUNTER")
    traffic_bytes = item.get("traffic_bytes")
    if traffic_bytes is not None and (type(traffic_bytes) is not int or not 0 <= traffic_bytes <= MAX_COUNTER):
        raise DnsEventsAdapterError("DNS event counters are invalid.", code="DNS_EVENTS_COUNTER")
    if kind == "flow" and traffic_bytes is None:
        raise DnsEventsAdapterError("Flow observations require measured bytes.")
    attribution = item.get("traffic_attribution")
    if traffic_bytes is not None and attribution != "measured":
        raise DnsEventsAdapterError("DNS traffic bytes require measured attribution.", code="DNS_EVENTS_ATTRIBUTION")
    if traffic_bytes is None and attribution not in (None, "unavailable"):
        raise DnsEventsAdapterError("DNS traffic attribution is invalid.", code="DNS_EVENTS_ATTRIBUTION")
    # Traffic measurement and evidence of the destination are independent.
    # An unqualified flow (including historical sniffed SNI) cannot identify
    # a site. Only a source measuring bytes for a verified name can opt in.
    evidence = item.get("domain_attribution")
    if kind == "flow":
        if evidence not in (None, "verified", "unverified"):
            raise DnsEventsAdapterError("Invalid flow domain evidence.")
        domain = normalize_domain(item.get("domain")) if evidence == "verified" else None
    else:
        if evidence is not None:
            raise DnsEventsAdapterError("Flow evidence is invalid for DNS queries.")
        domain = normalize_domain(item.get("domain"))
    route = item.get("route")
    if route is not None and route not in ("direct", "vpn", "blocked"):
        raise DnsEventsAdapterError("DNS event route is invalid.", code="DNS_EVENTS_ROUTE")
    return {
        "event_id": event_id,
        "source": source,
        "source_epoch": source_epoch,
        "subject_id": subject_id,
        "domain": domain,
        "observed_at": normalize_timestamp(item.get("observed_at")),
        "queries": queries,
        **({"kind": "flow", "domain_attribution": "verified" if domain else "unverified"} if kind == "flow" else {}),
        "traffic_bytes": traffic_bytes,
        "traffic_attribution": "measured" if traffic_bytes is not None else "unavailable",
        **({"route": route} if route else {}),
    }


def decode_dns_event_batch(payload: Any) -> tuple[str, str, list[dict[str, Any]]]:
    if (not isinstance(payload, dict) or type(payload.get("dns_events_schema_version")) is not int
            or payload["dns_events_schema_version"] != SCHEMA_VERSION):
        raise DnsEventsAdapterError("Unsupported DNS event schema.", code="DNS_EVENTS_VERSION")
    source = payload.get("dns_events_source")
    epoch = payload.get("dns_events_epoch")
    events = payload.get("dns_events")
    if not isinstance(source, str) or not _TOKEN.fullmatch(source):
        raise DnsEventsAdapterError("DNS event source is invalid.", code="DNS_EVENTS_SOURCE")
    if not isinstance(epoch, str) or not _TOKEN.fullmatch(epoch):
        raise DnsEventsAdapterError("DNS event epoch is invalid.", code="DNS_EVENTS_EPOCH")
    if not isinstance(events, list) or len(events) > MAX_BATCH_EVENTS:
        raise DnsEventsAdapterError("DNS event batch is invalid.", code="DNS_EVENTS_BATCH")
    return source, epoch, [normalize_dns_event(item, source=source, source_epoch=epoch) for item in events]
