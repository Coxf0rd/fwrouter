"""Versioned DNS-event adapter catalog.

Descriptors are data-only. Implementations publish the standard bounded batch
shape and Core owns ingestion and attribution.
"""
from __future__ import annotations
import json

import re
from urllib.parse import urlsplit
from pathlib import Path
from typing import Any

from fwrouter_api.adapters.registry import AdapterManifest, AdapterRegistry, CONTRACT_VERSION
from fwrouter_api.adapters.dns_events_contract import DnsEventsAdapterError, decode_dns_events_json
from fwrouter_api.core.private import load_family

DESCRIPTOR_DIR = Path(__file__).resolve().parent
MAX_DESCRIPTOR_BYTES = 16 * 1024


def discover_dns_event_adapters() -> dict[str, dict[str, Any]]:
    found: dict[str, dict[str, Any]] = {}
    paths = sorted(DESCRIPTOR_DIR.glob("*.json"))
    if len(paths) > 64:
        raise DnsEventsAdapterError("DNS descriptor catalog exceeds file bound.", code="DNS_EVENTS_DESCRIPTOR")
    for path in paths:
        if path.is_symlink() or not path.is_file():
            raise DnsEventsAdapterError("DNS descriptor must be a regular source file.", code="DNS_EVENTS_DESCRIPTOR")
        try:
            with path.open("rb") as stream:
                raw = stream.read(MAX_DESCRIPTOR_BYTES + 1)
        except OSError as exc:
            raise DnsEventsAdapterError("DNS descriptor could not be read.", code="DNS_EVENTS_DESCRIPTOR") from exc
        if len(raw) > MAX_DESCRIPTOR_BYTES:
            raise DnsEventsAdapterError("DNS descriptor exceeds size bound.", code="DNS_EVENTS_DESCRIPTOR")
        try:
            item = decode_dns_events_json(raw)
        except (ValueError, TypeError) as exc:
            raise DnsEventsAdapterError("DNS descriptor JSON is invalid.", code="DNS_EVENTS_DESCRIPTOR") from exc
        if not isinstance(item, dict) or item.keys() != {
            "schema_version", "source", "runtime_type", "events_path", "events_format",
        }:
            raise DnsEventsAdapterError("DNS descriptor fields are invalid.", code="DNS_EVENTS_DESCRIPTOR")
        if (type(item["schema_version"]) is not int or item["schema_version"] != CONTRACT_VERSION
                or item["events_format"] != "dns_events_v1"):
            raise DnsEventsAdapterError("DNS descriptor version is unsupported.", code="DNS_EVENTS_VERSION")
        if not all(isinstance(item.get(key), str) and item[key] for key in ("source", "runtime_type", "events_path")):
            raise DnsEventsAdapterError("DNS descriptor identity is invalid.", code="DNS_EVENTS_DESCRIPTOR")
        if (not all(re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", item[k]) for k in ("source", "runtime_type"))
                or not re.fullmatch(r"(?:/[a-zA-Z0-9_-]+)+", item["events_path"])):
            raise DnsEventsAdapterError("Invalid DNS descriptor.", code="DNS_EVENTS_DESCRIPTOR")
        if item["source"] in found or any(existing["runtime_type"] == item["runtime_type"] for existing in found.values()):
            raise DnsEventsAdapterError("Duplicate DNS descriptor.", code="DNS_EVENTS_DESCRIPTOR_DUPLICATE")
        found[item["source"]] = item
    for private_item in load_family("dns_events"):
        if not isinstance(private_item, dict):
            raise DnsEventsAdapterError("DNS descriptor is invalid.", code="DNS_EVENTS_DESCRIPTOR")
        try:
            raw = json.dumps(private_item, separators=(",", ":")).encode()
            item = decode_dns_events_json(raw)
        except (TypeError, ValueError):
            raise DnsEventsAdapterError("DNS descriptor JSON is invalid.", code="DNS_EVENTS_DESCRIPTOR") from None
        if not isinstance(item, dict) or item.keys() != {
            "schema_version", "source", "runtime_type", "events_path", "events_format",
        }:
            raise DnsEventsAdapterError("DNS descriptor fields are invalid.", code="DNS_EVENTS_DESCRIPTOR")
        if (type(item["schema_version"]) is not int or item["schema_version"] != CONTRACT_VERSION
                or item["events_format"] != "dns_events_v1"
                or not all(isinstance(item.get(key), str) and item[key] for key in ("source", "runtime_type", "events_path"))
                or not all(re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", item[k]) for k in ("source", "runtime_type"))
                or not re.fullmatch(r"(?:/[a-zA-Z0-9_-]+)+", item["events_path"])):
            raise DnsEventsAdapterError("Invalid DNS descriptor.", code="DNS_EVENTS_DESCRIPTOR")
        if item["source"] in found or any(existing["runtime_type"] == item["runtime_type"] for existing in found.values()):
            raise DnsEventsAdapterError("Duplicate DNS descriptor.", code="DNS_EVENTS_DESCRIPTOR_DUPLICATE")
        found[item["source"]] = item
    return found


def dns_events_registry() -> AdapterRegistry:
    return _catalog(discover_dns_event_adapters())


def _catalog(descriptors: dict[str, dict[str, Any]]) -> AdapterRegistry:
    return AdapterRegistry(
        AdapterManifest("dns_events", item["runtime_type"], frozenset({"events"}), contract_version=CONTRACT_VERSION)
        for item in descriptors.values()
    )


def select_dns_events_adapter(runtime_type: str) -> dict[str, Any]:
    descriptors = discover_dns_event_adapters()
    _catalog(descriptors).select("dns_events", runtime_type, requires=("events",))
    return next(item for item in descriptors.values() if item["runtime_type"] == runtime_type)


def dns_endpoint(system: dict[str, Any]) -> tuple[str, str | None]:
    """Resolve the approved decoder and, for HTTP, its loopback endpoint."""
    config = system["collector_config"]
    mode = system.get("integration_mode")
    if (system.get("connection_type") != "external_network_source"
            or mode not in ("http_poll", "file_read", "command_probe")
            or config.get("dns_events_source") is not True or config.get("apply_traffic")
            or config.get("accounting_source") or "payload_adapter" in config):
        raise DnsEventsAdapterError("Invalid DNS observation role.", code="DNS_EVENTS_ROLE")
    adapter = select_dns_events_adapter(system.get("runtime_type", ""))
    if mode != "http_poll":
        return adapter["source"], None
    url = config.get("url", "")
    base = urlsplit(url)
    timeout = config.get("timeout_seconds", 5)
    if (base.scheme != "http" or base.hostname not in ("127.0.0.1", "::1")
            or base.port == 0 or base.username is not None or base.password is not None
            or base.query or base.fragment or any(ord(c) <= 32 or ord(c) >= 127 for c in url)
            or base.path not in ("", "/", adapter["events_path"])
            or type(timeout) is not int or not 1 <= timeout <= 5):
        raise DnsEventsAdapterError("Invalid local DNS endpoint.", code="DNS_EVENTS_URL")
    return adapter["source"], base._replace(path=adapter["events_path"]).geturl()
