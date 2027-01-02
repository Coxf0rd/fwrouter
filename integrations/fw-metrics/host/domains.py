"""Read bounded resolver and connection observations on the host."""
from __future__ import annotations

from datetime import datetime, timedelta
from hashlib import sha256
from http.client import HTTPConnection
import io
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile

from dns_inputs import dnsmasq_journal as journal
from fwrouter_api.adapters.dns_events_contract import (
    MAX_BATCH_BYTES, MAX_BATCH_EVENTS, MAX_COUNTER,
    OBSERVATION_WINDOW_SECONDS, decode_dns_events_json, normalize_timestamp,
)
from observations import snapshot

WINDOW = timedelta(seconds=OBSERVATION_WINDOW_SECONDS)


def journal_queries(start: datetime, end: datetime, mapping: dict) -> list[dict]:
    # Read a bounded window including replies. Filtering here distinguishes
    # a quiet resolver from a journal command failure.
    with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as diagnostics:
        subprocess.run([
            "/usr/bin/journalctl", "--no-pager", "--output=json",
            "--output-fields=MESSAGE,_COMM", "_COMM=dnsmasq",
            f"--since=@{start.timestamp():.6f}", f"--until=@{end.timestamp():.6f}",
            "--lines=" + str(MAX_BATCH_EVENTS + 1),
        ], check=True, stdout=output, stderr=diagnostics, timeout=6)
        if diagnostics.tell():
            raise ValueError("Journal access or coverage could not be established")
        output.seek(0)
        data = output.read(MAX_BATCH_BYTES + 1)
    if len(data) > MAX_BATCH_BYTES:
        raise ValueError("Journal exceeds byte limit")
    lines = data.splitlines()
    if len(lines) > MAX_BATCH_EVENTS:
        raise ValueError("Journal exceeds record limit")
    records = [decode_dns_events_json(line) for line in lines]
    rows = journal.events([r for r in records if "query[" in r["MESSAGE"]],
                          mapping=mapping, skip_unbound=True)
    return [row for row in rows if start <= datetime.fromisoformat(row["observed_at"]) <= end]


_CONFIG_OWNER = 0


def _config_identity(path: Path) -> tuple:
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("Invalid controller config path")
    for parent in reversed(path.parents):
        info = parent.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid not in (0, _CONFIG_OWNER)
                or (info.st_mode & 0o022 and not (info.st_uid == 0 and info.st_mode & stat.S_ISVTX))):
            raise ValueError("Unsafe controller config directory")
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != _CONFIG_OWNER or info.st_nlink != 1
            or stat.S_IMODE(info.st_mode) not in (0o400, 0o600)):
        raise ValueError("Unsafe controller config")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _generated_secret(path: Path, port: int) -> str:
    """Only the two unindented, simple scalars emitted by the generated config."""
    raw, _ = snapshot(str(path), limit=20 * 1024 * 1024)
    fields = {}
    for line in io.BytesIO(raw):
        key, sep, value = line.partition(b":")
        key = key.rstrip()
        if key.strip(b"'\"") not in (b"secret", b"external-controller"):
            continue
        if key not in (b"secret", b"external-controller") or key in fields or not sep or len(value) > 4096:
            raise ValueError("Ambiguous controller settings")
        scalar = value.strip().decode("ascii")
        if scalar.startswith('"'):
            scalar = json.loads(scalar)
        elif scalar.startswith("'") and scalar.endswith("'") and len(scalar) >= 2:
            scalar = scalar[1:-1].replace("''", "'")
        elif not re.fullmatch(r"[a-zA-Z0-9_./:+@=-]+", scalar):
            raise ValueError("Unsupported controller scalar")
        fields[key] = scalar
    if fields.get(b"external-controller") != f"127.0.0.1:{port}":
        raise ValueError("Controller address mismatch")
    return fields.get(b"secret", "")


def _controller_generation(port: int) -> str | None:
    """Identify the configured local listener without storing process details."""
    local = f"0100007F:{port:04X}"
    try:
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        with Path("/proc/self/net/tcp").open(encoding="ascii") as sockets:
            listeners = [fields[9] for line in sockets if len(fields := line.split()) >= 10
                         and fields[1] == local and fields[3] == "0A"]
    except OSError:
        return None
    if not boot or len(listeners) != 1 or not listeners[0].isdigit() or listeners[0] == "0":
        return None
    return _digest(boot, port, listeners[0])


