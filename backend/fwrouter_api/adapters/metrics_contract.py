"""Standalone metrics v1 contract for source-installed descriptors and external producers.

Only the standard library is required. No discovery, transport, Core or database access.
The accounting role requires both read operations. It grants no lifecycle authority.
"""
from __future__ import annotations

from datetime import UTC, datetime
import json
import math
import re
from typing import Any

SCHEMA_VERSION = 1
MAX_DESCRIPTOR_BYTES = 16 * 1024
_FIELDS = frozenset({"schema_version", "source", "runtime_type", "monthly_format",
                     "monthly_path", "snapshot_path", "period_path"})
_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}")
_PATH = re.compile(r"/(?!/)[A-Za-z0-9._/-]+")


class MetricsAdapterError(ValueError):
    """Fixed diagnostic codes are safe to transport without raw adapter data."""

    def __init__(self, message: str, *, code: str = "METRICS_ADAPTER_INVALID") -> None:
        super().__init__(message)
        self.code = code


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise MetricsAdapterError("Duplicate metrics field.", code="METRICS_DUPLICATE_FIELD")
        result[key] = value
    return result


def _finite_number(token: str) -> float:
    value = float(token)
    if not math.isfinite(value):
        raise MetricsAdapterError("Invalid metrics number.", code="METRICS_INVALID_NUMBER")
    return value


def decode_metrics_object(raw: bytes) -> dict[str, Any]:
    """Decode a size-bounded UTF-8 response or manifest without last-key-wins semantics."""
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_fields,
                           parse_constant=_finite_number, parse_float=_finite_number)
    except MetricsAdapterError:
        raise
    except (ValueError, RecursionError) as exc:
        raise MetricsAdapterError("Invalid metrics JSON.", code="METRICS_INVALID_JSON") from exc
    if not isinstance(value, dict):
        raise MetricsAdapterError("Expected a metrics object.", code="METRICS_INVALID_JSON")
    return value


def require_metrics_version(item: dict[str, Any]) -> None:
    version = item.get("schema_version")
    if type(version) is not int or version != SCHEMA_VERSION:
        raise MetricsAdapterError("Unsupported metrics schema version.", code="METRICS_VERSION_UNSUPPORTED")


def parse_metrics_descriptor(raw: bytes) -> dict[str, Any]:
    """Validate an accounting descriptor without registering it or contacting its owner."""
    if len(raw) > MAX_DESCRIPTOR_BYTES:
        raise MetricsAdapterError("Metrics descriptor exceeds size bound.", code="METRICS_DESCRIPTOR_SIZE")
    item = decode_metrics_object(raw)
    require_metrics_version(item)
    if item.keys() not in (_FIELDS, _FIELDS - {"period_path"}) or item["monthly_format"] != "standard_monthly_v1":
        raise MetricsAdapterError("Unsupported metrics descriptor fields or format.",
                                  code="METRICS_DESCRIPTOR_UNSUPPORTED")
    for field in ("source", "runtime_type"):
        if not isinstance(item[field], str) or not _NAME.fullmatch(item[field]):
            raise MetricsAdapterError("Invalid metrics identity.", code="METRICS_IDENTITY_INVALID")
    for field in {"monthly_path", "snapshot_path", "period_path"} & item.keys():
        path = item[field]
        if (not isinstance(path, str) or not _PATH.fullmatch(path)
                or ".." in path or "." in path.split("/")):
            raise MetricsAdapterError("Invalid metrics endpoint path.", code="METRICS_PATH_INVALID")
    return item


def period_step(start: int, end: int) -> int:
    if type(start) is not int or type(end) is not int or start < 0 or not 0 < end - start <= 84 * 86400:
        raise MetricsAdapterError("Invalid period bounds.")
    return 3600 if end - start <= 2 * 86400 else 86400 if end - start <= 28 * 86400 else 604800


