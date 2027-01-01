from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from fwrouter_api.adapters.external_services.counters import client_counter
from fwrouter_api.adapters.runtimes.base import RUNTIME_ID_XRAY
from fwrouter_api.adapters.scripts import DEFAULT_SCRIPT_RUNNER
from fwrouter_api.db.connection import db_session
from fwrouter_api.services.core_intent import read_core_intent_revision
from fwrouter_api.services.dataplane_nft_sets import _traffic_counter_suffix
from fwrouter_api.services.subject_taxonomy import (
    EXPLICIT_EXTERNAL_CLIENT_SUBJECT_TYPE,
    explicit_external_client_contract_for_subject,
    subject_needs_transparent_policy,
)
from fwrouter_api.services.subjects import list_subjects
from fwrouter_api.services.subject_policy import list_subjects_with_effective_state
from fwrouter_api.services.traffic import MAX_ACCOUNTING_SAMPLES


def _active_subjects(*, explicit_clients: bool = False) -> list[dict[str, Any]] | None:
    """Scan 500-row pages; reject an oversized or non-advancing inventory."""
    result = []
    cursor = ""
    while True:
        params = dict(is_active=True, include_deleted=False, limit=500, after_subject_id=cursor)
        if explicit_clients:
            page = list_subjects(subject_type=EXPLICIT_EXTERNAL_CLIENT_SUBJECT_TYPE, include_detail=False, **params)
        else:
            page = list_subjects_with_effective_state(**params)
        result.extend(page)
        if len(result) > MAX_ACCOUNTING_SAMPLES:
            return None
        if len(page) < 500:
            return result
        next_cursor = str(page[-1]["subject_id"])
        if next_cursor <= cursor:
            return None
        cursor = next_cursor


def _client_provider(subject: dict[str, Any]) -> str | None:
    stored_type = str(subject.get("stored_subject_type") or subject.get("subject_type") or "")
    kind = str(subject.get("implementation_kind") or "").strip().lower()
    contract = explicit_external_client_contract_for_subject(stored_type, kind)
    if contract is not None:
        return contract["provider"]
    # Old canonical rows were saved before implementation_kind was populated.
    # An explicit, unrecognized implementation must never inherit an ID prefix.
    return None


def active_client_counters() -> dict[str, dict[str, str]] | None:
    """Return all required client counters, or None for an incomplete inventory."""
    subjects = _active_subjects(explicit_clients=True)
    if subjects is None:
        return None
    expected: dict[str, dict[str, str]] = {}
    seen: set[str] = set()
    for subject in subjects:
        subject_id = str(subject.get("subject_id") or "")
        counter = client_counter(_client_provider(subject) or "")
        if not counter or not subject_id or subject_id in seen:
            return None
        seen.add(subject_id)
        expected[counter.key(subject_id)] = {
            "subject_id": subject_id, "path": counter.path, "source": counter.source,
        }
    return expected


def active_xray_subject_ids() -> set[str] | None:
    """Limit the native Xray reader to its own registered subjects."""
    subjects = _active_subjects(explicit_clients=True)
    if subjects is None:
        return None
    known: set[str] = set()
    for subject in subjects:
        if _client_provider(subject) != RUNTIME_ID_XRAY:
            continue
        subject_id = str(subject.get("subject_id") or "")
        if not subject_id or subject_id in known:
            return None
        known.add(subject_id)
    return known


