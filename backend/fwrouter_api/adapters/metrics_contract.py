"""Standalone metrics v1 contract for source-installed descriptors and external producers.

Only the standard library is required. No discovery, transport, Core or database access.
The accounting role requires both read operations. It grants no lifecycle authority.
"""
from __future__ import annotations

import json
import math
import re
from typing import Any

SCHEMA_VERSION = 1
MAX_DESCRIPTOR_BYTES = 16 * 1024
_FIELDS = frozenset({"schema_version", "source", "runtime_type", "monthly_format",
                     "monthly_path", "snapshot_path"})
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
    if item.keys() != _FIELDS or item["monthly_format"] != "standard_monthly_v1":
        raise MetricsAdapterError("Unsupported metrics descriptor fields or format.",
                                  code="METRICS_DESCRIPTOR_UNSUPPORTED")
    for field in ("source", "runtime_type"):
        if not isinstance(item[field], str) or not _NAME.fullmatch(item[field]):
            raise MetricsAdapterError("Invalid metrics identity.", code="METRICS_IDENTITY_INVALID")
    for field in ("monthly_path", "snapshot_path"):
        path = item[field]
        if (not isinstance(path, str) or not _PATH.fullmatch(path)
                or ".." in path or "." in path.split("/")):
            raise MetricsAdapterError("Invalid metrics endpoint path.", code="METRICS_PATH_INVALID")
    return item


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
