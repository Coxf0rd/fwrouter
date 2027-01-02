"""Bounded outbound transport for standard metrics payloads.

Only explicitly configured loopback HTTP endpoints are supported. The transport
has no routing, database or credentials authority.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
from threading import BoundedSemaphore
from urllib.parse import urlsplit, urlunsplit

import httpx

from ..registry import CONTRACT_VERSION

METRICS_SINK_ADAPTER_ID = "standard_http_push_v1"
MAX_PUSH_BYTES = 2 * 1024 * 1024
_PUSH_SLOTS = BoundedSemaphore(4)
_AUTHORITY = re.compile(r"(?:127\.0\.0\.1|\[::1\])(?::[0-9]{1,5})?")
_PATH = re.compile(r"/[A-Za-z0-9._/-]*")


class MetricsSinkError(ValueError):
    pass


def _valid_path(path: object) -> bool:
    return (isinstance(path, str) and len(path) <= 2048 and bool(_PATH.fullmatch(path))
            and ".." not in path and "//" not in path
            and "." not in path.split("/"))


def _endpoint(config: dict[str, object]) -> tuple[str, int]:
    raw = config.get("url")
    if (not isinstance(raw, str) or not raw or len(raw) > 2048
            or "?" in raw or "#" in raw
            or any(ord(char) <= 32 or ord(char) == 127 for char in raw)):
        raise MetricsSinkError("Metrics sink must use a loopback HTTP endpoint.")
    try:
        parsed = urlsplit(raw)
        port = parsed.port
        valid = (parsed.scheme == "http" and bool(_AUTHORITY.fullmatch(parsed.netloc))
                 and parsed.hostname in {"127.0.0.1", "::1"}
                 and parsed.username is None and parsed.password is None
                 and not parsed.query and not parsed.fragment and port != 0
                 and (not parsed.path or _valid_path(parsed.path)))
    except ValueError as exc:
        raise MetricsSinkError("Metrics sink must use a loopback HTTP endpoint.") from exc
    if not valid:
        raise MetricsSinkError("Metrics sink must use a loopback HTTP endpoint.")
    path = config.get("push_path", parsed.path or "/")
    if not _valid_path(path):
        raise MetricsSinkError("Metrics sink path is invalid.")
    endpoint = urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))
    timeout = config.get("timeout_seconds", 5)
    if type(timeout) is not int or not 1 <= timeout <= 5:
        raise MetricsSinkError("Metrics sink timeout is outside the allowed bound.")
    return endpoint, timeout


def _send_standard_http_push(config: dict[str, object], payload: dict[str, object]) -> int:
    if not isinstance(payload, dict):
        raise MetricsSinkError("Metrics sink payload must be an object.")
    try:
        raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, UnicodeError, RecursionError) as exc:
        raise MetricsSinkError("Metrics sink payload is invalid.") from exc
    if len(raw) > MAX_PUSH_BYTES:
        raise MetricsSinkError("Metrics sink payload is too large.")
    endpoint, timeout = _endpoint(config)

    headers = {"content-type": "application/json", "accept": "application/json", "accept-encoding": "identity"}
    if isinstance(payload.get("snapshot_id"), str) and payload["snapshot_id"].strip():
        # A caller retry of the same snapshot can be deduplicated by the receiver.
        headers["idempotency-key"] = hashlib.sha256(raw).hexdigest()

    async def send() -> int:
        async with asyncio.timeout(timeout), httpx.AsyncClient(
            trust_env=False, follow_redirects=False, timeout=timeout,
        ) as client:
            # Only the status is needed. Close the stream without buffering a response body.
            async with client.stream(
                "POST", endpoint, content=raw,
                headers=headers,
            ) as response:
                if response.status_code in (429, 503):
                    raise MetricsSinkError("Metrics receiver busy. Delivery was not confirmed.")
                response.raise_for_status()
                return response.status_code

    # Never queue unbounded work or automatically repeat an ambiguous POST.
    if not _PUSH_SLOTS.acquire(blocking=False):
        raise MetricsSinkError("Metrics delivery capacity exhausted.")
    try:
        return asyncio.run(send())
    except (TimeoutError, httpx.HTTPError, httpx.InvalidURL) as exc:
        raise MetricsSinkError("Metrics sink request failed or exceeded its time budget.") from exc
    finally:
        _PUSH_SLOTS.release()


def send_metrics_payload(config: dict[str, object], payload: dict[str, object], *,
                         adapter_id: str = METRICS_SINK_ADAPTER_ID, version: int = CONTRACT_VERSION) -> int:
    """Dispatch through the reviewed sink registry, retaining the original call form."""
    from .sinks import send_to_metrics_sink

    return send_to_metrics_sink(adapter_id, config, payload, version=version)
