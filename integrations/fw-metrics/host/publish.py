"""One opt-in host sampling pass. Never modifies routing or controller state."""
from __future__ import annotations

import argparse
from datetime import UTC, datetime
import fcntl
import json
import os
from pathlib import Path
import stat
import sys
import tempfile

if __name__ == "__main__":
    # Resolve the selected release once, even during an atomic component update.
    project = Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(project), str(project.parents[1] / "backend")]

from dns_inputs import dnsmasq_journal
from fwrouter_api.adapters.dns_events_contract import (
    MAX_BATCH_BYTES, MAX_BATCH_EVENTS, decode_dns_events_json, normalize_dns_event,
)
from host import counters, domains
from observations import snapshot

ROOT = Path("/var/lib/fw-metrics-publisher")
INPUT_GID = 65532


def encode(obj: dict) -> bytes:
    return json.dumps(obj, separators=(",", ":"), allow_nan=False).encode()


def atomic(path: Path, payload: bytes, *, shared: bool) -> None:
    if len(payload) > MAX_BATCH_BYTES:
        raise ValueError("Snapshot too large")
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        try:
            out.write(payload)
            if shared:
                os.fchown(out.fileno(), -1, INPUT_GID)
                os.fchmod(out.fileno(), 0o640)
            out.flush()
            os.fsync(out.fileno())
            os.replace(out.name, path)
            directory = os.open(path.parent, os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            Path(out.name).unlink(missing_ok=True)


def publish_domains(root: Path, lease_file: str, port: int | None, journal: bool, now: datetime,
                    connections: list[dict] | None, config: Path | None = None,
                    *, controller_epoch: str | None = None) -> None:
    if port and (connections is None or not controller_epoch):
        raise ValueError("Incomplete controller snapshot")
    mapping = dnsmasq_journal.bindings(lease_file)
    if not any(a <= now < b and subject for windows in mapping.values() for a, b, subject in windows):
        raise ValueError("No active client bindings")
    start = now - domains.WINDOW
    events = domains.journal_queries(start, now, mapping) if journal else []
    state_file = root / "flows.json"
    if port:
        controller_id = domains.controller_identity(port, config)
        try:
            saved = decode_dns_events_json(snapshot(str(state_file))[0])
        except FileNotFoundError:
            saved = {}
        if saved and saved["port"] == port and saved.get("controller_id") == controller_id:
            sampled = datetime.fromisoformat(saved["sampled_at"])
            if sampled >= now:
                raise ValueError("Non-monotonic sampling time")
            if sampled < start:
                saved = {}
        else:
            saved = {}
        continuous = bool(saved) and saved.get("controller_epoch") == controller_epoch
        current, added = domains.flow_deltas(
            connections, mapping, now, saved.get("counters", {}) if continuous else {},
            sampled if continuous else None,
        )
        flows = [row for row in saved.get("events", []) if datetime.fromisoformat(row["observed_at"]) >= start]
        flows.extend(added)
        events.extend(flows)
    if len(events) > MAX_BATCH_EVENTS:
        raise ValueError("Too many domain events")
    lines = []
    for row in events:
        event = normalize_dns_event(row, source="fw_metrics", source_epoch="v1")
        del event["source"], event["source_epoch"]
        lines.append(encode(event))
    payload = b"".join(line + b"\n" for line in lines)
    if len(payload) > MAX_BATCH_BYTES - 1024:
        raise ValueError("Domain snapshot too large")
    if port:
        # Commit counters and pending deltas together. A failed feed rename can
        # replay the identical event IDs without measuring the same bytes twice.
        atomic(state_file, encode({"port": port, "controller_id": controller_id, "controller_epoch": controller_epoch,
                                   "sampled_at": now.isoformat(),
                                   "counters": current, "events": flows}), shared=False)
    atomic(root / "inputs/dns-events.jsonl", payload, shared=True)


def run(args: argparse.Namespace, root: Path) -> int:
    info = root.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o700):
        raise ValueError("Unsafe state directory")
    with (root / "publisher.lock").open("a") as lease:
        fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        target = root / "inputs"
        target.mkdir(mode=0o700, exist_ok=True)
        info = target.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_mode & 0o027):
            raise ValueError("Unsafe input directory")
        os.chown(target, -1, INPUT_GID)
        target.chmod(0o750)
        failed = False
        totals = {}
        # Read the controller once. An invalid DNS binding or journal error
        # must not suppress valid VPN totals for aggregate consumers.
        port = args.mihomo_port or args.mihomo_totals_port
        connections = None
        if port is not None:
            try:
                connections, totals = domains.mihomo_connections(
                    port, config=args.mihomo_config, totals_only=args.mihomo_totals_port is not None)
                if not totals:
                    print("Controller totals unavailable", file=sys.stderr)
                    failed = True
            except Exception:
                print("Controller observation unavailable", file=sys.stderr)
                failed = True
        if args.dnsmasq or args.mihomo_port is not None:
            try:
                publish_domains(root, args.bindings, args.mihomo_port, args.dnsmasq,
                                datetime.now(UTC), connections, args.mihomo_config, controller_epoch=totals.get("vpn_epoch"))
            except Exception:
                # A failed read is not a quiet resolver. Invalidate the positive
                # feed while retaining pending observations for a safe retry.
                feed = target / "dns-events.jsonl"
                if feed.exists():
                    try:
                        atomic(feed, encode({"status": "unavailable"}), shared=True)
                    except OSError:
                        print("Could not invalidate domain feed", file=sys.stderr)
                print("Domain publication failed", file=sys.stderr)
                failed = True
        if args.wan_counter or args.create_wan_counter:
            try:
                selector = tuple(args.wan_counter or counters.DEFAULT_WAN)
                if args.create_wan_counter:
                    counters.create_wan_counter(args.create_wan_counter, selector)
                interface = args.create_wan_counter or args.expected_wan_interface
                value, epoch = counters.wan_forwarded(*selector, iface=interface)
                totals.update(direct_forwarded_bytes=value, direct_epoch=epoch)
            except Exception:
                print("WAN counter unavailable", file=sys.stderr)
                failed = True
        if port is not None or args.wan_counter or args.create_wan_counter:
            try:
                atomic(target / "counters.json", encode(totals), shared=True)
            except OSError:
                print("Aggregate publication failed", file=sys.stderr)
                failed = True
        if args.counters:
            try:
                observation = counters.collect()
            except Exception:
                # Invalidate the previous positive feed without resetting the saved baseline.
                observation = {"schema_version": 1, "source": "fw_metrics",
                               "source_complete": False, "status": "unavailable"}
                print("Counter collection failed", file=sys.stderr)
                failed = True
            try:
                atomic(target / "traffic.json", encode(observation), shared=True)
            except OSError:
                print("Counter publication failed", file=sys.stderr)
                failed = True
        return int(failed)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--counters", action="store_true")
    parser.add_argument("--dnsmasq", action="store_true")
    parser.add_argument("--wan-counter", nargs=3, metavar=("FAMILY", "TABLE", "NAME"))
    parser.add_argument("--create-wan-counter", metavar="IFACE")
    parser.add_argument("--expected-wan-interface", metavar="IFACE",
                        help="Require both directions of an existing WAN counter on this interface")
    parser.add_argument("--mihomo-port", type=int)
    parser.add_argument("--mihomo-totals-port", type=int)
    parser.add_argument("--mihomo-config", type=Path)
    parser.add_argument("--print-counters", action="store_true")
    parser.add_argument("--check-counters", action="store_true",
                        help="Check client counters and optional aggregate sources without writing files")
    parser.add_argument("--expected-bindings-sha256", help="Require a reviewed inventory for --check-counters")
    parser.add_argument("--bindings", default="/etc/fw-metrics/bindings.jsonl")
    args = parser.parse_args()
    if args.mihomo_port is not None and not 1 <= args.mihomo_port <= 65535:
        parser.error("Invalid controller port")
    if args.mihomo_totals_port is not None and not 1 <= args.mihomo_totals_port <= 65535:
        parser.error("Invalid controller port")
    if args.mihomo_port is not None and args.mihomo_totals_port is not None:
        parser.error("--mihomo-port and --mihomo-totals-port are mutually exclusive")
    if args.mihomo_config and args.mihomo_port is None and args.mihomo_totals_port is None:
        parser.error("Specify the controller port")
    if args.expected_wan_interface is not None:
        if not args.wan_counter or args.create_wan_counter is not None or args.print_counters:
            parser.error("--expected-wan-interface requires an existing --wan-counter")
        if not args.expected_wan_interface:
            parser.error("Expected a non-empty WAN interface")
    if args.expected_bindings_sha256 is not None and not args.check_counters:
        parser.error("--expected-bindings-sha256 requires --check-counters")
    if args.check_counters:
        if args.print_counters or args.create_wan_counter or args.dnsmasq or args.mihomo_port or args.counters:
            parser.error("--check-counters cannot be combined with publication or provisioning")
        report = counters.check_counters(args.expected_bindings_sha256)
        if args.wan_counter:
            try:
                counters.wan_forwarded(*args.wan_counter, iface=args.expected_wan_interface)
                report["wan_ready"] = True
            except Exception:
                report["wan_ready"] = False
        if args.mihomo_totals_port:
            try:
                _, totals = domains.mihomo_connections(
                    args.mihomo_totals_port, config=args.mihomo_config, totals_only=True)
                report["vpn_ready"] = bool(totals)
            except Exception:
                report["vpn_ready"] = False
        report["ok"] = report["ok"] and report.get("wan_ready", True) and report.get("vpn_ready", True)
        print(json.dumps(report, sort_keys=True))
        return int(not report["ok"])
    if args.print_counters:
        try:
            print(json.dumps(counters.collect(), separators=(",", ":"), allow_nan=False))
            return 0
        except Exception:
            print("Counter snapshot unavailable", file=sys.stderr)
            return 1
    if not (args.counters or args.dnsmasq or args.mihomo_port is not None or args.mihomo_totals_port is not None or args.wan_counter or args.create_wan_counter):
        parser.error("Choose at least one source")
    try:
        return run(args, ROOT)
    except (OSError, ValueError):
        print("Publisher state unavailable", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
