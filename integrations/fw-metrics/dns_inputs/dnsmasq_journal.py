"""Convert journalctl JSON query records with explicit time-bound client leases."""
from __future__ import annotations

import hashlib
import ipaddress
import os
import re
from bisect import bisect_right
from datetime import UTC, datetime, timedelta

from fwrouter_api.adapters.dns_events_contract import (
    MAX_BATCH_EVENTS,
    MAX_EVENT_BYTES,
    decode_dns_events_json,
    normalize_timestamp,
)
from observations import snapshot

_QUERY = re.compile(r"(?:\d+ \S+ )?query\[[^\s\]]+\] (\S+) from (\S+)")
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _instant(text: str) -> datetime:
    return datetime.fromisoformat(normalize_timestamp(text))


def bindings(path: str) -> dict:
    raw, _ = snapshot(path)
    result = {}
    for index, line in enumerate(raw.splitlines()):
        if index >= MAX_BATCH_EVENTS or len(line) > MAX_EVENT_BYTES:
            raise ValueError("Invalid bindings size")
        row = decode_dns_events_json(line)
        start, end = _instant(row["start_at"]), _instant(row["end_at"])
        if start >= end or not isinstance(row["address"], str):
            raise ValueError("Invalid binding")
        address = ipaddress.ip_address(row["address"])
        result.setdefault(address, []).append((start, end, row["subject_id"]))
    for windows in result.values():
        windows.sort(key=lambda item: item[0])
        if any(a[1] > b[0] for a, b in zip(windows, windows[1:])):
            raise ValueError("Overlapping client bindings")
    return result


def lookup(mapping: dict, client: str, when: datetime) -> tuple:
    windows = mapping[ipaddress.ip_address(client)]
    index = bisect_right(windows, when, key=lambda item: item[0]) - 1
    if index < 0 or when >= windows[index][1]:
        raise KeyError("Missing client binding at observation time")
    return windows[index]


def events(rows: list[dict], *, mapping: dict | None = None, skip_unbound: bool = False) -> list[dict]:
    if mapping is None:
        mapping = bindings(os.environ["DNS_BINDINGS_FILE"])
    output = []
    for row in rows:
        match = _QUERY.fullmatch(row["MESSAGE"])
        cursor = row["__CURSOR"]
        micros = row["__REALTIME_TIMESTAMP"]
        if (row["_COMM"] != "dnsmasq" or not match or not isinstance(cursor, str) or not cursor
                or not isinstance(micros, str) or not micros.isdecimal()):
            raise ValueError("Invalid dnsmasq query record")
        domain, client = match.groups()
        when = _EPOCH + timedelta(microseconds=int(micros))
        try:
            subject = lookup(mapping, client, when)[2]
        except KeyError:
            if skip_unbound:
                continue
            raise
        output.append({
            "event_id": "journal:" + hashlib.sha256(cursor.encode()).hexdigest(),
            "observed_at": when.isoformat(),
            "subject_id": subject,
            "domain": domain,
            "queries": 1,
        })
    return output
