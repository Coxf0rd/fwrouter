"""Read client and aggregate counters. Passive WAN provisioning is opt-in."""
from __future__ import annotations

from contextlib import closing
from datetime import UTC, datetime
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import re
import select
import subprocess
import time
from uuid import UUID, uuid4

from fwrouter_api.adapters.metrics_contract import decode_metrics_object, require_metrics_version

_MAX_BYTES = 2 * 1024 * 1024
_MAX_NFT = 8 * 1024 * 1024
_TABLE = "fwrouter_v2"


def _core(resource: str) -> dict:
    # Trusted host transport only. No proxy lookup, redirects or credentials.
    with closing(HTTPConnection("127.0.0.1", 5000, timeout=20 if resource == "native-xray" else 5)) as client:
        client.request("GET", "/api/v2/traffic/" + resource, headers={"Accept": "application/json"})
        with client.getresponse() as response:
            if response.status != 200:
                raise ValueError("Core export unavailable")
            raw = response.read(_MAX_BYTES + 1)
            if len(raw) > _MAX_BYTES or response.length:
                raise ValueError("Invalid Core export size")
    envelope = decode_metrics_object(raw)
    if envelope.get("ok") is not True or not isinstance(envelope.get("data"), dict):
        raise ValueError("Core rejected the read")
    return envelope["data"]


def _nft(*selector: str) -> list:
    argv = ["/usr/sbin/nft", "-j", "-a", "-t", "list", *(selector or ("table", "inet", _TABLE))]
    deadline = time.monotonic() + 5
    with subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, bufsize=0) as process:
        assert process.stdout is not None
        raw = bytearray()
        try:
            while True:
                left = deadline - time.monotonic()
                if left <= 0 or not select.select([process.stdout], [], [], left)[0]:
                    raise TimeoutError("Counter read timed out")
                chunk = process.stdout.read(min(65536, _MAX_NFT + 1 - len(raw)))
                if not chunk:
                    break
                raw.extend(chunk)
                if len(raw) > _MAX_NFT:
                    raise ValueError("Oversized counter read")
            if process.wait(timeout=max(0, deadline - time.monotonic())):
                raise ValueError("Counter read failed")
        finally:
            if process.poll() is None:
                process.kill()
    return decode_metrics_object(bytes(raw))["nftables"]


def _network_epoch() -> str:
    boot = UUID(Path("/proc/sys/kernel/random/boot_id").read_text().strip())
    return f"nft:{boot}:{os.stat('/proc/self/ns/net').st_ino}"


def _identity(data: dict, start: datetime, timestamp: str) -> int:
    require_metrics_version(data)
    revision = data["inventory_revision"]
    observed = datetime.fromisoformat(data[timestamp])
    if (data["complete"] is not True or type(revision) is not int or revision < 0
            or observed.tzinfo is None or not start <= observed <= datetime.now(UTC)):
        raise ValueError("Incomplete or stale inventory")
    return revision


def _number(value: int, *, minimum: int = 0) -> int:
    if type(value) is not int or not minimum <= value < 2**63:
        raise ValueError("Invalid counter or handle")
    return value


def wan_forwarded(family: str, table: str, name: str) -> int:
    """Only an explicitly provisioned named WAN counter qualifies."""
    if family not in ("inet", "ip", "ip6") or not all(
            re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]{0,127}", field) for field in (table, name)):
        raise ValueError("Invalid WAN counter selector")
    rows = [item["counter"] for item in _nft("counter", family, table, name) if "counter" in item]
    if len(rows) != 1 or (rows[0]["family"], rows[0]["table"], rows[0]["name"]) != (family, table, name):
        raise ValueError("Missing or ambiguous WAN counter")
    return _number(rows[0]["bytes"])


DEFAULT_WAN = ("inet", "fw_metrics", "mm_fwd_wan")