def native_traffic_bindings(*, include_clients: bool = False) -> dict[str, Any]:
    with db_session() as connection:
        revision = read_core_intent_revision(connection)
    bindings = []
    keys_seen: dict[str, str] = {}
    subjects = _active_subjects()
    complete = subjects is not None
    for subject in subjects or []:
        subject_id = str(subject.get("subject_id") or "")
        subject_type = str(subject.get("subject_type") or "")
        if not subject_id or not subject_needs_transparent_policy(subject_type):
            continue
        scoped = subject.get("scoped_runtime")
        if not isinstance(scoped, dict):
            continue
        matcher = scoped.get("matcher")
        matcher = matcher if isinstance(matcher, dict) else scoped
        if not matcher.get("nft_expr") or not matcher.get("value"):
            continue
        slug = _traffic_counter_suffix(subject_id)
        if not slug:
            continue
        if len(bindings) + 4 > MAX_ACCOUNTING_SAMPLES:
            complete = False
            break
        for path in ("direct", "vpn"):
            for direction in ("rx", "tx"):
                key = f"nft:counter:cnt_{slug}_{path}_{direction}"
                if key in keys_seen and keys_seen[key] != subject_id:
                    complete = False
                keys_seen[key] = subject_id
                bindings.append({
                    "counter_key": key,
                    "subject_id": subject_id,
                    "path": path,
                    "direction": direction,
                })
    clients = active_client_counters() if include_clients else {}
    if (clients is None or keys_seen.keys() & clients.keys()
            or len(bindings) + len(clients) > MAX_ACCOUNTING_SAMPLES):
        complete = False
    with db_session() as connection:
        complete = complete and read_core_intent_revision(connection) == revision
    bindings.sort(key=lambda item: (item["counter_key"], item["subject_id"]))
    return {
        "schema_version": 1,
        "inventory_revision": int(revision or 0),
        "complete": complete,
        "sampled_at": datetime.now(timezone.utc).isoformat(),
        "accounting_scope": "fwrouter_policy_classified",
        "attribution_quality": "stable_subject_identity; not_physical_wan",
        "bindings": bindings,
        **({"client_counters": clients} if include_clients else {}),
    }


def native_xray_traffic(*, inventory_revision: int) -> dict[str, Any]:
    import json

    known = active_xray_subject_ids()
    empty = {
        "schema_version": 1,
        "collected_at": datetime.now(timezone.utc).isoformat(),
        "complete": False,
        "enabled": None,
        "inventory_revision": inventory_revision,
        "traffic_samples": [],
    }
    if known is None:
        return empty
    if not known:
        return {**empty, "complete": True, "enabled": False}
    counter = client_counter(RUNTIME_ID_XRAY)
    if counter is None or counter.script_id is None:
        return empty
    result = DEFAULT_SCRIPT_RUNNER.run(counter.script_id, timeout_seconds=15)
    if not result.ok:
        return empty
    try:
        payload = json.loads(result.stdout)
    except (TypeError, ValueError):
        return empty
    if (not isinstance(payload, dict) or type(payload.get("schema_version")) is not int
            or payload["schema_version"] != 1):
        return empty
    samples = payload.get("traffic_samples")
    if not isinstance(samples, list) or len(samples) > MAX_ACCOUNTING_SAMPLES:
        payload["complete"] = False
        samples = []
    sanitized = []
    seen_subjects: set[str] = set()
    for sample in samples:
        if (not isinstance(sample, dict) or not isinstance(sample.get("subject_id"), str)
                or sample["subject_id"] not in known):
            payload["complete"] = False
            continue
        rx_bytes = sample.get("rx_bytes")
        tx_bytes = sample.get("tx_bytes")
        if type(rx_bytes) is not int or type(tx_bytes) is not int or rx_bytes < 0 or tx_bytes < 0:
            payload["complete"] = False
            continue
        subject_id = sample["subject_id"]
        counter_epoch = sample.get("counter_epoch")
        if (sample.get("counter_key") != counter.key(subject_id) or sample.get("path") != counter.path
                or not isinstance(counter_epoch, str) or not counter_epoch or len(counter_epoch) > 256
                or subject_id in seen_subjects):
            payload["complete"] = False
            continue
        seen_subjects.add(subject_id)
        sanitized.append({
            "counter_key": counter.key(subject_id),
            "subject_id": subject_id,
            "path": counter.path,
            "rx_bytes": rx_bytes,
            "tx_bytes": tx_bytes,
            "metadata": {"source": counter.source, "counter_epoch": counter_epoch},
        })
    if known - seen_subjects:
        payload["complete"] = False
    return {
        "schema_version": 1,
        "collected_at": str(payload.get("collected_at") or datetime.now(timezone.utc).isoformat()),
        "complete": payload.get("complete") is True,
        "enabled": payload.get("enabled") is True,
        "inventory_revision": inventory_revision,
        "traffic_samples": sanitized,
    }
