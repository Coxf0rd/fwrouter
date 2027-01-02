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


def client_address(value: str):
    if not isinstance(value, str) or "%" in value:
        raise ValueError("Invalid client address")
    address = ipaddress.ip_address(value)
    return getattr(address, "ipv4_mapped", None) or address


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
        address = client_address(row["address"])
        if address.is_loopback or address.is_multicast or address.is_unspecified:
            raise ValueError("Non-client address")
        shared = row.get("shared", False)
        if type(shared) is not bool:
            raise ValueError("Invalid binding scope")
        # A shared resolver or NAT address identifies no individual client.
        subject = None if shared else row["subject_id"]
        if not shared and (not isinstance(subject, str) or not subject.strip()):
            raise ValueError("Invalid client binding")
        result.setdefault(address, []).append((start, end, subject))
    for address, windows in result.items():
        merged = []
        for start, end, subject in sorted(windows, key=lambda item: item[0]):
            if merged and merged[-1][1] > start:
                raise ValueError("Overlapping client bindings")
            if merged and merged[-1][1] == start and merged[-1][2] == subject:
                start = merged.pop()[0]  # contiguous renewal for the same client
            merged.append((start, end, subject))
        result[address] = merged
    return result


def lookup(mapping: dict, client: str, when: datetime) -> tuple:
    windows = mapping[client_address(client)]
    index = bisect_right(windows, when, key=lambda item: item[0]) - 1
    if index < 0 or when >= windows[index][1] or windows[index][2] is None:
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