def mihomo_connections(port: int, *, config: Path | None = None, totals_only: bool = False) -> tuple[list[dict], dict]:
    """The host alone has access to the controller credential."""
    if config is None:
        token, _ = snapshot(str(Path(os.environ["CREDENTIALS_DIRECTORY"]) / "mihomo-token"), limit=4096)
        secret = token.decode("ascii").strip()
    else:
        identity = _config_identity(config)
        secret = _generated_secret(config, port)
        if _config_identity(config) != identity:
            raise ValueError("Controller config changed")
    if not secret or not secret.isascii() or not secret.isprintable() or not 1 <= port <= 65535:
        raise ValueError("Invalid controller settings")
    generation = _controller_generation(port)
    client = HTTPConnection("127.0.0.1", port, timeout=4)
    try:
        client.request("GET", "/connections", headers={"Authorization": "Bearer " + secret})
        response = client.getresponse()
        if response.status != 200:
            raise ValueError("Controller unavailable")
        payload = decode_dns_events_json(response.read(MAX_BATCH_BYTES + 1))
    finally:
        client.close()
    if config is not None and _config_identity(config) != identity:
        raise ValueError("Controller config changed")
    totals = {}
    rx, tx = payload.get("downloadTotal"), payload.get("uploadTotal")
    if (generation and generation == _controller_generation(port)
            and all(type(n) is int and 0 <= n < 2**64 for n in (rx, tx))):
        totals = {"vpn_download_bytes": rx, "vpn_upload_bytes": tx, "vpn_epoch": generation}
    if totals_only:
        if not totals:
            raise ValueError("Missing or invalid aggregate counters")
        return [], totals
    rows = payload["connections"]
    if not isinstance(rows, list) or len(rows) > MAX_BATCH_EVENTS:
        raise ValueError("Invalid connection snapshot")
    return rows, totals


def controller_identity(port: int, config: Path | None = None) -> str:
    # systemd recreates the credential file on every oneshot invocation.
    # Its inode and mtime cannot identify a controller across samples.
    return _digest(port, str(config) if config else "systemd")


def _digest(*parts) -> str:
    return sha256(json.dumps(parts, separators=(",", ":")).encode()).hexdigest()


def flow_deltas(rows: list[dict], mapping: dict, now: datetime, previous: dict,
                previous_at: datetime | None = None) -> tuple[dict, list[dict]]:
    current, events = {}, []
    identifiers = set()
    for row in rows:
        meta = row["metadata"]
        # SNI may be an ECH cover name. One multiplexed connection may also
        # carry multiple origins. Keep its measured bytes under the client.
        if not meta.get("sourceIP"):
            continue
        try:
            started = datetime.fromisoformat(normalize_timestamp(row["start"]))
            address = str(journal.client_address(meta["sourceIP"]))
            first, _, subject = journal.lookup(mapping, address, now)
        except (KeyError, ValueError):
            continue
        if not first <= started <= now:
            continue  # The connection predates this client's lease.
        identifier = row["id"]
        rx, tx = row["download"], row["upload"]
        if (not isinstance(identifier, str) or not identifier or len(identifier) > 256
                or any(type(n) is not int or not 0 <= n < 2**63 for n in (rx, tx))):
            raise ValueError("Invalid flow counter")
        if identifier in identifiers:
            raise ValueError("Duplicate connection")
        identifiers.add(identifier)
        key = _digest(identifier, started.isoformat(), address, subject)
        current[key] = [rx, tx]
        old = previous.get(key)
        if old is None and previous_at is not None and previous_at < started <= now:
            # A new connection began wholly after the previous observation.
            old = (0, 0)
        if not old or rx < old[0] or tx < old[1]:
            continue
        delta = rx - old[0] + tx - old[1]
        if delta > MAX_COUNTER:
            raise ValueError("Oversized connection delta")
        if delta == 0:
            continue  # Avoid filling the event window with idle connections.
        events.append({
            "kind": "flow", "queries": 0, "subject_id": subject, "domain": None,
            "domain_attribution": "unverified",
            "event_id": "flow:" + _digest(key, old, rx, tx, now.isoformat()),
            "observed_at": now.isoformat(), "traffic_attribution": "measured",
            "traffic_bytes": delta,
        })
    return current, events
