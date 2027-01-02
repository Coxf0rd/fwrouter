"""Read client and aggregate counters. Passive WAN provisioning is opt-in."""
from __future__ import annotations

from contextlib import closing
from datetime import UTC, datetime
import hashlib
from ipaddress import ip_address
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
    argv = ["/usr/sbin/nft", "-j", "-a", "-n", "-t", "list", *(selector or ("table", "inet", _TABLE))]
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


def wan_forwarded(family: str, table: str, name: str, *, iface: str | None = None) -> tuple[int, str]:
    """Only an explicitly provisioned named WAN counter qualifies."""
    if family not in ("inet", "ip", "ip6") or not all(
            re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]{0,127}", field) for field in (table, name)):
        raise ValueError("Invalid WAN counter selector")
    entries = _nft("table", family, table)
    rows = [item["counter"] for item in entries if "counter" in item and item["counter"]["name"] == name]
    if len(rows) != 1 or (rows[0]["family"], rows[0]["table"], rows[0]["name"]) != (family, table, name):
        raise ValueError("Missing or ambiguous WAN counter")
    hooks = {chain["name"] for entry in entries if (chain := entry.get("chain"))
             and chain["family"] == family and chain["table"] == table and chain.get("hook") == "forward"}
    interfaces = {"iifname": set(), "oifname": set()}
    for entry in entries:
        rule = entry.get("rule")
        if not rule or rule["family"] != family or rule["table"] != table:
            continue
        for ref, conditions in _references(rule):
            if ref != name:
                continue
            if rule["chain"] not in hooks or len(conditions) != 1:
                raise ValueError("Invalid WAN forwarding rule")
            key = conditions[0]["match"]["left"]["meta"]["key"]
            if key not in interfaces:
                raise ValueError("Ambiguous WAN direction")
            for value in _members(_match(conditions[0], {"meta": {"key": key}})):
                if not isinstance(value, str) or not value or "*" in value or value in interfaces[key]:
                    raise ValueError("Ambiguous WAN interface")
                interfaces[key].add(value)
    observed = interfaces["iifname"]
    if (not observed or interfaces["oifname"] != observed or iface is not None and observed != {iface}):
        raise ValueError("Incomplete WAN forwarding coverage")
    tables = [entry["table"] for entry in entries if "table" in entry
              and entry["table"]["family"] == family and entry["table"]["name"] == table]
    if len(tables) != 1:
        raise ValueError("Ambiguous WAN counter generation")
    identity = [_network_epoch(), family, table, name, _number(tables[0]["handle"], minimum=1),
                _number(rows[0]["handle"], minimum=1), sorted(observed)]
    return _number(rows[0]["bytes"]), hashlib.sha256(json.dumps(identity).encode()).hexdigest()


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
    script = (f"create table inet {table}\n"
              f"add counter inet {table} mm_fwd_wan\n"
              f"add chain inet {table} forward {{ type filter hook forward priority 0; policy accept; }}\n"
              f'add rule inet {table} forward iifname "{iface}" counter name mm_fwd_wan\n'
              f'add rule inet {table} forward oifname "{iface}" counter name mm_fwd_wan\n')
    result = subprocess.run(["/usr/sbin/nft", "-f", "-"], input=script.encode(),
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
    if result.returncode:
        raise ValueError("WAN counter creation failed")


_CHAINS = {
    ("direct", "tx"): {"fwrouter_direct"},
    ("direct", "rx"): {"forward"},
    ("vpn", "tx"): {"fwrouter_vpn", "fwrouter_vpn_full"},
    ("vpn", "rx"): {"output"},
}


def _references(rule: dict):
    for index, expr in enumerate(rule["expr"]):
        ref = expr.get("counter")
        if isinstance(ref, dict):
            ref = ref.get("name")
        if isinstance(ref, str):
            yield ref, rule["expr"][:index]


def _match(expr: dict, left: dict, op: str = "=="):
    match = expr["match"]
    right = match["right"]
    if match["left"] != left or (match["op"] != op and not (
            op == "==" and match["op"] == "in" and isinstance(right, dict) and "set" in right)):
        raise ValueError("Unexpected counter condition")
    return right


def _members(value):
    return value["set"] if isinstance(value, dict) else [value]


def _check_reference(binding: dict, chain: str, conditions: list) -> tuple[str, int | None]:
    path, direction = binding["path"], binding["direction"]
    if chain not in _CHAINS[path, direction] or not conditions:
        raise ValueError("Counter in wrong chain or without matcher")
    field = "saddr" if direction == "tx" else "daddr"
    protocol = conditions[-1]["match"]["left"]["payload"]["protocol"]
    version = {"ip": 4, "ip6": 6}[protocol]
    addresses = set()
    for raw in _members(_match(conditions[-1], {"payload": {"protocol": protocol, "field": field}})):
        if not isinstance(raw, str) or "%" in raw or ip_address(raw).version != version:
            raise ValueError("Wrong address family")
        addresses.add(str(ip_address(raw)))
    digest = hashlib.sha256(",".join(sorted(addresses)).encode("ascii")).hexdigest()
    if not addresses or digest != binding["address_digest"]:
        raise ValueError("Counter address coverage changed")
    guards = conditions[:-1]
    if chain != "output":
        if guards:
            raise ValueError("Restricted counter coverage")
        return chain, None
    if len(guards) not in (1, 2, 3):
        raise ValueError("Invalid VPN return path")
    marked = len(guards) == 1
    mark = _match(guards[0], {"meta": {"key": "mark"}}, "==" if marked else "!=")
    if isinstance(mark, str):
        mark = int(mark, 0)
    _number(mark, minimum=1)
    if marked:
        return "marked", mark
    # nft may omit the redundant l4proto test before a typed sport test.
    transport = guards[-1]["match"]["left"]["payload"]["protocol"]
    if transport not in ("tcp", "udp"):
        raise ValueError("Unexpected return protocol")
    if len(guards) == 3 and _match(guards[1], {"meta": {"key": "l4proto"}}) not in (
            transport, 6 if transport == "tcp" else 17):
        raise ValueError("Conflicting return protocol")
    ports = _members(_match(guards[-1], {"payload": {"protocol": transport, "field": "sport"}}))
    if not ports or any(type(port) is not int or not 1 <= port <= 65535 for port in ports):
        raise ValueError("Invalid return ports")
    return transport, mark


def _nft_samples(bindings: list, report: dict) -> dict:
    expected = {item["counter_key"]: item for item in bindings}
    if len(expected) != len(bindings):
        raise ValueError("Duplicate counter binding")
    if not expected:
        return {}
    identities = {}
    for key, binding in expected.items():
        path, direction = binding["path"], binding["direction"]
        suffix = f"_{path}_{direction}"
        if (path, direction) not in _CHAINS or not key.startswith("nft:counter:cnt_") or not key.endswith(suffix):
            raise ValueError("Invalid counter identity")
        identity = key.removesuffix(suffix), binding["address_digest"]
        if identities.setdefault(binding["subject_id"], identity) != identity:
            raise ValueError("Inconsistent subject bindings")
    if len(expected) != len(identities) * len(_CHAINS):
        raise ValueError("Missing subject counters")
    epoch = _network_epoch()
    tables = []
    counters = {}
    references = {key: set() for key in expected}
    marks = set()
    for entry in _nft():
        if "table" in entry:
            table = entry["table"]
            if table["family"] == "inet" and table["name"] == _TABLE:
                tables.append(_number(table["handle"], minimum=1))
        if "rule" in entry:
            rule = entry["rule"]
            if rule["family"] == "inet" and rule["table"] == _TABLE:
                for ref, conditions in _references(rule):
                    key = "nft:counter:" + ref
                    if key not in expected:
                        continue
                    branch, mark = _check_reference(expected[key], rule["chain"], conditions)
                    if branch in references[key]:
                        raise ValueError("Duplicate counter rule")
                    references[key].add(branch)
                    if mark is not None:
                        marks.add(mark)
        if "counter" in entry:
            counter = entry["counter"]
            if counter["family"] != "inet" or counter["table"] != _TABLE:
                continue
            key = "nft:counter:" + counter["name"]
            if key in expected:
                if key in counters:
                    raise ValueError("Duplicate named counter")
                counters[key] = counter
    report["nft_matched"] = len(counters)
    if len(tables) != 1 or counters.keys() != expected.keys() or len(marks) != 1:
        raise ValueError("Incomplete counter table")
    samples = {}
    for key, binding in expected.items():
        counter = counters[key]
        direction = binding["direction"]
        required = _CHAINS[binding["path"], direction]
        if "output" in required:
            required = {"marked", "tcp", "udp"}
        if references[key] != required:
            raise ValueError("Unbound or mismatched counter")
        value = _number(counter["bytes"])
        handle = _number(counter["handle"], minimum=1)
        samples[key] = {"counter_key": key, "subject_id": binding["subject_id"], "path": binding["path"],
                        "rx_bytes": value if direction == "rx" else 0, "tx_bytes": value if direction == "tx" else 0,
                        "metadata": {"counter_epoch": f"{epoch}:{tables[0]}:{handle}"}}
    return samples


def bindings_digest(inventory: dict) -> str:
    """Bind the intended counter owners and addresses, excluding volatile sample metadata."""
    bindings = sorted(inventory["bindings"], key=lambda item: item["counter_key"])
    payload = json.dumps([bindings, inventory["client_counters"]], sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode()).hexdigest()


def _collect(report: dict, expected_bindings: str | None = None) -> dict:
    report["stage"] = "core_bindings"
    start = datetime.now(UTC)
    inventory = _core("native-bindings")
    revision = _identity(inventory, start, "sampled_at")
    bindings, clients = inventory["bindings"], inventory["client_counters"]
    if not isinstance(bindings, list) or not isinstance(clients, dict) or len(bindings) + len(clients) > 4096:
        raise ValueError("Invalid counter inventory")
    if any(not isinstance(item.get("address_digest"), str)
           or not re.fullmatch(r"[a-f0-9]{64}", item["address_digest"]) for item in bindings):
        raise ValueError("Missing address identity")
    report.update(nft_expected=len(bindings), clients_expected=len(clients))
    if expected_bindings is not None and bindings_digest(inventory) != expected_bindings:
        report["stage"] = "bindings_changed"
        raise ValueError("Counter inventory differs from the reviewed snapshot")
    report["stage"] = "nft_rules"
    sampled = datetime.now(UTC)
    samples = _nft_samples(bindings, report)
    if clients:
        report["stage"] = "client_counters"
        runtime_start = datetime.now(UTC)
        native = _core("native-xray")
        if (_identity(native, runtime_start, "collected_at") != revision or native["enabled"] is not True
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
    report["stage"] = "inventory_readback"
    closing_start = datetime.now(UTC)
    closing_inventory = _core("native-bindings")
    if (_identity(closing_inventory, closing_start, "sampled_at") != revision
            or closing_inventory["bindings"] != bindings or closing_inventory["client_counters"] != clients
            or (datetime.now(UTC) - start).total_seconds() > 40):
        raise ValueError("Inventory changed during collection")
    result = {"schema_version": 1, "source": "fw_metrics", "source_complete": True, "status": "ok",
              "inventory_revision": revision, "sampled_at": sampled.isoformat(), "snapshot_id": uuid4().hex,
              "traffic_samples": [samples[key] for key in sorted(samples)]}
    if len(json.dumps(result, separators=(",", ":")).encode()) > _MAX_BYTES:
        raise ValueError("Complete snapshot exceeds the wire limit")
    return result


_READ_ERRORS = (OSError, HTTPException, subprocess.SubprocessError, KeyError, TypeError, ValueError,
                AttributeError, OverflowError, RecursionError)


def check_counters(expected_bindings: str | None = None) -> dict:
    """Exercise the real collector without publishing identities or observations."""
    report = {"ok": False}
    try:
        observation = _collect(report, expected_bindings)
    except _READ_ERRORS:
        return report
    report.update(ok=True, stage="complete", samples=len(observation["traffic_samples"]),
                  inventory_revision=observation["inventory_revision"])
    return report


def collect() -> dict:
    """Return one complete observation or raise without including private response data."""
    try:
        return _collect({})
    except _READ_ERRORS:
        raise ValueError("Host counter snapshot unavailable") from None