def validate_period(data: dict, source: str, start: int, end: int, subject_id: str | None) -> None:
    """Bind the response to the requested owner and window. Never relay arbitrary fields."""
    require_metrics_version(data)
    step = period_step(start, end)

    def stamp(seconds):
        return datetime.fromtimestamp(seconds, UTC).isoformat()

    def values(item, duration, *, continues=False):
        covered, rx, tx = item["coveredSeconds"], item["rxBytes"], item["txBytes"]
        if type(covered) not in (int, float) or not 0 <= covered <= duration:
            raise MetricsAdapterError("Invalid period coverage.")
        if covered == 0:
            if rx is not None or tx is not None:
                raise MetricsAdapterError("Bytes without coverage.")
            return 0, 0, 0
        micros = round(covered * 1_000_000)
        if micros <= 0 or covered != micros / 1_000_000:
            raise MetricsAdapterError("Invalid coverage precision.")
        # Only a partial bucket crossed by the next observation can have
        # coverage without a closing byte count. Totals always need bytes.
        if continues and covered < duration and rx is None and tx is None:
            return 0, 0, micros
        if type(rx) is not int or type(tx) is not int or min(rx, tx) < 0 or rx + tx >= 2**53:
            raise MetricsAdapterError("Invalid byte counts.")
        return rx, tx, micros

    if (set(data) != {"schema_version", "source", "status", "scope", "clientId", "period",
                      "complete", "empty", "totals", "buckets"}
            or data["source"] != source or data["status"] != "ok" or data["clientId"] != subject_id
            or data["scope"] != ("wan" if subject_id is None else "client")
            or data["period"] != {"startAt": stamp(start), "endAt": stamp(end), "stepSeconds": step}
            or type(data["period"]["stepSeconds"]) is not int):
        raise MetricsAdapterError("Period identity mismatch.")
    fields = {"rxBytes", "txBytes", "coveredSeconds"}
    bounds = range(start, end, step)
    if (not isinstance(data["buckets"], list) or len(data["buckets"]) != len(bounds)
            or not isinstance(data["totals"], dict) or set(data["totals"]) != fields):
        raise MetricsAdapterError("Invalid period structure.")
    rx = tx = covered = 0
    for i, a in enumerate(bounds):
        bucket = data["buckets"][i]
        b = min(a + step, end)
        if (not isinstance(bucket, dict) or set(bucket) != fields | {"startAt", "endAt"}
                or bucket["startAt"] != stamp(a) or bucket["endAt"] != stamp(b)):
            raise MetricsAdapterError("Invalid period bucket.")
        following = data["buckets"][i + 1] if i + 1 < len(bounds) else None
        continues = isinstance(following, dict) and following.get("rxBytes") is not None
        down, up, micros = values(bucket, b - a, continues=continues)
        rx += down
        tx += up
        covered += micros
    if (values(data["totals"], end - start) != (rx, tx, covered)
            or data["empty"] is not (covered == 0)
            or data["complete"] is not (covered == (end - start) * 1_000_000)):
        raise MetricsAdapterError("Inconsistent period totals.")


def counter_interval(rx: int, tx: int, epoch: str | None,
                     previous: dict[str, Any]) -> tuple[int, int, str]:
    """Difference one cumulative pair. Only a declared epoch can prove a reset."""
    prior_epoch = (previous.get("metadata") or {}).get("counter_epoch")
    if epoch is not None and prior_epoch is not None and str(epoch) != str(prior_epoch):
        return rx, tx, "counter_epoch_changed"
    drx, dtx = rx - previous["rx_bytes"], tx - previous["tx_bytes"]
    if drx < 0 or dtx < 0:
        if epoch is not None and prior_epoch is not None:
            raise MetricsAdapterError("Counters decreased without an epoch change.", code="COUNTER_REGRESSION")
        # Old activity-only push adapters do not carry a reset identity.
        return rx if drx < 0 else drx, tx if dtx < 0 else dtx, "counter_reset"
    return drx, dtx, "delta"
