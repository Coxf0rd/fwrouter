
from __future__ import annotations
import json
import hashlib
import re
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from threading import RLock
from typing import Any
from urllib.parse import urlencode

from fwrouter_api.adapters.external_services.counters import (
    client_counter_scripts, initial_activity_kind, is_client_counter, named_counter_subject,
)
from fwrouter_api.adapters.external_services.roles import ROLE_OPERATIONS, connection_role
from fwrouter_api.adapters.runtimes.vpn import GLOBAL_COUNTER_DEFAULTS
from fwrouter_api.adapters.metrics import accounting_endpoint, read_metrics_response
from fwrouter_api.adapters.metrics_contract import decode_metrics_object, require_metrics_version

from fwrouter_api.adapters.scripts import DEFAULT_SCRIPT_RUNNER, ScriptRunnerError
from fwrouter_api.db.connection import db_session
from fwrouter_api.services.logs import write_operational_log, write_technical_log
from fwrouter_api.services.external_connections_registry import (
    _get_external_connection, collection_identity, get_external_connection,
)
from fwrouter_api.services.live_probe_cache import get_live_probe_cache, peek_live_probe_cache

TRAFFIC_PATHS = {"direct", "vpn", "blocked"}
TRAFFIC_HISTORY_RETENTION_MONTHS = 12
_MONTHLY_REFRESH_AFTER = 15
_MONTHLY_CACHE_TTL = 120.0
LOG_DEDUPLICATION_COOLDOWN_SECONDS = 86400
_TRAFFIC_ACCOUNTING_LOCK = RLock()
_EXTERNAL_ACCOUNTING_CAPABILITY = object()
MAX_ACCOUNTING_SAMPLES = 4096


class ExternalTrafficSourceUnavailable(RuntimeError):
    pass


class ExternalTrafficOwnerConflict(RuntimeError):
    pass


