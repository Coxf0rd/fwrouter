"""Source-installed descriptors for trusted standardized metrics HTTP sources."""
from __future__ import annotations
import json
from pathlib import Path
from typing import Any
from urllib.parse import SplitResult, urlsplit

from ..http_transport import read_json_bytes
from fwrouter_api.core.private import load_family

read_metrics_response = read_json_bytes

from ..registry import CONTRACT_VERSION, AdapterContractError, AdapterManifest, AdapterRegistry
from ..metrics_contract import (
    MAX_DESCRIPTOR_BYTES as MAX_DESCRIPTOR_BYTES,
    MetricsAdapterError as MetricsAdapterError,
    parse_metrics_descriptor,
)

DESCRIPTOR_DIR = Path(__file__).resolve().parent
MAX_DESCRIPTOR_FILES = 64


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
            item = parse_metrics_descriptor(raw)
            if item["source"] in found or any(v["runtime_type"] == item["runtime_type"] for v in found.values()):
                raise MetricsAdapterError("Duplicate metrics adapter selection.")
            found[item["source"]] = item
    except OSError as exc:
        raise MetricsAdapterError("Metrics adapter discovery failed.") from exc
    for private_item in load_family("metrics"):
        if not isinstance(private_item, dict):
            raise MetricsAdapterError("Private metrics descriptor is invalid.")
        try:
            item = parse_metrics_descriptor(
                json.dumps(private_item, separators=(",", ":")).encode()
            )
        except (TypeError, ValueError, MetricsAdapterError) as exc:
            raise MetricsAdapterError("Private metrics descriptor is invalid.") from exc
        if item["source"] in found or any(v["runtime_type"] == item["runtime_type"] for v in found.values()):
            raise MetricsAdapterError("Duplicate metrics adapter selection.")
        found[item["source"]] = item
    return found


def metrics_registry() -> AdapterRegistry:
    return _catalog(discover_metrics_adapters())


def _catalog(descriptors: dict[str, dict[str, Any]]) -> AdapterRegistry:
    # Accounting v1 needs both reads. No descriptor can add write operations.
    return AdapterRegistry(
        AdapterManifest("metrics", item["runtime_type"],
                        frozenset({"snapshot", "monthly", "period"} if "period_path" in item else {"snapshot", "monthly"}),
                        contract_version=item["schema_version"])
        for item in descriptors.values()
    )


def select_metrics_adapter(runtime_type: str, *, version: int = CONTRACT_VERSION,
                           requires: tuple[str, ...] = ("snapshot", "monthly")) -> dict[str, Any]:
    descriptors = discover_metrics_adapters()
    try:
        selected = _catalog(descriptors).select("metrics", runtime_type, version=version, requires=requires)
    except AdapterContractError as exc:
        raise MetricsAdapterError("No compatible metrics adapter is registered.", code=exc.code) from exc
    return next(item for item in descriptors.values() if item["runtime_type"] == selected.adapter_id)


def accounting_endpoint(runtime_type: str, config: dict[str, Any], *,
                        requires: tuple[str, ...] = ("snapshot", "monthly")) -> tuple[dict[str, Any], SplitResult, int]:
    """Use one admission contract when saving, polling and reading monthly traffic."""
    adapter = select_metrics_adapter(runtime_type, requires=requires)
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
