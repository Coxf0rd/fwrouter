from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from fwrouter_api.adapters.scripts import DEFAULT_SCRIPT_RUNNER
from fwrouter_api.db.connection import db_session
from fwrouter_api.services.core_intent import read_core_intent_revision
from fwrouter_api.services.dataplane_nft_sets import _safe_set_suffix
from fwrouter_api.services.subject_taxonomy import subject_needs_transparent_policy
from fwrouter_api.services.subjects import list_subjects
from fwrouter_api.services.subject_policy import list_subjects_with_effective_state
from fwrouter_api.services.traffic import MAX_ACCOUNTING_SAMPLES


def _active_subjects(*, xray: bool = False) -> list[dict[str, Any]] | None:
    """Scan 500-row pages; reject an oversized or non-advancing inventory."""
    result = []
    cursor = ""
    while True:
        params = dict(is_active=True, include_deleted=False, limit=500, after_subject_id=cursor)
        if xray:
            page = list_subjects(subject_type="explicit_external_client", include_detail=False, **params)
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


def active_xray_subject_ids() -> set[str] | None:
    subjects = _active_subjects(xray=True)
    return None if subjects is None else {str(item["subject_id"]) for item in subjects}


def native_traffic_bindings() -> dict[str, Any]:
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
        slug = _safe_set_suffix(subject_id)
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
    }


def native_xray_traffic(*, inventory_revision: int) -> dict[str, Any]:
    # This fixed allowlisted reader only asks the already-running Xray API for
    # counters. It does not initialize, restart, or otherwise manage Xray.
    result = DEFAULT_SCRIPT_RUNNER.run("xray_traffic_collect", timeout_seconds=15)
    if not result.ok:
        return {
            "schema_version": 1,
            "collected_at": datetime.now(timezone.utc).isoformat(),
            "complete": False,
            "enabled": None,
            "inventory_revision": inventory_revision,
            "traffic_samples": [],
        }
    import json

    try:
        payload = json.loads(result.stdout)
    except (TypeError, ValueError):
        payload = None
    if not isinstance(payload, dict) or payload.get("schema_version") != 1:
        return {
            "schema_version": 1,
            "collected_at": datetime.now(timezone.utc).isoformat(),
            "complete": False,
            "enabled": None,
            "inventory_revision": inventory_revision,
            "traffic_samples": [],
        }
    known = active_xray_subject_ids()
    if known is None:
        known = set()
        payload["complete"] = False
    samples = payload.get("traffic_samples")
    if not isinstance(samples, list) or len(samples) > MAX_ACCOUNTING_SAMPLES:
        payload["complete"] = False
        samples = []
    sanitized = []
    seen_subjects: set[str] = set()
    for sample in samples:
        if not isinstance(sample, dict) or str(sample.get("subject_id") or "") not in known:
            payload["complete"] = False
            continue
        try:
            rx_bytes = int(sample.get("rx_bytes"))
            tx_bytes = int(sample.get("tx_bytes"))
        except (TypeError, ValueError):
            payload["complete"] = False
            continue
        if rx_bytes < 0 or tx_bytes < 0:
            payload["complete"] = False
            continue
        subject_id = str(sample["subject_id"])
        counter_epoch = str(sample.get("counter_epoch") or "")
        if (str(sample.get("counter_key") or "") != f"xray:subject:{subject_id}"
                or not counter_epoch or subject_id in seen_subjects):
            payload["complete"] = False
            continue
        seen_subjects.add(subject_id)
        sanitized.append({
            "counter_key": str(sample.get("counter_key") or ""),
            "subject_id": str(sample["subject_id"]),
            "path": "vpn",
            "rx_bytes": rx_bytes,
            "tx_bytes": tx_bytes,
            "metadata": {"source": "xray_api", "counter_epoch": counter_epoch},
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
