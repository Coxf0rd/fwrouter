"""Source-installed DNS readers. No runtime code loading or writable plugins."""
from __future__ import annotations

import json
import os
from datetime import UTC, datetime

from fwrouter_api.adapters.dns_events_contract import (
    MAX_BATCH_BYTES,
    MAX_BATCH_EVENTS,
    MAX_EVENT_BYTES,
    OBSERVATION_WINDOW_SECONDS,
    SCHEMA_VERSION,
    decode_dns_event_batch,
    decode_dns_events_json,
)
from observations import snapshot

from . import dnsmasq_journal

READERS = {"jsonl": lambda rows: rows, "dnsmasq_journal": dnsmasq_journal.events}


def _encode(body: dict) -> bytes:
    return json.dumps(body, separators=(",", ":"), allow_nan=False).encode()


def dns_payload() -> bytes:
    path = os.getenv("DNS_EVENTS_FILE")
    payload = {
        "dns_events_schema_version": SCHEMA_VERSION,
        "dns_events_source": "fw_metrics",
        "dns_events_epoch": os.getenv("DNS_EVENTS_EPOCH", "v1"),
        "dns_events": [],
        "source_complete": False,
        "status": "unavailable" if path else "unconfigured",
    }
    if not path:
        return _encode(payload)
    try:
        raw, sampled = snapshot(path)
        payload["sampled_at"] = sampled.isoformat()
        if not -15 <= (datetime.now(UTC) - sampled).total_seconds() <= OBSERVATION_WINDOW_SECONDS:
            payload["status"] = "stale"
            return _encode(payload)
        reader = READERS[os.getenv("DNS_EVENTS_FORMAT", "jsonl")]
        rows = []
        for line in raw.split(b"\n"):
            if not line:
                continue
            if len(line) > MAX_EVENT_BYTES or len(rows) >= MAX_BATCH_EVENTS:
                raise ValueError("Invalid input size")
            row = decode_dns_events_json(line)
            if row == {"status": "unavailable"}:
                return _encode(payload)
            rows.append(row)
        _, _, events = decode_dns_event_batch({**payload, "dns_events": reader(rows)})
        for event in events:
            del event["source"], event["source_epoch"]
        response = _encode({**payload, "dns_events": events, "source_complete": True, "status": "ok"})
        if len(response) <= MAX_BATCH_BYTES:
            return response
    except (OSError, ValueError, TypeError, KeyError, OverflowError):
        # A partial or malformed snapshot must never masquerade as an empty result.
        pass
    return _encode(payload)
