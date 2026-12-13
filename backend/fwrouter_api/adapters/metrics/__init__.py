"""Source-installed descriptors for trusted standardized metrics HTTP sources."""
from __future__ import annotations
import json
import re
from pathlib import Path
from typing import Any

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
