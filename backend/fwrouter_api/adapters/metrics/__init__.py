"""Source-installed descriptors for trusted standardized metrics HTTP sources."""
from __future__ import annotations
import asyncio
import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import SplitResult, urlsplit

import httpx

DESCRIPTOR_DIR = Path(__file__).resolve().parent
MAX_DESCRIPTOR_FILES = 64
MAX_DESCRIPTOR_BYTES = 16 * 1024

class MetricsAdapterError(ValueError):
    pass

def discover_metrics_adapters() -> dict[str, dict[str, Any]]:
    found: dict[str, dict[str, Any]] = {}
    try:
        files = sorted(DESCRIPTOR_DIR.glob("*.json"))
        if len(files) > MAX_DESCRIPTOR_FILES:
            raise MetricsAdapterError("Metrics adapter catalog exceeds file bound.")
        for path in files:
            if path.is_symlink() or not path.is_file():
                raise MetricsAdapterError("Metrics descriptor must be a regular source file.")
            with path.open("rb") as stream:
                raw = stream.read(MAX_DESCRIPTOR_BYTES + 1)
            if len(raw) > MAX_DESCRIPTOR_BYTES:
                raise MetricsAdapterError("Metrics descriptor exceeds size bound.")
            item = json.loads(raw)
            if (not isinstance(item, dict) or item.get("schema_version") != 1
                    or not isinstance(item.get("source"), str)
                    or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", item["source"])
                    or not isinstance(item.get("runtime_type"), str)
                    or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", item["runtime_type"])
                    or item.get("monthly_format") != "standard_monthly_v1"
                    or not isinstance(item.get("monthly_path"), str)
                    or not re.fullmatch(r"/(?!/)[A-Za-z0-9._/-]+", item["monthly_path"])
                    or ".." in item["monthly_path"]
                    or (not isinstance(item.get("snapshot_path"), str)
                        or not re.fullmatch(r"/(?!/)[A-Za-z0-9._/-]+", item["snapshot_path"])
                        or ".." in item["snapshot_path"])):
                raise MetricsAdapterError("Malformed metrics adapter descriptor.")
            if item["source"] in found or any(v["runtime_type"] == item["runtime_type"] for v in found.values()):
                raise MetricsAdapterError("Duplicate metrics adapter selection.")
            found[item["source"]] = item
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise MetricsAdapterError("Metrics adapter discovery failed.") from exc
    return found

def select_metrics_adapter(runtime_type: str) -> dict[str, Any]:
    matches = [item for item in discover_metrics_adapters().values() if item["runtime_type"] == runtime_type]
    if len(matches) != 1:
        raise MetricsAdapterError("No unique metrics adapter is registered.")
    return matches[0]


def accounting_endpoint(runtime_type: str, config: dict[str, Any]) -> tuple[dict[str, Any], SplitResult, int]:
    """Use one admission contract when saving, polling and reading monthly traffic."""
    adapter = select_metrics_adapter(runtime_type)
    parsed = urlsplit(str(config.get("url") or ""))
    if (parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "::1"}
            or parsed.username is not None or parsed.password is not None
            or parsed.query or parsed.fragment or parsed.port == 0
            or parsed.path not in {"", "/", adapter["snapshot_path"]}):
        raise MetricsAdapterError("Metrics source must use a loopback HTTP endpoint.")
    timeout = config.get("timeout_seconds", 5)
    if type(timeout) is not int or not 1 <= timeout <= 5:
        raise MetricsAdapterError("Metrics source timeout is outside the allowed bound.")
    return adapter, parsed, timeout


def read_metrics_response(url: str, *, timeout: float, limit: int) -> bytes:
    """Bound the entire exchange, not just individual socket reads."""
    async def read() -> bytes:
        async with asyncio.timeout(timeout), httpx.AsyncClient(
            trust_env=False, follow_redirects=False, timeout=timeout,
        ) as client:
            async with client.stream("GET", url, headers={"accept": "application/json",
                                                          "accept-encoding": "identity"}) as response:
                response.raise_for_status()
                raw = bytearray()
                async for chunk in response.aiter_raw():
                    if len(raw) + len(chunk) > limit:
                        raise ValueError("Metrics source response is too large.")
                    raw.extend(chunk)
                return bytes(raw)

    try:
        return asyncio.run(read())
    except (TimeoutError, httpx.HTTPError) as exc:
        raise ValueError("Metrics HTTP request failed or exceeded its time budget.") from exc