def _traffic_owner_identity(owner: dict[str, Any] | None) -> str:
    if not owner:
        return "native"
    encoded = json.dumps({"connection_id": owner.get("connection_id"),
                          "runtime_type": owner.get("runtime_type"),
                          "config": owner.get("collector_config")},
                         sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def get_external_traffic_accounting_owner() -> dict[str, Any] | None:
    """Return the single explicitly configured external accounting owner."""
    from fwrouter_api.services.external_connections_registry import list_external_connections

    owners = [
        item for item in list_external_connections(enabled_only=True)
        if item.get("connection_type") == "external_network_source"
        and item.get("integration_mode") == "http_poll"
        and item.get("refresh_mode") == "interval"
        and isinstance(item.get("collector_config"), dict)
        and item["collector_config"].get("accounting_source") is True
    ]
    if len(owners) > 1:
        raise ExternalTrafficOwnerConflict("Multiple external traffic accounting owners are configured.")
    return owners[0] if owners else None


def _collector_is_accounting_owner(collector: str, owner: dict[str, Any] | None) -> bool:
    return bool(owner) and collector == f"external_connection:{owner.get('connection_id')}"


def get_external_traffic_monthly(*, allow_stale: bool = True) -> dict[str, Any]:
    owner = get_external_traffic_accounting_owner()
    if not owner:
        raise ExternalTrafficSourceUnavailable("No external metrics source is configured.")
    identity = _traffic_owner_identity(owner)
    cache_key = "traffic.external_monthly." + identity
    def load() -> tuple[float, dict[str, Any]]:
        payload = _load_external_traffic_monthly(owner)
        return time.monotonic(), payload

    # Keep one bounded entry per owner. Force refresh after 15s without
    # discarding the last successful read when a refresh fails.
    cached = peek_live_probe_cache(cache_key)
    refresh = cached is not None and time.monotonic() - cached[0] >= _MONTHLY_REFRESH_AFTER
    try:
        _, result = get_live_probe_cache(
            cache_key, ttl_seconds=_MONTHLY_CACHE_TTL, loader=load, force_refresh=refresh,
        )
    except Exception as exc:
        if _traffic_owner_identity(get_external_traffic_accounting_owner()) != identity:
            raise ExternalTrafficSourceUnavailable("Metrics source selection changed.") from exc
        cached = peek_live_probe_cache(cache_key)
        if allow_stale and cached is not None:
            return {**cached[1], "source_state": "stale"}
        raise ExternalTrafficSourceUnavailable("Selected external metrics source is unavailable.") from exc
    if _traffic_owner_identity(get_external_traffic_accounting_owner()) != identity:
        raise ExternalTrafficSourceUnavailable("Metrics source selection changed.")
    return result


def _load_external_traffic_monthly(owner: dict[str, Any] | None = None) -> dict[str, Any]:
    owner = owner or get_external_traffic_accounting_owner()
    if not owner:
        raise ValueError("No external traffic source is configured.")
    config = owner.get("collector_config") if isinstance(owner.get("collector_config"), dict) else {}
    adapter, parsed, timeout = accounting_endpoint(str(owner.get("runtime_type") or ""), config)
    started = time.monotonic()
    rows: list[dict[str, Any]] = []
    identity = sampled = epoch = None
    coverage_started = period_timezone = None
    snapshot_id = None
    offset = 0
    total_bytes = 0
    row_keys: set[tuple[str, str]] = set()
    for _page in range(20):
        remaining = 5.0 - (time.monotonic() - started)
        if remaining <= 0:
            raise ValueError("Metrics source total time budget exceeded.")
        params = f"limit=500&offset={offset}"
        if snapshot_id:
            params += "&" + urlencode({"snapshot_id": snapshot_id})
        url = parsed._replace(path=adapter["monthly_path"], query=params).geturl()
        raw = read_metrics_response(
            url, timeout=min(timeout, remaining), limit=5 * 1024 * 1024 - total_bytes,
        )
        total_bytes += len(raw)
        if total_bytes > 5 * 1024 * 1024:
            raise ValueError("Metrics source response exceeds total size bound.")
        payload = decode_metrics_object(raw)
        require_metrics_version(payload)
        if (payload.get("source") != adapter["source"] or payload.get("period_timezone") != "UTC"
                or not isinstance(payload.get("traffic_monthly"), list)
                or len(payload["traffic_monthly"]) > 500):
            raise ValueError("Unsupported metrics monthly response.")
        if payload.get("source_complete") is not True or payload.get("status") != "ok":
            raise ValueError("Metrics source snapshot is incomplete.")
        current_identity = payload.get("accounting_epoch")
        current_sampled = payload.get("sampled_at")
        current_snapshot = payload.get("snapshot_id")
        if not current_identity or not current_sampled or not current_snapshot:
            raise ValueError("Metrics source snapshot metadata is missing.")
        try:
            when = datetime.fromisoformat(str(current_sampled).replace("Z", "+00:00"))
            if when.tzinfo is None:
                raise ValueError("Metrics timestamp lacks timezone.")
            age = (datetime.now(timezone.utc) - when).total_seconds()
            if age < -15 or age > max(120, int(config.get("interval_seconds") or 300) * 2):
                raise ValueError("Metrics source snapshot is stale or future-dated.")
        except (TypeError, ValueError) as exc:
            raise ValueError("Metrics source timestamp is invalid or stale.") from exc
        if identity is not None and (identity != current_identity or sampled != current_sampled or snapshot_id != current_snapshot):
            raise ValueError("Metrics pages belong to mixed snapshots.")
        current_coverage = payload.get("coverage_started_at")
        current_period_timezone = payload.get("period_timezone")
        if identity is not None and (coverage_started != current_coverage or period_timezone != current_period_timezone):
            raise ValueError("Metrics pages have inconsistent coverage metadata.")
        identity, sampled, epoch, snapshot_id = current_identity, current_sampled, current_identity, current_snapshot
        coverage_started, period_timezone = current_coverage, current_period_timezone
        page = payload["traffic_monthly"]
        for row in page:
            if not isinstance(row, dict) or not isinstance(row.get("subject_id"), str) or not row["subject_id"]:
                raise ValueError("Malformed metrics monthly row.")
            month = row.get("period_month")
            if not isinstance(month, str) or not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", month):
                raise ValueError("Malformed metrics monthly period.")
            row_key = (row["subject_id"], month)
            if row_key in row_keys:
                raise ValueError("Duplicate metrics monthly row.")
            row_keys.add(row_key)
            for key in ("direct_rx_bytes", "direct_tx_bytes", "vpn_rx_bytes", "vpn_tx_bytes", "blocked_rx_bytes", "blocked_tx_bytes", "total_direct_bytes", "total_vpn_bytes", "total_blocked_bytes"):
                value = row.get(key)
                if value is not None and (type(value) is not int or value < 0):
                    raise ValueError("Malformed metrics counter value.")
        rows.extend(page)
        if len(rows) > 10000:
            raise ValueError("Metrics source returned too many rows.")
        page_complete = payload.get("page_complete")
        next_offset = payload.get("next_offset")
        if type(page_complete) is not bool:
            raise ValueError("Metrics page completion flag is invalid.")
        if page_complete:
            if next_offset is not None:
                raise ValueError("Completed metrics page has a continuation cursor.")
            break
        if type(next_offset) is not int or next_offset != offset + len(page) or next_offset > 10000 or not page:
            raise ValueError("Malformed metrics pagination cursor.")
        offset = next_offset
    else:
        raise ValueError("Metrics source exceeded page bound.")
    if time.monotonic() - started > 5.0:
        raise ValueError("Metrics source total time budget exceeded.")
    payload["traffic_monthly"] = rows
    payload["accounting_epoch"] = epoch
    payload["source_state"] = "available"
    return payload


@dataclass(frozen=True)
class TrafficCounterSample:
    counter_key: str
    subject_id: str
    path: str
    rx_bytes: int
    tx_bytes: int
    metadata: dict[str, Any]


def _utc_timestamp() -> str:
    return datetime.now(timezone.utc).isoformat()


def _counter_subject_suffix(value: str) -> str:
    return "".join(
        character.lower() if character.isalnum() else "_"
        for character in value
    ).strip("_")


def _normalize_sample(payload: dict[str, Any]) -> tuple[TrafficCounterSample | None, dict[str, Any] | None]:
    counter_key = str(payload.get("counter_key") or "").strip()
    subject_id = str(payload.get("subject_id") or "").strip()
    path = str(payload.get("path") or "").strip().lower()

    is_nft_tx = False

    # Granular auto-mapping for named counters and specific keys
    if not subject_id or path not in TRAFFIC_PATHS:
        if counter_key.startswith("nft:counter:cnt_"):
            name = counter_key[len("nft:counter:cnt_"):]

            if name.endswith("_rx"):
                name = name[:-3]
            elif name.endswith("_tx"):
                is_nft_tx = True
                name = name[:-3]

            # Determine path from suffix
            if name.endswith("_direct"):
                path = "direct"
                name = name[:-len("_direct")]
            elif name.endswith("_vpn"):
                path = "vpn"
                name = name[:-len("_vpn")]
            elif name.endswith("_blocked"):
                path = "blocked"
                name = name[:-len("_blocked")]
            elif path not in TRAFFIC_PATHS:
                path = "direct"

            if not subject_id:
                subject_id = named_counter_subject(name)
        elif counter_key in GLOBAL_COUNTER_DEFAULTS:
            default_subject, default_path = GLOBAL_COUNTER_DEFAULTS[counter_key]
            subject_id = subject_id or default_subject
            if path not in TRAFFIC_PATHS:
                path = default_path

    if not counter_key:
        return None, {"code": "COUNTER_KEY_REQUIRED", "message": "counter_key is required."}
    if not subject_id:
        return None, {"code": "SUBJECT_ID_REQUIRED", "message": "subject_id is required."}
    if path not in TRAFFIC_PATHS:
        return None, {
            "code": "TRAFFIC_PATH_INVALID",
            "message": f"path must be one of: {', '.join(sorted(TRAFFIC_PATHS))}.",
        }

    try:
        rx_bytes = int(payload.get("rx_bytes") or 0)
        tx_bytes = int(payload.get("tx_bytes") or 0)
    except (TypeError, ValueError):
        return None, {
            "code": "TRAFFIC_BYTES_INVALID",
            "message": "rx_bytes and tx_bytes must be integers.",
        }

    if is_nft_tx:
        tx_bytes = rx_bytes
        rx_bytes = 0

    if rx_bytes < 0 or tx_bytes < 0:
        return None, {
            "code": "TRAFFIC_BYTES_NEGATIVE",
            "message": "rx_bytes and tx_bytes must be non-negative.",
        }

    metadata = payload.get("metadata")
    if metadata is None:
        metadata = {}
    elif not isinstance(metadata, dict):
        metadata = {"value": metadata}

    return (
        TrafficCounterSample(
            counter_key=counter_key,
            subject_id=subject_id,
            path=path,
            rx_bytes=rx_bytes,
            tx_bytes=tx_bytes,
            metadata=metadata,
        ),
        None,
    )


def _external_connection_id_from_collector(collector: str) -> str | None:
    normalized = str(collector or "").strip().lower()
    for prefix in ("external_connection:", "external_client:"):
        if normalized.startswith(prefix):
            candidate = normalized[len(prefix):].strip()
            return candidate or None
    return None


def _bind_external_connection_metadata(
    sample: TrafficCounterSample,
    *,
    collector: str,
    accounting_snapshot: bool = False,
) -> tuple[TrafficCounterSample | None, dict[str, Any] | None]:
    metadata = dict(sample.metadata)
    declared_id = str(metadata.get("connection_id") or "").strip().lower()
    collector_id = _external_connection_id_from_collector(collector)
    if declared_id and collector_id and declared_id != collector_id:
        return None, {
            "code": "EXTERNAL_CONNECTION_ID_MISMATCH",
            "message": "Collector and sample must reference the same connection.",
        }
    external_connection_id = collector_id or declared_id
    signal = str(metadata.get("watchdog_signal") or "").strip().lower()
    response_signal = signal in {"adapter_response", "external_vpn_module_response"}
    if not external_connection_id:
        if (response_signal or metadata.get("external_system_id") or metadata.get("connection_type")
                or str(collector).strip().lower() in {"external_connection:", "external_client:"}):
            return None, {
                "code": "EXTERNAL_CONNECTION_ID_REQUIRED",
                "message": "External samples require a registered connection_id.",
            }
        return sample, None

    system = get_external_connection(external_connection_id)
    if system is None:
        return None, {
            "code": "EXTERNAL_SYSTEM_NOT_REGISTERED",
            "message": "External connection is not registered.",
        }

    from fwrouter_api.services.runtime_adapters import runtime_role_for_replacement_target

    role = connection_role(system, runtime_role_for_replacement_target)
    operations = ROLE_OPERATIONS[role]
    required = "accounting_snapshot" if accounting_snapshot else "traffic_samples"
    if required not in operations or system.get("enabled") is False:
        return None, {
            "code": "EXTERNAL_SYSTEM_TRAFFIC_UNSUPPORTED",
            "message": "This external connection cannot supply these traffic samples.",
        }
    can_report_response = response_signal and "adapter_response" in operations and sample.path == "vpn"
    claims_native = not accounting_snapshot and (
        str(metadata.get("source") or "").strip().lower() == "nftables"
        or _is_client_stats_sample(sample)
        or sample.counter_key.startswith(("nft:", "fwrouter:"))
        or sample.counter_key in GLOBAL_COUNTER_DEFAULTS
    )
    if claims_native or (signal and not can_report_response):
        return None, {
            "code": "EXTERNAL_WATCHDOG_SIGNAL_UNSUPPORTED",
            "message": "The connection cannot claim this watchdog signal or native source.",
        }

    metadata["connection_id"] = str(system["connection_id"])
    metadata["external_system_id"] = str(system["connection_id"])
    metadata["external_display_system_id"] = str(system.get("system_id") or system["connection_id"])
    metadata["external_system_label"] = str(system.get("label") or system["connection_id"])
    metadata["connection_type"] = system["connection_type"]
    metadata["role"] = role
    metadata["external_runtime_type"] = str(system.get("runtime_type") or "")
    metadata["external_connection_location"] = str(system.get("location") or "")
    return (
        TrafficCounterSample(
            counter_key=sample.counter_key,
            subject_id=sample.subject_id,
            path=sample.path,
            rx_bytes=sample.rx_bytes,
            tx_bytes=sample.tx_bytes,
            metadata=metadata,
        ),
        None,
    )


def _resolve_counter_subject_aliases(
    samples: list[TrafficCounterSample],
    *,
    existing_subject_ids: set[str],
    connection: Any,
) -> list[TrafficCounterSample]:
    missing_samples = [
        sample
        for sample in samples
        if sample.subject_id not in existing_subject_ids
        and sample.counter_key.startswith("nft:counter:cnt_")
    ]
    if not missing_samples:
        return samples

    rows = connection.execute(
        """
        SELECT subject_id
        FROM subjects
        WHERE is_deleted = 0
        """
    ).fetchall()

    subject_by_suffix: dict[str, str | None] = {}
    for row in rows:
        subject_id = str(row["subject_id"])
        suffix = _counter_subject_suffix(subject_id)
        if suffix in subject_by_suffix and subject_by_suffix[suffix] != subject_id:
            subject_by_suffix[suffix] = None
        else:
            subject_by_suffix[suffix] = subject_id

    resolved_samples: list[TrafficCounterSample] = []
    for sample in samples:
        if (
            sample.subject_id in existing_subject_ids
            or not sample.counter_key.startswith("nft:counter:cnt_")
        ):
            resolved_samples.append(sample)
            continue

        resolved_subject_id = subject_by_suffix.get(_counter_subject_suffix(sample.subject_id))
        if resolved_subject_id is None:
            resolved_samples.append(sample)
            continue

        existing_subject_ids.add(resolved_subject_id)
        metadata = dict(sample.metadata)
        metadata.setdefault("resolved_from_subject_id", sample.subject_id)
        resolved_samples.append(
            TrafficCounterSample(
                counter_key=sample.counter_key,
                subject_id=resolved_subject_id,
                path=sample.path,
                rx_bytes=sample.rx_bytes,
                tx_bytes=sample.tx_bytes,
                metadata=metadata,
            )
        )

    return resolved_samples


def _is_stale_docker_named_counter(sample: TrafficCounterSample) -> bool:
    return (
        sample.counter_key.startswith("nft:counter:cnt_docker_")
        and sample.subject_id.startswith("docker:")
    )


def _is_stale_host_named_counter(sample: TrafficCounterSample) -> bool:
    return (
        sample.counter_key.startswith("nft:counter:cnt_host_")
        and sample.subject_id.startswith("host:")
    )


def _month_key(timestamp: datetime | None = None) -> str:
    current = timestamp or datetime.now(timezone.utc)
    return current.strftime("%Y-%m")


def _retention_cutoff_month(*, now: datetime | None = None) -> str:
    current = now or datetime.now(timezone.utc)
    month_index = current.year * 12 + current.month - 1
    keep_from_index = month_index - (TRAFFIC_HISTORY_RETENTION_MONTHS - 1)
    year = keep_from_index // 12
    month = keep_from_index % 12 + 1
    return f"{year:04d}-{month:02d}"


def _load_previous_snapshot(counter_key: str) -> dict[str, Any] | None:
    with db_session() as connection:
        row = connection.execute(
            """
            SELECT counter_key, subject_id, path, rx_bytes, tx_bytes, collected_at, metadata_json
            FROM traffic_counter_snapshots
            WHERE counter_key = ?
            """,
            (counter_key,),
        ).fetchone()

    if row is None:
        return None

    return {
        "counter_key": row["counter_key"],
        "subject_id": row["subject_id"],
        "path": row["path"],
        "rx_bytes": row["rx_bytes"],
        "tx_bytes": row["tx_bytes"],
        "collected_at": row["collected_at"],
        "metadata": json.loads(row["metadata_json"]) if row["metadata_json"] else {},
    }


def _subject_exists(subject_id: str) -> bool:
    with db_session() as connection:
        row = connection.execute(
            "SELECT 1 FROM subjects WHERE subject_id = ? AND is_deleted = 0",
            (subject_id,),
        ).fetchone()
    return row is not None


def _ensure_subject_for_traffic(subject_id: str) -> bool:
    if _subject_exists(subject_id):
        return True

    if not subject_id.startswith("fwrouter:"):
        return False

    component_name = subject_id.split(":", 1)[1] or "global"
    with db_session() as connection:
        connection.execute(
            """
            INSERT INTO subjects (
                subject_id,
                subject_type,
                subject_role,
                implementation_kind,
                stable_key,
                display_name,
                desired_mode,
                runtime_state,
                is_active,
                metadata_json
            )
            VALUES (
                ?,
                'fwrouter',
                'router_core',
                'fwrouter',
                ?,
                ?,
                'direct',
                'running',
                1,
                json(?)
            )
            ON CONFLICT(subject_id) DO UPDATE SET
                subject_role = 'router_core',
                implementation_kind = 'fwrouter',
                runtime_state = 'running',
                is_active = 1,
                is_deleted = 0,
                updated_at = CURRENT_TIMESTAMP
            """,
            (
                subject_id,
                subject_id,
                f"FWRouter {component_name}",
                json.dumps({"source": "traffic_accounting", "component_name": component_name}, ensure_ascii=False),
            ),
        )
        connection.execute(
            """
            INSERT INTO subject_fwrouter (
                subject_id,
                component_name,
                source_json
            )
            VALUES (?, ?, json(?))
            ON CONFLICT(subject_id) DO UPDATE SET
                component_name = excluded.component_name,
                source_json = excluded.source_json,
                updated_at = CURRENT_TIMESTAMP
            """,
            (
                subject_id,
                component_name,
                json.dumps({"source": "traffic_accounting"}, ensure_ascii=False),
            ),
        )
    return True


def _fingerprint_invalid_samples(invalid_samples: list[dict[str, Any]]) -> str:
    return json.dumps(
        sorted(
            {
                f'{item.get("counter_key","")}:{((item.get("error") or {}).get("code") or "")}'
                for item in invalid_samples
            }
        ),
        ensure_ascii=False,
    )


def _upsert_snapshot(
    sample: TrafficCounterSample,
    *,
    collected_at: str,
    metadata: dict[str, Any],
) -> None:
    with db_session() as connection:
        connection.execute(
            """
            INSERT INTO traffic_counter_snapshots (
                counter_key,
                subject_id,
                path,
                rx_bytes,
                tx_bytes,
                collected_at,
                metadata_json
            )
            VALUES (?, ?, ?, ?, ?, ?, json(?))
            ON CONFLICT(counter_key) DO UPDATE SET
                subject_id = excluded.subject_id,
                path = excluded.path,
                rx_bytes = excluded.rx_bytes,
                tx_bytes = excluded.tx_bytes,
                collected_at = excluded.collected_at,
                metadata_json = excluded.metadata_json
            """,
            (
                sample.counter_key,
                sample.subject_id,
                sample.path,
                sample.rx_bytes,
                sample.tx_bytes,
                collected_at,
                json.dumps(metadata, ensure_ascii=False, sort_keys=True),
            ),
        )


def _record_monthly_delta(
    *,
    subject_id: str,
    path: str,
    rx_delta: int,
    tx_delta: int,
    period_month: str,
) -> None:
    rx_column = f"{path}_rx_bytes"
    tx_column = f"{path}_tx_bytes"
    now_ts = _utc_timestamp()

    with db_session() as connection:
        connection.execute(
            f"""
            INSERT INTO traffic_monthly (
                subject_id,
                period_month,
                {rx_column},
                {tx_column},
                updated_at
            )
            VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(subject_id, period_month) DO UPDATE SET
                {rx_column} = {rx_column} + excluded.{rx_column},
                {tx_column} = {tx_column} + excluded.{tx_column},
                updated_at = CURRENT_TIMESTAMP
            """,
            (subject_id, period_month, rx_delta, tx_delta),
        )
        connection.execute(
            """
            UPDATE subjects
            SET
                last_traffic_at = ?,
                last_seen_at = ?,
                is_active = 1,
                inactive_since = NULL,
                updated_at = CURRENT_TIMESTAMP
            WHERE subject_id = ?
            """,
            (now_ts, now_ts, subject_id),
        )


def _delta_from_previous(
    sample: TrafficCounterSample,
    previous: dict[str, Any] | None,
) -> tuple[int, int, str]:
    if previous is None:
        return 0, 0, "seeded_baseline"

    current_epoch = sample.metadata.get("counter_epoch")
    previous_epoch = (previous.get("metadata") or {}).get("counter_epoch")
    if current_epoch is not None and previous_epoch is not None and str(current_epoch) != str(previous_epoch):
        return sample.rx_bytes, sample.tx_bytes, "counter_epoch_changed"

    prev_rx = int(previous["rx_bytes"])
    prev_tx = int(previous["tx_bytes"])

    if sample.rx_bytes >= prev_rx:
        rx_delta = sample.rx_bytes - prev_rx
        rx_reset = False
    else:
        rx_delta = sample.rx_bytes
        rx_reset = True

    if sample.tx_bytes >= prev_tx:
        tx_delta = sample.tx_bytes - prev_tx
        tx_reset = False
    else:
        tx_delta = sample.tx_bytes
        tx_reset = True

    if rx_reset or tx_reset:
        return rx_delta, tx_delta, "counter_reset"
    return rx_delta, tx_delta, "delta"


def _is_client_stats_sample(sample: TrafficCounterSample) -> bool:
    return is_client_counter(sample.counter_key, str(sample.metadata.get("source") or ""))


def get_traffic_accounting_state() -> dict[str, Any]:
    with db_session() as connection:
        snapshot_stats = connection.execute(
            """
            SELECT
                COUNT(*) AS snapshots_count,
                MAX(collected_at) AS last_collected_at
            FROM traffic_counter_snapshots
            """
        ).fetchone()
        monthly_stats = connection.execute(
            """
            SELECT
                COUNT(*) AS rows_count,
                COUNT(DISTINCT subject_id) AS subjects_count,
                MAX(updated_at) AS last_updated_at
            FROM traffic_monthly
            """
        ).fetchone()

    interval_hint_seconds = 60
    owner_conflict = False
    try:
        owner = get_external_traffic_accounting_owner()
    except ExternalTrafficOwnerConflict:
        owner = None
        owner_conflict = True
    last_collected_at = snapshot_stats["last_collected_at"]
    last_collected_age_seconds = None
    fresh = False
    authoritative = False
    freshness_timestamp = last_collected_at
    if owner:
        with db_session() as connection:
            accepted = connection.execute(
                "SELECT MAX(json_extract(metadata_json, '$.source_sampled_at')) FROM traffic_counter_snapshots "
                "WHERE json_extract(metadata_json, '$.accounting_owner_identity') = ?",
                (_traffic_owner_identity(owner),),
            ).fetchone()
        freshness_timestamp = accepted[0] if accepted else None
        interval_hint_seconds = max(30, int((owner.get("collector_config") or {}).get("interval_seconds") or 300))
    elif owner_conflict:
        freshness_timestamp = None
    else:
        with db_session() as connection:
            native_sample = connection.execute(
                "SELECT MAX(collected_at) FROM traffic_counter_snapshots "
                "WHERE COALESCE(json_extract(metadata_json, '$.accounting_owner_identity'), 'native') = 'native'"
            ).fetchone()
        freshness_timestamp = native_sample[0] if native_sample else None
    if freshness_timestamp:
        try:
            last_dt = datetime.fromisoformat(str(freshness_timestamp).replace("Z", "+00:00"))
            if last_dt.tzinfo is None:
                last_dt = last_dt.replace(tzinfo=timezone.utc)
            last_collected_age_seconds = max(0, int((datetime.now(timezone.utc) - last_dt).total_seconds()))
            fresh = last_collected_age_seconds <= max(120, interval_hint_seconds * 2)
            authoritative = fresh
        except ValueError:
            last_collected_age_seconds = None

    try:
        source_changed = _traffic_owner_identity(get_external_traffic_accounting_owner()) != _traffic_owner_identity(owner)
    except ExternalTrafficOwnerConflict:
        source_changed = not owner_conflict
    if source_changed:
        fresh = authoritative = False

    return {
        "enabled": True,
        "interval_hint_seconds": interval_hint_seconds,
        "retention_months": TRAFFIC_HISTORY_RETENTION_MONTHS,
        "snapshots_count": int(snapshot_stats["snapshots_count"]),
        "last_collected_at": last_collected_at,
        "last_collected_age_seconds": last_collected_age_seconds,
        "monthly_rows_count": int(monthly_stats["rows_count"]),
        "monthly_subjects_count": int(monthly_stats["subjects_count"]),
        "monthly_last_updated_at": monthly_stats["last_updated_at"],
        "source": "accounting_source_changed" if source_changed else ("external_accounting_owner" if owner else ("external_accounting_owner_conflict" if owner_conflict else "traffic_collect_script")),
        "source_changed": source_changed,
        "external_connection_id": owner.get("connection_id") if owner else None,
        "external_source_state": ("fresh" if fresh else "stale") if owner else None,
        "collector_script_id": None if owner or source_changed else "traffic_collect",
        "default_use_script": not bool(owner) and not owner_conflict and not source_changed,
        "signal_fresh": fresh,
        "signal_authoritative": authoritative,
        "signal_authority": "authoritative" if authoritative else ("best_effort" if fresh else "unavailable"),
        "attribution_quality": "best_effort",
        "last_fresh_sample_at": freshness_timestamp if fresh else None,
        "safe_for_watchdog_auto": authoritative,
    }


def monthly_rows_from_snapshot(payload: dict[str, Any], *, subject_id: str | None = None,
                               period_month: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
    rows = payload["traffic_monthly"]
    if subject_id:
        rows = [row for row in rows if row.get("subject_id") == subject_id]
    if period_month:
        rows = [row for row in rows if row.get("period_month") == period_month]
    return rows[:max(1, min(limit, 500))]


@contextmanager
def readonly_monthly_snapshot() -> Iterator[dict[str, Any]]:
    """Fence local DTO assembly against an owner change. Never refresh the source."""
    owner = get_external_traffic_accounting_owner()
    identity = _traffic_owner_identity(owner)
    source = "fwrouter"
    sampled_at = coverage_started_at = epoch_key = None
    freshness = "unknown"
    if owner is None:
        rows = list_monthly_traffic(source="legacy", limit=500)
        complete = len(rows) < 500
    else:
        cached = peek_live_probe_cache("traffic.external_monthly." + identity)
        if cached is None:
            raise ExternalTrafficSourceUnavailable("Monthly snapshot is unavailable.")
        cached_at, payload = cached
        cache_age = time.monotonic() - cached_at
        # The loader already checked every page, row and counter before publication.
        source = payload.get("source")
        epoch = payload.get("accounting_epoch")
        if (not 0 <= cache_age < _MONTHLY_CACHE_TTL
                or payload.get("source_complete") is not True or payload.get("page_complete") is not True
                or payload.get("status") != "ok" or payload.get("period_timezone") != "UTC"
                or not isinstance(source, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", source)
                or not isinstance(epoch, str) or not epoch.strip() or not payload.get("snapshot_id")):
            raise ExternalTrafficSourceUnavailable("Monthly snapshot is invalid.")
        try:
            sampled = datetime.fromisoformat(str(payload.get("sampled_at")).replace("Z", "+00:00"))
            sample_age = (datetime.now(timezone.utc) - sampled).total_seconds()
        except (TypeError, ValueError) as exc:
            raise ExternalTrafficSourceUnavailable("Invalid monthly sample time.") from exc
        if sample_age < -15:
            raise ExternalTrafficSourceUnavailable("Future monthly sample time.")
        sampled_at = sampled.isoformat()
        interval = int((owner.get("collector_config") or {}).get("interval_seconds") or 300)
        if cache_age >= _MONTHLY_REFRESH_AFTER or sample_age > max(120, interval * 2):
            freshness = "stale"
        if payload.get("coverage_started_at"):
            try:
                start = datetime.fromisoformat(str(payload["coverage_started_at"]).replace("Z", "+00:00"))
                if start.tzinfo is not None and start <= sampled:
                    coverage_started_at = start.isoformat()
            except ValueError:
                pass  # An optional, malformed coverage claim is not evidence.
        epoch_key = f"{identity}:{epoch}"  # Internal only; the facade exposes an opaque ID.
        rows = monthly_rows_from_snapshot(payload, limit=500)
        complete = len(rows) == len(payload["traffic_monthly"])

    yield {
        "rows": rows, "complete": complete, "source": source, "period_timezone": "UTC",
        "sampled_at": sampled_at, "coverage_started_at": coverage_started_at,
        "epoch_key": epoch_key, "freshness": freshness,
    }
    if _traffic_owner_identity(get_external_traffic_accounting_owner()) != identity:
        raise ExternalTrafficSourceUnavailable("Traffic source changed during response assembly.")


def list_monthly_traffic(
    *,
    subject_id: str | None = None,
    period_month: str | None = None,
    limit: int = 100,
    source: str = "selected",
) -> list[dict[str, Any]]:
    owner = get_external_traffic_accounting_owner()
    if owner and source != "legacy":
        if source not in {"selected", "external"}:
            raise ValueError("Unsupported traffic source.")
        payload = get_external_traffic_monthly()
        return monthly_rows_from_snapshot(payload, subject_id=subject_id, period_month=period_month, limit=limit)
    if source == "external":
        raise ExternalTrafficSourceUnavailable("No external traffic source is selected.")
    if source not in {"selected", "legacy"}:
        raise ValueError("Unsupported traffic source.")
    safe_limit = max(1, min(limit, 500))
    where: list[str] = []
    params: list[Any] = []

    if subject_id:
        where.append("subject_id = ?")
        params.append(subject_id)
    if period_month:
        where.append("period_month = ?")
        params.append(period_month)

    where_sql = f"WHERE {' AND '.join(where)}" if where else ""

    with db_session() as connection:
        rows = connection.execute(
            f"""
            SELECT
                subject_id,
                period_month,
                direct_rx_bytes,
                direct_tx_bytes,
                vpn_rx_bytes,
                vpn_tx_bytes,
                blocked_rx_bytes,
                blocked_tx_bytes,
                updated_at
            FROM traffic_monthly
            {where_sql}
            ORDER BY period_month DESC, updated_at DESC
            LIMIT ?
            """,
            (*params, safe_limit),
        ).fetchall()

    return [
        {
            "subject_id": row["subject_id"],
            "period_month": row["period_month"],
            "direct_rx_bytes": row["direct_rx_bytes"],
            "direct_tx_bytes": row["direct_tx_bytes"],
            "vpn_rx_bytes": row["vpn_rx_bytes"],
            "vpn_tx_bytes": row["vpn_tx_bytes"],
            "blocked_rx_bytes": row["blocked_rx_bytes"],
            "blocked_tx_bytes": row["blocked_tx_bytes"],
            "total_direct_bytes": row["direct_rx_bytes"] + row["direct_tx_bytes"],
            "total_vpn_bytes": row["vpn_rx_bytes"] + row["vpn_tx_bytes"],
            "total_blocked_bytes": row["blocked_rx_bytes"] + row["blocked_tx_bytes"],
            "updated_at": row["updated_at"],
        }
        for row in rows
    ]


def record_traffic_samples(
    samples: list[dict[str, Any]],
    *,
    collector: str = "api",
    dry_run: bool = True,
    _accounting_owner_capability: object | None = None,
    _expected_owner_identity: str | None = None,
    _expected_connection_identity: str | None = None,
) -> dict[str, Any]:
    with _TRAFFIC_ACCOUNTING_LOCK:
        owner = get_external_traffic_accounting_owner()
        if _expected_owner_identity is not None and _traffic_owner_identity(owner) != _expected_owner_identity:
            return {"ok": False, "error_code": "TRAFFIC_ACCOUNTING_SOURCE_CHANGED", "collector": collector}
        if owner and (
            not _collector_is_accounting_owner(collector, owner)
            or _accounting_owner_capability is not _EXTERNAL_ACCOUNTING_CAPABILITY
        ):
            return {
                "ok": False,
                "error_code": "EXTERNAL_TRAFFIC_ACCOUNTING_OWNS_SOURCE",
                "error_message": "Native and direct sample ingestion is disabled while an external accounting source owns traffic.",
                "collector": collector,
            }
        return _record_traffic_samples_unlocked(
            samples,
            collector=collector,
            dry_run=dry_run,
            accounting_owner=owner,
            expected_connection_identity=_expected_connection_identity,
        )


def _record_traffic_samples_unlocked(
    samples: list[dict[str, Any]],
    *,
    collector: str,
    dry_run: bool,
    accounting_owner: dict[str, Any] | None,
    expected_connection_identity: str | None = None,
) -> dict[str, Any]:
    # Each native delta is measured against the same pre-batch snapshot.
    # Reject ambiguous keys before validation can discard either occurrence.
    if accounting_owner is None:
        first_index: dict[str, int] = {}
        for index, payload in enumerate(samples):
            key = str(payload.get("counter_key") or "").strip()
            if not key:
                continue
            if key in first_index:
                return {
                    "ok": False, "error_code": "TRAFFIC_DUPLICATE_COUNTER_KEY",
                    "collector": collector, "dry_run": dry_run, "received_count": len(samples),
                    "invalid_count": 2, "invalid_samples": [{"index": first_index[key]}, {"index": index}],
                    "processed": [], "processed_count": 0, "updated_count": 0, "seeded_count": 0,
                    "total_rx_delta": 0, "total_tx_delta": 0,
                }
            first_index[key] = index

    normalized_samples: list[TrafficCounterSample] = []
    invalid_samples: list[dict[str, Any]] = []

    for index, payload in enumerate(samples):
        sample, error = _normalize_sample(payload)
        if error is not None:
            invalid_samples.append({"index": index, "sample": payload, "error": error})
            continue
        sample, error = _bind_external_connection_metadata(
            sample, collector=collector, accounting_snapshot=accounting_owner is not None,
        )
        if error is not None:
            invalid_samples.append({"index": index, "error": error})
            continue
        normalized_samples.append(sample)

    processed: list[dict[str, Any]] = []
    if (accounting_owner or expected_connection_identity) and invalid_samples:
        return {"ok": False, "error_code": "EXTERNAL_ACCOUNTING_BATCH_INVALID", "processed_count": 0,
                "invalid_samples": invalid_samples, "collector": collector}
    skipped_samples: list[dict[str, Any]] = []
    updated_count = 0
    seeded_count = 0
    total_rx_delta = 0
    total_tx_delta = 0
    collected_at = _utc_timestamp()
    period_month = _month_key()

    counter_keys = sorted({sample.counter_key for sample in normalized_samples})
    subject_ids = sorted({sample.subject_id for sample in normalized_samples})

    with db_session() as connection:
        if not dry_run:
            connection.execute("BEGIN IMMEDIATE")
            if _traffic_owner_identity(get_external_traffic_accounting_owner()) != _traffic_owner_identity(accounting_owner):
                return {"ok": False, "error_code": "TRAFFIC_ACCOUNTING_SOURCE_CHANGED", "collector": collector}
        if expected_connection_identity is not None:
            current_id = _external_connection_id_from_collector(collector)
            current = _get_external_connection(connection, current_id) if current_id else None
            if collection_identity(current) != expected_connection_identity:
                return {"ok": False, "error_code": "EXTERNAL_CONNECTION_CHANGED", "collector": collector}
        previous_by_key: dict[str, dict[str, Any]] = {}
        if counter_keys:
            placeholders = ",".join("?" for _ in counter_keys)
            rows = connection.execute(
                f"""
                SELECT counter_key, subject_id, path, rx_bytes, tx_bytes, collected_at, metadata_json
                FROM traffic_counter_snapshots
                WHERE counter_key IN ({placeholders})
                """,
                counter_keys,
            ).fetchall()
            previous_by_key = {
                str(row["counter_key"]): {
                    "counter_key": row["counter_key"],
                    "subject_id": row["subject_id"],
                    "path": row["path"],
                    "rx_bytes": row["rx_bytes"],
                    "tx_bytes": row["tx_bytes"],
                    "collected_at": row["collected_at"],
                    "metadata": json.loads(row["metadata_json"]) if row["metadata_json"] else {},
                }
                for row in rows
            }

        if not accounting_owner:
            # One service cannot advance an unrelated connection's baseline.
            for sample in normalized_samples:
                connection_id = sample.metadata.get("connection_id")
                previous = previous_by_key.get(sample.counter_key)
                if not connection_id or not previous:
                    continue
                metadata = previous["metadata"]
                if (metadata.get("accounting_owner_identity", "native") == "native"
                        and (metadata.get("connection_id") != connection_id
                             or previous["subject_id"] != sample.subject_id or previous["path"] != sample.path)):
                    return {"ok": False, "error_code": "EXTERNAL_COUNTER_CONFLICT",
                            "processed_count": 0, "collector": collector}
        if accounting_owner:
            from fwrouter_api.services.core_intent import read_core_intent_revision
            revisions = {sample.metadata.get("inventory_revision") for sample in normalized_samples}
            if revisions != {None} and (len(revisions) != 1 or None in revisions
                    or revisions != {read_core_intent_revision(connection)}):
                return {"ok": False, "error_code": "TRAFFIC_INVENTORY_CHANGED", "processed_count": 0, "collector": collector}
            # Validate the whole owner batch before any baseline/activity write.
            for sample in normalized_samples:
                previous = previous_by_key.get(sample.counter_key)
                if not previous or previous.get("metadata", {}).get("accounting_owner_identity", "native") != _traffic_owner_identity(accounting_owner):
                    continue
                # A lazy Xray pair can be absent before first use, not after
                # positive traffic within the same container lifetime.
                if (_is_client_stats_sample(sample) and sample.rx_bytes == sample.tx_bytes == 0
                        and (previous["rx_bytes"] or previous["tx_bytes"])
                        and sample.metadata.get("counter_epoch")
                        and sample.metadata["counter_epoch"] == previous["metadata"].get("counter_epoch")):
                    return {"ok": False, "error_code": "XRAY_COUNTERS_DISAPPEARED", "processed_count": 0, "collector": collector}
                try:
                    incoming = datetime.fromisoformat(str(sample.metadata.get("sampled_at") or "").replace("Z", "+00:00"))
                    prior = datetime.fromisoformat(str(previous.get("metadata", {}).get("source_sampled_at") or previous["collected_at"]).replace("Z", "+00:00"))
                    if incoming.tzinfo is None or prior.tzinfo is None or incoming <= prior:
                        raise ValueError("Nonmonotonic source sample.")
                except (TypeError, ValueError):
                    return {"ok": False, "error_code": "SOURCE_SNAPSHOT_OUT_OF_ORDER", "processed_count": 0, "collector": collector}

        existing_subject_ids: set[str] = set()
        if subject_ids:
            placeholders = ",".join("?" for _ in subject_ids)
            rows = connection.execute(
                f"""
                SELECT subject_id
                FROM subjects
                WHERE subject_id IN ({placeholders})
                  AND is_deleted = 0
                  AND (? = 0 OR is_active = 1)
                """,
                [*subject_ids, int(bool(accounting_owner))],
            ).fetchall()
            existing_subject_ids = {str(row["subject_id"]) for row in rows}

        if accounting_owner and set(subject_ids) - existing_subject_ids:
            return {"ok": False, "error_code": "TRAFFIC_SUBJECT_INVENTORY_CHANGED", "processed_count": 0, "collector": collector}

        if any(sample.metadata.get("connection_id") and sample.subject_id not in existing_subject_ids
               for sample in normalized_samples):
            return {"ok": False, "error_code": "EXTERNAL_SUBJECT_NOT_FOUND",
                    "processed_count": 0, "collector": collector}

        missing_fwrouter_subject_ids = [
            subject_id
            for subject_id in subject_ids
            if subject_id.startswith("fwrouter:") and subject_id not in existing_subject_ids
        ]
        for subject_id in missing_fwrouter_subject_ids:
            component_name = subject_id.split(":", 1)[1] or "global"
            existing_subject_ids.add(subject_id)
            if dry_run:
                continue
            connection.execute(
                """
                INSERT INTO subjects (
                    subject_id,
                    subject_type,
                    subject_role,
                    implementation_kind,
                    stable_key,
                    display_name,
                    desired_mode,
                    runtime_state,
                    is_active,
                    metadata_json
                )
                VALUES (
                    ?,
                    'fwrouter',
                    'router_core',
                    'fwrouter',
                    ?,
                    ?,
                    'direct',
                    'running',
                    1,
                    json(?)
                )
                ON CONFLICT(subject_id) DO UPDATE SET
                    subject_role = 'router_core',
                    implementation_kind = 'fwrouter',
                    runtime_state = 'running',
                    is_active = 1,
                    is_deleted = 0,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (
                    subject_id,
                    subject_id,
                    f"FWRouter {component_name}",
                    json.dumps({"source": "traffic_accounting", "component_name": component_name}, ensure_ascii=False),
                ),
            )
            connection.execute(
                """
                INSERT INTO subject_fwrouter (
                    subject_id,
                    component_name,
                    source_json
                )
                VALUES (?, ?, json(?))
                ON CONFLICT(subject_id) DO UPDATE SET
                    component_name = excluded.component_name,
                    source_json = excluded.source_json,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (
                    subject_id,
                    component_name,
                    json.dumps({"source": "traffic_accounting"}, ensure_ascii=False),
                ),
            )

        normalized_samples = _resolve_counter_subject_aliases(
            normalized_samples,
            existing_subject_ids=existing_subject_ids,
            connection=connection,
        )

        for sample in normalized_samples:
            if sample.subject_id not in existing_subject_ids:
                if _is_stale_docker_named_counter(sample):
                    skipped_samples.append(
                        {
                            "counter_key": sample.counter_key,
                            "sample": {
                                "subject_id": sample.subject_id,
                                "path": sample.path,
                            },
                            "reason": {
                                "code": "STALE_DOCKER_COUNTER",
                                "message": f"Stale Docker counter skipped: {sample.subject_id}",
                            },
                        }
                    )
                    continue
                if _is_stale_host_named_counter(sample):
                    skipped_samples.append(
                        {
                            "counter_key": sample.counter_key,
                            "sample": {
                                "subject_id": sample.subject_id,
                                "path": sample.path,
                            },
                            "reason": {
                                "code": "STALE_HOST_COUNTER",
                                "message": f"Stale host counter skipped: {sample.subject_id}",
                            },
                        }
                    )
                    continue
                invalid_samples.append(
                    {
                        "counter_key": sample.counter_key,
                        "sample": {
                            "subject_id": sample.subject_id,
                            "path": sample.path,
                        },
                        "error": {
                            "code": "SUBJECT_NOT_FOUND",
                            "message": f"Subject not found: {sample.subject_id}",
                        },
                    }
                )
                continue

            previous = previous_by_key.get(sample.counter_key)
            if (accounting_owner and previous
                    and previous.get("metadata", {}).get("accounting_owner_identity", "native") == _traffic_owner_identity(accounting_owner)):
                try:
                    incoming_at = datetime.fromisoformat(str(sample.metadata.get("sampled_at") or "").replace("Z", "+00:00"))
                    previous_at = datetime.fromisoformat(
                        str(previous.get("metadata", {}).get("source_sampled_at") or previous.get("collected_at") or "").replace("Z", "+00:00")
                    )
                    if incoming_at.tzinfo is None:
                        incoming_at = incoming_at.replace(tzinfo=timezone.utc)
                    if previous_at.tzinfo is None:
                        previous_at = previous_at.replace(tzinfo=timezone.utc)
                except (TypeError, ValueError):
                    invalid_samples.append({"counter_key": sample.counter_key, "error": {"code": "SOURCE_TIMESTAMP_INVALID"}})
                    continue
                if incoming_at <= previous_at:
                    invalid_samples.append({"counter_key": sample.counter_key, "error": {"code": "SOURCE_SNAPSHOT_OUT_OF_ORDER"}})
                    continue
            if (previous and previous.get("metadata", {}).get("accounting_owner_identity", "native")
                    != _traffic_owner_identity(accounting_owner)):
                rx_delta, tx_delta, delta_kind = 0, 0, "source_baseline_seeded"
            else:
                rx_delta, tx_delta, delta_kind = _delta_from_previous(sample, previous)
            if (
                previous is None
                and not accounting_owner
                and _is_client_stats_sample(sample)
                and (sample.rx_bytes > 0 or sample.tx_bytes > 0)
            ):
                rx_delta = sample.rx_bytes
                tx_delta = sample.tx_bytes
                delta_kind = initial_activity_kind(sample.counter_key, str(sample.metadata.get("source") or ""))
            metadata = {
                **sample.metadata,
                "collector": collector,
                "accounting_owner_identity": _traffic_owner_identity(accounting_owner),
                **({"accounting_source": "external", "source_sampled_at": sample.metadata.get("sampled_at"),
                    } if accounting_owner else {}),
                "collected_at": collected_at,
                "delta_kind": delta_kind,
                "rx_delta": rx_delta,
                "tx_delta": tx_delta,
                "activity_observed": rx_delta > 0 or tx_delta > 0,
            }

            if not dry_run:
                connection.execute(
                    """
                    INSERT INTO traffic_counter_snapshots (
                        counter_key,
                        subject_id,
                        path,
                        rx_bytes,
                        tx_bytes,
                        collected_at,
                        metadata_json
                    )
                    VALUES (?, ?, ?, ?, ?, ?, json(?))
                    ON CONFLICT(counter_key) DO UPDATE SET
                        subject_id = excluded.subject_id,
                        path = excluded.path,
                        rx_bytes = excluded.rx_bytes,
                        tx_bytes = excluded.tx_bytes,
                        collected_at = excluded.collected_at,
                        metadata_json = excluded.metadata_json
                    """,
                    (
                        sample.counter_key,
                        sample.subject_id,
                        sample.path,
                        sample.rx_bytes,
                        sample.tx_bytes,
                        collected_at,
                        json.dumps(metadata, ensure_ascii=False, sort_keys=True),
                    ),
                )
                if rx_delta > 0 or tx_delta > 0:
                    if not accounting_owner:
                        rx_column = f"{sample.path}_rx_bytes"
                        tx_column = f"{sample.path}_tx_bytes"
                        connection.execute(
                            f"""
                        INSERT INTO traffic_monthly (
                            subject_id,
                            period_month,
                            {rx_column},
                            {tx_column},
                            updated_at
                        )
                        VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
                        ON CONFLICT(subject_id, period_month) DO UPDATE SET
                            {rx_column} = {rx_column} + excluded.{rx_column},
                            {tx_column} = {tx_column} + excluded.{tx_column},
                            updated_at = CURRENT_TIMESTAMP
                        """,
                            (sample.subject_id, period_month, rx_delta, tx_delta),
                        )
                    connection.execute(
                        """
                        UPDATE subjects
                        SET
                            last_traffic_at = ?,
                            last_seen_at = ?,
                            is_active = CASE WHEN ? THEN is_active ELSE 1 END,
                            inactive_since = CASE WHEN ? THEN inactive_since ELSE NULL END,
                            updated_at = CURRENT_TIMESTAMP
                        WHERE subject_id = ?
                        """,
                        (collected_at, collected_at, bool(accounting_owner), bool(accounting_owner), sample.subject_id),
                    )

            if previous is None and delta_kind == "seeded_baseline":
                seeded_count += 1
            if rx_delta > 0 or tx_delta > 0:
                updated_count += 1
            total_rx_delta += rx_delta
            total_tx_delta += tx_delta
            processed.append(
                {
                    "counter_key": sample.counter_key,
                    "subject_id": sample.subject_id,
                    "path": sample.path,
                    "rx_bytes": sample.rx_bytes,
                    "tx_bytes": sample.tx_bytes,
                    "rx_delta": rx_delta,
                    "tx_delta": tx_delta,
                    "delta_kind": delta_kind,
                    "baseline_seeded": previous is None,
                    "applied": not dry_run,
                }
            )

    ok = not invalid_samples
    result = {
        "ok": ok,
        "dry_run": dry_run,
        "collector": collector,
        "collected_at": collected_at,
        "period_month": period_month,
        "received_count": len(samples),
        "valid_count": len(normalized_samples),
        "processed_count": len(processed),
        "skipped_count": len(skipped_samples),
        "stale_count": len(skipped_samples),
        "invalid_count": len(invalid_samples),
        "updated_count": updated_count,
        "seeded_count": seeded_count,
        "total_rx_delta": total_rx_delta,
        "total_tx_delta": total_tx_delta,
        "processed": processed,
        "skipped_samples": skipped_samples,
        "invalid_samples": invalid_samples,
    }

    if not dry_run and invalid_samples:
        dedupe_key = _fingerprint_invalid_samples(invalid_samples)
        write_operational_log(
            event_type="traffic_accounting_collected",
            level="warning",
            message="Traffic accounting collection completed with invalid samples.",
            details={
                "collector": collector,
                "processed_count": len(processed),
                "invalid_count": len(invalid_samples),
                "updated_count": updated_count,
                "seeded_count": seeded_count,
                "period_month": period_month,
            },
            dedupe_key=dedupe_key,
            cooldown_seconds=LOG_DEDUPLICATION_COOLDOWN_SECONDS,
        )
        write_technical_log(
            component="traffic-accounting",
            level="warning",
            event_type="traffic_collection_partial_failure",
            message="Traffic collection completed with invalid samples.",
            details={"invalid_samples": invalid_samples},
            dedupe_key=dedupe_key,
            cooldown_seconds=LOG_DEDUPLICATION_COOLDOWN_SECONDS,
        )

    return result


def collect_traffic_from_script(
    *,
    script_id: str = "traffic_collect",
    dry_run: bool = True,
    collector: str = "script",
    extra_args: list[str] | None = None,
) -> dict[str, Any]:
    try:
        owner = get_external_traffic_accounting_owner()
    except ExternalTrafficOwnerConflict:
        return {"ok": False, "error_code": "EXTERNAL_TRAFFIC_ACCOUNTING_OWNER_CONFLICT", "script_id": script_id}
    if owner:
        return {"ok": True, "skipped": True, "reason": "external_accounting_source_owns_traffic", "script_id": script_id}
    if script_id != "traffic_collect" and script_id not in client_counter_scripts():
        return {"ok": False, "error_code": "TRAFFIC_COLLECTOR_NOT_REGISTERED"}
    try:
        result = DEFAULT_SCRIPT_RUNNER.run(script_id, extra_args=extra_args)
    except ScriptRunnerError as exc:
        failure = {
            "ok": False,
            "script_id": script_id,
            "error_code": "SCRIPT_RUNNER_ERROR",
            "error_message": str(exc),
        }
        write_technical_log(
            component="traffic-accounting",
            level="error",
            event_type="traffic_collection_script_error",
            message="Traffic collector script could not be started.",
            details=failure,
        )
        return failure

    if not result.ok:
        failure = {
            "ok": False,
            "script_id": script_id,
            "error_code": "SCRIPT_RUN_FAILED",
            "error_message": result.stderr.strip() or "Traffic collector script failed.",
            "script_result": result.to_dict(),
        }
        write_technical_log(
            component="traffic-accounting",
            level="error",
            event_type="traffic_collection_script_failed",
            message="Traffic collector script returned non-zero exit code.",
            details=failure,
        )
        return failure

    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        failure = {
            "ok": False,
            "script_id": script_id,
            "error_code": "SCRIPT_OUTPUT_INVALID_JSON",
            "error_message": str(exc),
            "script_result": result.to_dict(),
        }
        write_technical_log(
            component="traffic-accounting",
            level="error",
            event_type="traffic_collection_script_invalid_json",
            message="Traffic collector script returned invalid JSON.",
            details=failure,
        )
        return failure

    if isinstance(payload, dict):
        raw_samples = payload.get("counters") or payload.get("samples") or []
    elif isinstance(payload, list):
        raw_samples = payload
    else:
        raw_samples = []

    if not isinstance(raw_samples, list):
        failure = {
            "ok": False,
            "script_id": script_id,
            "error_code": "SCRIPT_OUTPUT_INVALID_SHAPE",
            "error_message": "Traffic collector JSON must be a list or contain counters list.",
            "script_result": result.to_dict(),
        }
        write_technical_log(
            component="traffic-accounting",
            level="error",
            event_type="traffic_collection_script_invalid_shape",
            message="Traffic collector script returned unsupported JSON shape.",
            details=failure,
        )
        return failure

    collected = record_traffic_samples(
        [item for item in raw_samples if isinstance(item, dict)],
        collector=collector,
        dry_run=dry_run,
    )
    if collected.get("error_code") == "TRAFFIC_DUPLICATE_COUNTER_KEY":
        return {**collected, "script_id": script_id}
    if not dry_run:
        cleanup_traffic_history(dry_run=False)

    collected["script_id"] = script_id
    collected["script_result"] = result.to_dict()
    collected["state"] = get_traffic_accounting_state() if not dry_run else None
    return collected


def cleanup_traffic_history(*, dry_run: bool = True) -> dict[str, Any]:
    cutoff_month = _retention_cutoff_month()

    with db_session() as connection:
        candidates = [
            dict(row)
            for row in connection.execute(
                """
                SELECT subject_id, period_month, updated_at
                FROM traffic_monthly
                WHERE period_month < ?
                ORDER BY period_month, subject_id
                """,
                (cutoff_month,),
            ).fetchall()
        ]
        deleted_count = 0
        invalid_snapshots = [
            dict(row)
            for row in connection.execute(
                """
                SELECT counter_key, subject_id, path, collected_at
                FROM traffic_counter_snapshots
                WHERE COALESCE(subject_id, '') = ''
                   OR subject_id NOT IN (
                        SELECT subject_id
                        FROM subjects
                        WHERE is_deleted = 0
                   )
                ORDER BY collected_at DESC, counter_key
                """
            ).fetchall()
        ]
        deleted_invalid_snapshots_count = 0
        if not dry_run and candidates:
            deleted_count = connection.execute(
                """
                DELETE FROM traffic_monthly
                WHERE period_month < ?
                """,
                (cutoff_month,),
            ).rowcount
        if not dry_run and invalid_snapshots:
            deleted_invalid_snapshots_count = connection.execute(
                """
                DELETE FROM traffic_counter_snapshots
                WHERE COALESCE(subject_id, '') = ''
                   OR subject_id NOT IN (
                        SELECT subject_id
                        FROM subjects
                        WHERE is_deleted = 0
                   )
                """
            ).rowcount

    if not dry_run and (deleted_count > 0 or deleted_invalid_snapshots_count > 0):
        write_operational_log(
            event_type="traffic_history_cleanup_completed",
            message="Traffic history state was cleaned up.",
            details={
                "cutoff_month": cutoff_month,
                "deleted_count": deleted_count,
                "invalid_snapshot_candidates_count": len(invalid_snapshots),
                "deleted_invalid_snapshots_count": deleted_invalid_snapshots_count,
            },
            dedupe_key=cutoff_month,
            cooldown_seconds=3600,
        )

    return {
        "dry_run": dry_run,
        "retention_months": TRAFFIC_HISTORY_RETENTION_MONTHS,
        "cutoff_month": cutoff_month,
        "candidates_count": len(candidates),
        "candidates": candidates,
        "deleted_count": deleted_count,
        "invalid_snapshot_candidates_count": len(invalid_snapshots),
        "invalid_snapshot_candidates": invalid_snapshots,
        "deleted_invalid_snapshots_count": deleted_invalid_snapshots_count,
    }