def create_wan_counter(iface: str, selector: tuple[str, str, str] = DEFAULT_WAN) -> None:
    """Provision only a known dedicated table without touching existing rules."""
    family, table, name = selector
    if family != "inet" or table != "fw_metrics" or name != "mm_fwd_wan":
        raise ValueError("Unsupported passive WAN counter")
    if iface in (".", "..") or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,15}", iface):
        raise ValueError("Invalid WAN interface")
    # Listing a nonexistent table fails just like a permissions error.
    # Ask for the inventory first. Exclusive creation also fences races.
    tables = {item["table"]["name"] for item in _nft("tables", "inet") if "table" in item}
    if table in tables:
        return
    if "fw_metrics" in tables:
        raise ValueError("Check existing WAN table before provisioning another")
    script = (f"create table inet {table}\n"
              f"add counter inet {table} mm_fwd_wan\n"
              f"add chain inet {table} forward {{ type filter hook forward priority 0; policy accept; }}\n"
              f'add rule inet {table} forward iifname "{iface}" counter name mm_fwd_wan\n'
              f'add rule inet {table} forward oifname "{iface}" counter name mm_fwd_wan\n')
    result = subprocess.run(["/usr/sbin/nft", "-f", "-"], input=script.encode(),
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
    if result.returncode:
        raise ValueError("WAN counter creation failed")


def _nft_samples(bindings: list) -> dict:
    expected = {item["counter_key"]: item for item in bindings}
    if len(expected) != len(bindings):
        raise ValueError("Duplicate counter binding")
    if not expected:
        return {}
    epoch = _network_epoch()
    tables = []
    counters = {}
    references = set()
    for entry in _nft():
        if "table" in entry:
            table = entry["table"]
            if table["family"] == "inet" and table["name"] == _TABLE:
                tables.append(_number(table["handle"], minimum=1))
        if "rule" in entry:
            rule = entry["rule"]
            if rule["family"] == "inet" and rule["table"] == _TABLE:
                for expr in rule["expr"]:
                    ref = expr.get("counter")
                    if isinstance(ref, dict):
                        ref = ref.get("name")
                    if isinstance(ref, str):
                        references.add(ref)
        if "counter" in entry:
            counter = entry["counter"]
            if counter["family"] != "inet" or counter["table"] != _TABLE:
                continue
            key = "nft:counter:" + counter["name"]
            if key in expected:
                if key in counters:
                    raise ValueError("Duplicate named counter")
                counters[key] = counter
    if len(tables) != 1 or counters.keys() != expected.keys():
        raise ValueError("Incomplete counter table")
    samples = {}
    for key, binding in expected.items():
        counter = counters[key]
        direction = binding["direction"]
        if (counter["name"] not in references or direction not in ("rx", "tx")
                or not key.endswith(f"_{binding['path']}_{direction}")):
            raise ValueError("Unbound or mismatched counter")
        value = _number(counter["bytes"])
        handle = _number(counter["handle"], minimum=1)
        samples[key] = {"counter_key": key, "subject_id": binding["subject_id"], "path": binding["path"],
                        "rx_bytes": value if direction == "rx" else 0, "tx_bytes": value if direction == "tx" else 0,
                        "metadata": {"counter_epoch": f"{epoch}:{tables[0]}:{handle}"}}
    return samples


def _collect() -> dict:
    start = datetime.now(UTC)
    inventory = _core("native-bindings")
    revision = _identity(inventory, start, "sampled_at")
    bindings, clients = inventory["bindings"], inventory["client_counters"]
    if not isinstance(bindings, list) or not isinstance(clients, dict) or len(bindings) + len(clients) > 4096:
        raise ValueError("Invalid counter inventory")
    sampled = datetime.now(UTC)
    samples = _nft_samples(bindings)
    if clients:
        native = _core("native-xray")
        if (_identity(native, sampled, "collected_at") != revision or native["enabled"] is not True
                or not isinstance(native["traffic_samples"], list) or len(native["traffic_samples"]) != len(clients)):
            raise ValueError("Incomplete client inventory")
        for row in native["traffic_samples"]:
            key = row["counter_key"]
            binding = clients[key]
            if (key in samples or binding["subject_id"] != row["subject_id"]
                    or binding["path"] != row["path"] or binding["source"] != row["metadata"]["source"]):
                raise ValueError("Unexpected client counter")
            samples[key] = {"counter_key": key, "subject_id": binding["subject_id"], "path": binding["path"],
                            "rx_bytes": _number(row["rx_bytes"]), "tx_bytes": _number(row["tx_bytes"]),
                            "metadata": {"counter_epoch": row["metadata"]["counter_epoch"]}}
    for key, row in samples.items():
        if (row["path"] not in ("direct", "vpn", "blocked")
                or any(not isinstance(value, str) or not value.isprintable() or not value.strip() or len(value) > size
                       for value, size in ((key, 512), (row["subject_id"], 256), (row["metadata"]["counter_epoch"], 256)))):
            raise ValueError("Invalid counter identity")
    closing_inventory = _core("native-bindings")
    if (_identity(closing_inventory, sampled, "sampled_at") != revision
            or closing_inventory["bindings"] != bindings or closing_inventory["client_counters"] != clients
            or (datetime.now(UTC) - start).total_seconds() > 40):
        raise ValueError("Inventory changed during collection")
    result = {"schema_version": 1, "source": "fw_metrics", "source_complete": True, "status": "ok",
              "inventory_revision": revision, "sampled_at": sampled.isoformat(), "snapshot_id": uuid4().hex,
              "traffic_samples": [samples[key] for key in sorted(samples)]}
    if len(json.dumps(result, separators=(",", ":")).encode()) > _MAX_BYTES:
        raise ValueError("Complete snapshot exceeds the wire limit")
    return result


def collect() -> dict:
    """Return one complete observation or raise without including private response data."""
    try:
        return _collect()
    except (OSError, HTTPException, subprocess.SubprocessError, KeyError, TypeError, ValueError,
            AttributeError, OverflowError, RecursionError):
        raise ValueError("Host counter snapshot unavailable") from None
