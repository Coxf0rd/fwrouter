from __future__ import annotations

import asyncio
import fcntl
import json
import logging
import os
import re
import socket
import sqlite3
import tempfile
import time
from collections import deque
from contextlib import asynccontextmanager, closing, contextmanager
from datetime import UTC, datetime
from threading import Lock
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import FastAPI, HTTPException, Response
from starlette.middleware.trustedhost import TrustedHostMiddleware

import client_metrics
import periods
from dns_inputs import dns_payload
from fwrouter_api.adapters.metrics_contract import decode_metrics_object
from observations import runtime_counters, snapshot

LOG = logging.getLogger("fw_metrics")
HOST_PROC = os.environ.get("HOST_PROC", "/proc")
HOST_SYS = os.environ.get("HOST_SYS", "/sys")
RUNTIME_COUNTERS_FILE = os.environ.get("RUNTIME_COUNTERS_FILE", "")
RUNTIME_MAX_AGE = float(os.environ.get("RUNTIME_MAX_AGE_SECONDS", "120"))
if not 0 < RUNTIME_MAX_AGE <= 120:
    raise ValueError("Invalid runtime counter expiry")
STATE_FILE = os.environ.get("STATS_FILE", "/data/state.json")
HISTORY_FILE = os.environ.get("HISTORY_FILE", "/data/history.sqlite3")
STATE_SAVE_INTERVAL = max(5.0, float(os.environ.get("STATE_SAVE_INTERVAL", "30")))
HISTORY_FLUSH_INTERVAL = max(60.0, float(os.environ.get("HISTORY_FLUSH_INTERVAL", "300")))
SAMPLE_INTERVAL = max(1.0, float(os.environ.get("SAMPLE_INTERVAL", "5")))
SMOOTHING_SECONDS = max(SAMPLE_INTERVAL, float(os.environ.get("SMOOTHING_SECONDS", "60")))
WAN_IFACES = list(dict.fromkeys(s.strip() for s in os.environ.get("WAN_IFACES", "").split(",") if s.strip()))
LOCAL_TZ = ZoneInfo(os.environ.get("METRICS_TZ", "UTC"))

_lock = Lock()
_samples: deque[dict[str, Any]] = deque(maxlen=max(2, int(SMOOTHING_SECONDS / SAMPLE_INTERVAL) + 2))
_previous_cpu: tuple[int, int] | None = None
_previous_net: tuple[float, dict[str, tuple[int, int]]] | None = None
_last_save = -STATE_SAVE_INTERVAL
_history_lock = Lock()
_storage_ok = True
_last_history_bucket: str | None = None
_last_history_flush = 0.0
_last_prune_day: str | None = None
_last_snapshot: dict[str, Any] = {"ts": None, "status": "warming", "current": {}}


def _now() -> datetime:
    return datetime.now(LOCAL_TZ)


def _empty_state(month: str | None = None) -> dict[str, Any]:
    now = _now()
    return {
        "schema": 1,
        "month": month or now.strftime("%Y-%m"),
        "collection_started_at": now.isoformat(),
        "wan_rx_bytes": 0,
        "wan_tx_bytes": 0,
        "direct_forwarded_bytes": 0,
        "vpn_download_bytes": 0,
        "vpn_upload_bytes": 0,
        "last": {},
        "availability": {"wan": False, "direct": False, "vpn": False},
        "quality": {"wan": "warming", "direct": "warming", "vpn": "warming"},
    }


_state = _empty_state()


def _read_text(path: str) -> str:
    with open(path, "r", encoding="utf-8", errors="replace") as stream:
        return stream.read()


def _read_boot_id() -> str | None:
    try:
        return _read_text(os.path.join(HOST_PROC, "sys/kernel/random/boot_id")).strip() or None
    except OSError:
        return None


def _cpu_counters() -> tuple[int, int] | None:
    try:
        for line in _read_text(os.path.join(HOST_PROC, "stat")).splitlines():
            if line.startswith("cpu "):
                values = [int(value) for value in line.split()[1:]]
                if len(values) < 5:
                    return None
                total = sum(values[:8])
                idle = values[3] + (values[4] if len(values) > 4 else 0)
                return total, idle
    except (OSError, ValueError):
        return None
    return None


def _cpu_percent() -> float | None:
    global _previous_cpu
    counters = _cpu_counters()
    if counters is None:
        _previous_cpu = None
        return None
    prior = _previous_cpu
    _previous_cpu = counters
    if prior is None:
        return None
    delta_total = counters[0] - prior[0]
    delta_idle = counters[1] - prior[1]
    if delta_total <= 0 or delta_idle < 0:
        return None
    return round(max(0.0, min((1.0 - delta_idle / delta_total) * 100.0, 100.0)), 2)


def _load_average() -> dict[str, float] | None:
    try:
        values = _read_text(os.path.join(HOST_PROC, "loadavg")).split()[:3]
        if len(values) != 3:
            return None
        return {"load1": float(values[0]), "load5": float(values[1]), "load15": float(values[2])}
    except (OSError, ValueError):
        return None


def _memory() -> dict[str, float] | None:
    try:
        values: dict[str, float] = {}
        for line in _read_text(os.path.join(HOST_PROC, "meminfo")).splitlines():
            if ":" not in line:
                continue
            key, rest = line.split(":", 1)
            fields = rest.split()
            if fields:
                values[key] = float(fields[0])
        total = values.get("MemTotal")
        available = values.get("MemAvailable")
        if not total or available is None:
            return None
        used = max(total - available, 0.0)
        swap_total = values.get("SwapTotal", 0.0)
        swap_free = values.get("SwapFree", 0.0)
        swap_used = max(swap_total - swap_free, 0.0)
        return {
            "total_mb": round(total / 1024, 2),
            "used_mb": round(used / 1024, 2),
            "available_mb": round(available / 1024, 2),
            "percent": round(used * 100 / total, 2),
            "swap_total_mb": round(swap_total / 1024, 2),
            "swap_used_mb": round(swap_used / 1024, 2),
            "swap_percent": round(swap_used * 100 / swap_total, 2) if swap_total else 0.0,
        }
    except (OSError, ValueError):
        return None


def _disk(path: str) -> dict[str, float] | None:
    try:
        stat = os.statvfs(path)
        total = stat.f_frsize * stat.f_blocks
        free = stat.f_frsize * stat.f_bfree
        available = stat.f_frsize * stat.f_bavail
        if total <= 0:
            return None
        gib = 1024**3
        return {
            "total_gb": round(total / gib, 2),
            "used_gb": round(max(total - free, 0) / gib, 2),
            "avail_gb": round(available / gib, 2),
            "percent": round(max(total - free, 0) * 100 / total, 2),
        }
    except OSError:
        return None


def _package_temperature() -> float | None:
    """Return the CPU package sensor, never the coolest available zone/core."""
    hwmon = os.path.join(HOST_SYS, "class/hwmon")
    try:
        for device in os.listdir(hwmon):
            base = os.path.join(hwmon, device)
            try:
                name = _read_text(os.path.join(base, "name")).strip().lower()
            except OSError:
                continue
            if name != "coretemp":
                continue
            try:
                labels = sorted(os.listdir(base))
            except OSError:
                continue
            for label_path in labels:
                if not re.fullmatch(r"temp\d+_label", label_path):
                    continue
                try:
                    label = _read_text(os.path.join(base, label_path)).strip().lower()
                    if label not in {"package id 0", "package"}:
                        continue
                    input_path = os.path.join(base, label_path.removesuffix("_label") + "_input")
                    value = float(_read_text(input_path).strip()) / 1000.0
                    if 0 < value < 120:
                        return round(value, 2)
                except (OSError, ValueError):
                    continue
    except OSError:
        pass
    # Thermal zone fallback is safe only when the zone identifies as package temp.
    zones = os.path.join(HOST_SYS, "class/thermal")
    try:
        for zone in os.listdir(zones):
            base = os.path.join(zones, zone)
            try:
                zone_type = _read_text(os.path.join(base, "type")).strip().lower()
                if zone_type not in {"x86_pkg_temp", "cpu-thermal", "cpu_thermal"}:
                    continue
                value = float(_read_text(os.path.join(base, "temp")).strip())
                if value > 1000:
                    value /= 1000.0
                if 0 < value < 120:
                    return round(value, 2)
            except (OSError, ValueError):
                continue
    except OSError:
        return None
    return None


def _interfaces() -> dict[str, tuple[int, int]] | None:
    try:
        result: dict[str, tuple[int, int]] = {}
        for line in _read_text(os.path.join(HOST_PROC, "net/dev")).splitlines()[2:]:
            if ":" not in line:
                continue
            name, counters = line.rsplit(":", 1)
            name = name.strip()
            if name not in WAN_IFACES:
                continue
            fields = counters.split()
            if len(fields) < 16 or name in result:
                return None
            rx, tx = int(fields[0]), int(fields[8])
            if not (0 <= rx < 2**64 and 0 <= tx < 2**64):
                return None
            result[name] = (rx, tx)
        if not WAN_IFACES or not all(name in result for name in WAN_IFACES):
            return None
        return result
    except (OSError, ValueError):
        return None


def _wan_rates(now: float, interfaces: dict[str, tuple[int, int]] | None) -> dict[str, float | None]:
    global _previous_net
    if interfaces is None:
        _previous_net = None
        return {"down_mbps": None, "up_mbps": None}
    current = {name: interfaces[name] for name in WAN_IFACES}
    previous = _previous_net
    _previous_net = (now, current)
    if previous is None or now <= previous[0] or previous[1].keys() != current.keys():
        return {"down_mbps": None, "up_mbps": None}
    elapsed = now - previous[0]
    rx_delta = tx_delta = 0
    for name, (rx, tx) in current.items():
        prior_rx, prior_tx = previous[1][name]
        if rx < prior_rx or tx < prior_tx:
            # Growth on a second uplink cannot compensate for a reset.
            return {"down_mbps": None, "up_mbps": None}
        rx_delta += rx - prior_rx
        tx_delta += tx - prior_tx
    return {
        "down_mbps": round(rx_delta * 8 / elapsed / 1_000_000, 3),
        "up_mbps": round(tx_delta * 8 / elapsed / 1_000_000, 3),
    }


def _wan_indexes() -> dict[str, int] | None:
    try:
        return {name: socket.if_nametoindex(name) for name in WAN_IFACES}
    except (OSError, ValueError):
        return None


_RUNTIME_FIELDS = {
    "direct": {"forwarded": "direct_forwarded_bytes"},
    "vpn": {"download": "vpn_download_bytes", "upload": "vpn_upload_bytes"},
}


def _load_state() -> bool:
    global _state
    try:
        data = decode_metrics_object(snapshot(STATE_FILE, limit=64 * 1024)[0])
    except FileNotFoundError:
        return False

    if not isinstance(data, dict) or type(data.get("schema")) is not int or data["schema"] != 1:
        raise ValueError("Invalid traffic state schema")
    month = _now().strftime("%Y-%m")
    saved_month = data.get("month")
    if (not isinstance(saved_month, str) or not re.fullmatch(r"[0-9]{4}-(0[1-9]|1[0-2])", saved_month)
            or saved_month > month):
        raise ValueError("Invalid or future traffic state month")
    clean = _empty_state(saved_month)
    if "archive_id" in data:
        if not isinstance(data["archive_id"], str) or not re.fullmatch("[0-9a-f]{32}", data["archive_id"]):
            raise ValueError("Invalid archive identity")
        clean["archive_id"] = data["archive_id"]
    started = data.get("collection_started_at")
    if not isinstance(started, str) or datetime.fromisoformat(started).tzinfo is None:
        raise ValueError("Invalid traffic start time")
    clean["collection_started_at"] = started
    for key in ("wan_rx_bytes", "wan_tx_bytes", "direct_forwarded_bytes", "vpn_download_bytes", "vpn_upload_bytes"):
        value = data.get(key)
        if type(value) is not int or value < 0:
            raise ValueError("Invalid traffic totals")
        clean[key] = value
    last = data.get("last")
    if isinstance(last, dict):
        clean["last"] = {"boot_id": last.get("boot_id")}
        for name, fields in _RUNTIME_FIELDS.items():
            entry = last.get(name)
            if (isinstance(entry, dict) and isinstance(entry.get("epoch"), str)
                    and re.fullmatch("[0-9a-f]{64}", entry["epoch"])
                    and isinstance(entry.get("sampled"), str)
                    and datetime.fromisoformat(entry["sampled"]).tzinfo is not None
                    and all(type(entry.get(k)) is int and 0 <= entry[k] < 2**64 for k in fields)):
                clean["last"][name] = entry
        indexes = last.get("wan_indexes")
        if isinstance(indexes, dict) and all(type(i) is int and i > 0 for i in indexes.values()):
            clean["last"]["wan_indexes"] = indexes
        wan = last.get("wan")
        if isinstance(wan, dict) and all(
            isinstance(pair, list) and len(pair) == 2 and all(type(n) is int and n >= 0 for n in pair)
            for pair in wan.values()
        ):
            clean["last"]["wan"] = wan
    for key in ("availability", "quality"):
        value = data.get(key)
        if isinstance(value, dict):
            expected = bool if key == "availability" else str
            clean[key].update({name: item for name, item in value.items() if name in clean[key] and type(item) is expected})
    pending = data.get("pending_minute")
    if pending is not None:
        if (not isinstance(pending, dict) or type(pending.get("sample_ts")) is not int
                or not isinstance(pending.get("sampled_at"), str)):
            raise ValueError("Invalid pending history minute")
        sampled = datetime.fromisoformat(pending["sampled_at"])
        if (sampled.tzinfo is None or sampled.timestamp() != pending["sample_ts"]
                or sampled.strftime("%Y-%m") != saved_month):
            raise ValueError("Pending history minute does not match checkpoint")
        clean["pending_minute"] = pending
    # On a cold start in a later month, close the previous checkpoint
    # before replacing it, just as on a running month transition.
    _state = clean
    return True


def _save_state(now_mono: float, *, force: bool = False) -> None:
    global _last_save
    if not force and now_mono - _last_save < STATE_SAVE_INTERVAL:
        return
    directory = os.path.dirname(STATE_FILE) or "."
    os.makedirs(directory, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=directory, delete=False) as stream:
        try:
            json.dump(_state, stream, separators=(",", ":"), sort_keys=True, allow_nan=False)
            stream.flush()
            if os.fstat(stream.fileno()).st_size > 64 * 1024:
                raise ValueError("Traffic checkpoint exceeds the restore limit")
            os.fsync(stream.fileno())
            os.replace(stream.name, STATE_FILE)
        finally:
            if os.path.exists(stream.name):
                os.unlink(stream.name)
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    _last_save = now_mono


def _monthly_record(state: dict[str, Any]) -> dict[str, Any]:
    availability = state.get("availability", {})
    return {
        "month": state.get("month"),
        "collection_started_at": state.get("collection_started_at"),
        "total_rx_bytes": state.get("wan_rx_bytes", 0),
        "total_tx_bytes": state.get("wan_tx_bytes", 0),
        "direct_forwarded_bytes": state.get("direct_forwarded_bytes", 0),
        "vpn_download_bytes": state.get("vpn_download_bytes", 0),
        "vpn_upload_bytes": state.get("vpn_upload_bytes", 0),
        "total_available": bool(availability.get("wan")),
        "direct_available": bool(availability.get("direct")),
        "vpn_available": bool(availability.get("vpn")),
        "quality": json.dumps(state.get("quality", {}), separators=(",", ":"), sort_keys=True),
    }


def _history_db() -> sqlite3.Connection:
    directory = os.path.dirname(HISTORY_FILE) or "."
    os.makedirs(directory, exist_ok=True)
    connection = sqlite3.connect(HISTORY_FILE, timeout=5.0)
    connection.execute("PRAGMA busy_timeout=5000")
    connection.execute("PRAGMA synchronous=FULL")
    connection.execute("PRAGMA wal_autocheckpoint=500")
    return connection


_clients = client_metrics.ClientMetrics(os.getenv("CLIENT_TRAFFIC_FILE"), _history_db)


@contextmanager
def _writer_lock():
    # A second instance can otherwise replace a newer checkpoint even
    # though SQLite serializes individual transactions.
    directory = os.path.dirname(HISTORY_FILE) or "."
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def _init_history_db(*, state_loaded: bool) -> None:
    required = os.environ.get("FW_METRICS_REQUIRE_IMPORT", "")
    if required not in ("", "core", "host", "both"):
        raise ValueError("Invalid required migration source")
    archive_id = _state.get("archive_id") if state_loaded else None
    if (required or archive_id) and not os.path.isfile(HISTORY_FILE):
        raise ValueError("Required imported volume missing")
    with closing(_history_db()) as connection, connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
        imported = dict(connection.execute("SELECT key, value FROM migration_meta")) if "migration_meta" in tables else {}
        if required in ("core", "both") and imported.get("core_imported") != "1":
            raise ValueError("Required migration source missing")
        host = required in ("host", "both") or archive_id or "host_imported" in imported or "archive_id" in imported
        if host:
            if (not archive_id or imported.get("archive_id") != archive_id
                    or imported.get("host_imported") != "1" or imported.get("format") != "fw-metrics-v1"):
                raise ValueError("Missing or mismatched host archive and checkpoint")
            if imported.get("timezone") != LOCAL_TZ.key or WAN_IFACES != [imported.get("wan_iface")]:
                raise ValueError("Host archive requires its original timezone and WAN interface")
            if not {"last_sample_ts", "last_month"} <= imported.keys():
                raise ValueError("Missing archive retention boundaries")
        if (required or host) and not {"traffic_monthly", "metric_history", "client_months"} <= tables:
            raise ValueError("Incomplete imported database")
        if "traffic_monthly" in tables:
            columns = {row[1] for row in connection.execute("PRAGMA table_info(traffic_monthly)")}
            if "vpn_download_bytes" not in columns:
                raise ValueError("Import Core history offline before starting fw-metrics")
            latest = connection.execute(
                "SELECT month, total_rx_bytes, total_tx_bytes, direct_forwarded_bytes, vpn_download_bytes, "
                "vpn_upload_bytes FROM traffic_monthly ORDER BY month DESC LIMIT 1"
            ).fetchone()
            if latest:
                if not state_loaded or latest[0] > _state["month"]:
                    raise ValueError("Missing or outdated checkpoint for existing history")
                current = _monthly_record(_state)
                if latest[0] == _state["month"] and any(
                    n is not None and n > current[key] for n, key in zip(latest[1:], (
                        "total_rx_bytes", "total_tx_bytes", "direct_forwarded_bytes",
                        "vpn_download_bytes", "vpn_upload_bytes"), strict=True)
                ):
                    raise ValueError("Checkpoint predates recorded traffic")
        connection.execute("PRAGMA auto_vacuum=INCREMENTAL")
        connection.execute("PRAGMA journal_mode=WAL")
        client_metrics.initialize_history(connection)


def _month_cutoff(now: datetime) -> tuple[int, str]:
    month_number = now.month - 2
    year = now.year
    while month_number <= 0:
        month_number += 12
        year -= 1
    cutoff = datetime(year, month_number, 1, tzinfo=LOCAL_TZ)
    return int(cutoff.timestamp()), cutoff.strftime("%Y-%m")


def _queue_minute_history(now: datetime, sample: dict[str, Any], count: int, coverage: float) -> None:
    global _last_history_bucket
    bucket = now.replace(second=0, microsecond=0)
    key = bucket.isoformat()
    if key == _last_history_bucket or coverage < SMOOTHING_SECONDS * 0.9:
        return
    _last_history_bucket = key
    traffic = sample["traffic_month"]
    row = {
        "sample_ts": int(bucket.timestamp()),
        "sampled_at": key,
        "cpu_percent": sample["cpu"].get("percent"),
        "mem_percent": sample["mem"].get("percent") if sample.get("mem") else None,
        "disk_percent": sample["disk"].get("percent") if sample.get("disk") else None,
        "temp_c": sample.get("temp_c"),
        "wan_down_mbps": sample["net"].get("down_mbps"),
        "wan_up_mbps": sample["net"].get("up_mbps"),
        "wan_total_gib": traffic.get("total_gb"),
        "direct_forwarded_gib": traffic.get("direct_gb"),
        "vpn_proxy_gib": traffic.get("vpn_gb"),
        "wan_available": int(bool(traffic.get("total_available"))),
        "direct_available": int(bool(traffic.get("direct_available"))),
        "vpn_available": int(bool(traffic.get("vpn_available"))),
        "sample_count": count,
        "quality": json.dumps(traffic.get("quality", {}), separators=(",", ":"), sort_keys=True),
    }
    with _history_lock:
        # Save this one outstanding minute in the same checkpoint as its totals.
        _state["pending_minute"] = row


def _flush_history(force: bool = False) -> None:
    global _last_history_flush, _last_prune_day
    now_mono = time.monotonic()
    if not force and now_mono - _last_history_flush < HISTORY_FLUSH_INTERVAL:
        return
    # SQLite must never get ahead of its restart checkpoint.
    _save_state(now_mono, force=True)
    current_time = _now()
    cutoff_ts, cutoff_month = _month_cutoff(current_time)
    day_key = current_time.strftime("%Y-%m-%d")
    with _history_lock:
        pending = _state.get("pending_minute")
        with closing(_history_db()) as connection, connection:
            if pending:
                # A crash after COMMIT can replay an already durable minute.
                connection.execute(
                    """INSERT INTO metric_history VALUES
                    (:sample_ts,:sampled_at,:cpu_percent,:mem_percent,:disk_percent,:temp_c,
                     :wan_down_mbps,:wan_up_mbps,:wan_total_gib,:direct_forwarded_gib,
                     :vpn_proxy_gib,:wan_available,:direct_available,:vpn_available,
                     :sample_count,:quality) ON CONFLICT(sample_ts) DO NOTHING""",
                    pending,
                )
            connection.execute(
                """INSERT OR REPLACE INTO traffic_monthly VALUES
                (:month,:collection_started_at,:total_rx_bytes,:total_tx_bytes,
                 :direct_forwarded_bytes,:vpn_download_bytes,:vpn_upload_bytes,
                 :total_available,:direct_available,:vpn_available,:quality)""",
                _monthly_record(_state),
            )
            if _last_prune_day != day_key:
                periods.prune(connection, current_time)
                connection.execute(
                    "DELETE FROM metric_history WHERE sample_ts < ? AND sample_ts > "
                    "coalesce(CAST((SELECT value FROM migration_meta WHERE key='last_sample_ts') AS INTEGER), 0)",
                    (cutoff_ts,))
                connection.execute(
                    "DELETE FROM traffic_monthly WHERE month < ? AND month > "
                    "coalesce((SELECT value FROM migration_meta WHERE key='last_month'), '')",
                    (cutoff_month,))
                connection.commit()
                connection.execute("PRAGMA incremental_vacuum(200)")
                _last_prune_day = day_key
        _last_history_flush = now_mono
        _state.pop("pending_minute", None)


def _mean(samples: list[dict[str, Any]], section: str, key: str) -> float | None:
    values = [sample[section].get(key) for sample in samples if isinstance(sample.get(section), dict)]
    numeric = [float(value) for value in values if isinstance(value, (int, float)) and not isinstance(value, bool)]
    return round(sum(numeric) / len(numeric), 3) if numeric else None


def _update_traffic(
    when: datetime,
    boot_id: str | None,
    interfaces: dict[str, tuple[int, int]] | None,
    direct_counter: dict | None,
    vpn: dict | None,
    wan_indexes: dict[str, int] | None,
) -> dict[str, Any]:
    global _state, _last_save
    month = when.strftime("%Y-%m")
    if month < _state["month"]:
        raise ValueError("Clock moved into a closed month")
    if month > _state["month"]:
        _flush_history(force=True)
        next_state = _empty_state(month)
        if "archive_id" in _state:
            next_state["archive_id"] = _state["archive_id"]
        _state = next_state
        _last_save = -STATE_SAVE_INTERVAL
    last = _state.get("last", {})
    if not boot_id or last.get("boot_id") != boot_id:
        last.clear()
    if interfaces is not None and boot_id and wan_indexes and wan_indexes.keys() == set(WAN_IFACES):
        current = {name: list(interfaces[name]) for name in WAN_IFACES}
        previous = last.get("wan")
        available = False
        quality = "warming_baseline"
        if isinstance(previous, dict) and previous.keys() == current.keys() and last.get("wan_indexes") == wan_indexes:
            deltas = [(rx - previous[name][0], tx - previous[name][1])
                      for name, (rx, tx) in current.items()]
            if all(rx >= 0 and tx >= 0 for rx, tx in deltas):
                _state["wan_rx_bytes"] += sum(rx for rx, tx in deltas)
                _state["wan_tx_bytes"] += sum(tx for rx, tx in deltas)
                quality = "physical_interface_rx_tx"
                available = True
            else:
                quality = "counter_reset_baseline"
        last["wan"] = current
        last["wan_indexes"] = wan_indexes
        _state["availability"]["wan"] = available
        _state["quality"]["wan"] = quality
    else:
        _state["availability"]["wan"] = False
        _state["quality"]["wan"] = "interface_unavailable"

    for name, observation in (("direct", direct_counter), ("vpn", vpn)):
        previous = last.get(name)
        if not boot_id or observation is None:
            _state["availability"][name] = False
            _state["quality"][name] = "counter_unavailable"
            continue
        if previous and observation["sampled"] <= previous["sampled"]:
            # Polling the same publisher file is not a second measured interval.
            if observation != previous:
                _state["availability"][name] = False
                _state["quality"][name] = "out_of_order"
            continue
        available = False
        quality = "warming_baseline" if not previous else "counter_reset_baseline"
        if previous and previous["epoch"] == observation["epoch"]:
            fields = _RUNTIME_FIELDS[name]
            deltas = {key: observation[field] - previous[field] for field, key in fields.items()}
            if all(value >= 0 for value in deltas.values()):
                for key, value in deltas.items():
                    _state[key] += value
                available = True
                quality = "forwarded_traffic_crossing_wan" if name == "direct" else "vpn_proxy_payload_all_clients"
        last[name] = observation
        _state["availability"][name] = available
        _state["quality"][name] = quality

    last["boot_id"] = boot_id
    _state["last"] = last

    total = _state["wan_rx_bytes"] + _state["wan_tx_bytes"]
    vpn_bytes = _state["vpn_download_bytes"] + _state["vpn_upload_bytes"]
    direct = _state["direct_forwarded_bytes"]
    gib = 1024**3
    availability = _state["availability"]
    valid = [availability.get(name, False) for name in ("wan", "direct", "vpn")]
    status = "ok" if all(valid) else "partial" if any(valid) else "warming"
    return {
        "month": month,
        "collection_started_at": _state["collection_started_at"],
        "status": status,
        "units": "GiB",
        "total_gb": round(total / gib, 3) if availability.get("wan") else None,
        "direct_gb": round(direct / gib, 3) if availability.get("direct") else None,
        "vpn_gb": round(vpn_bytes / gib, 3) if availability.get("vpn") else None,
        "total_available": availability.get("wan", False),
        "direct_available": availability.get("direct", False),
        "vpn_available": availability.get("vpn", False),
        "total_rx_bytes": _state["wan_rx_bytes"] if availability.get("wan") else None,
        "total_tx_bytes": _state["wan_tx_bytes"] if availability.get("wan") else None,
        "direct_forwarded_bytes": direct if availability.get("direct") else None,
        "vpn_download_bytes": _state["vpn_download_bytes"] if availability.get("vpn") else None,
        "vpn_upload_bytes": _state["vpn_upload_bytes"] if availability.get("vpn") else None,
        "scope": {
            "total": "physical WAN interface RX+TX; includes host, transit, and proxy traffic",
            "direct": "forwarded packets crossing the WAN interface; transit only",
            "vpn": "Runtime proxy payload totals across all clients; not client-only",
            "categories_additive": False,
        },
        "quality": dict(_state["quality"]),
    }


def _sample_once() -> None:
    global _last_snapshot, _previous_net
    # Retry a failed minute transaction before accepting another bucket.
    if "pending_minute" in _state:
        _flush_history(force=True)
    mono = time.monotonic()
    now = _now()
    _clients.sample(now)
    boot_id = _read_boot_id()
    indexes = _wan_indexes()
    interfaces = _interfaces()
    if not indexes or indexes != _wan_indexes():
        interfaces = None
    last = _state["last"]
    if not boot_id or boot_id != last.get("boot_id") or indexes != last.get("wan_indexes"):
        _previous_net = None
    with closing(_history_db()) as db, db:
        periods.record_wan(db, now, boot_id, indexes, interfaces, WAN_IFACES, SAMPLE_INTERVAL)
    rates = _wan_rates(mono, interfaces)
    memory = _memory()
    cpu = _cpu_percent()
    load = _load_average()
    disk = _disk(os.path.dirname(STATE_FILE) or ".")
    temperature = _package_temperature()
    direct_counter, vpn = runtime_counters(RUNTIME_COUNTERS_FILE, max_age=RUNTIME_MAX_AGE)
    sample = {
        "cpu": {"percent": cpu, **(load or {})},
        "mem": memory,
        "disk": disk,
        "temp_c": temperature,
        "net": rates,
    }
    with _lock:
        _samples.append({"mono": mono, **sample})
        cutoff = mono - SMOOTHING_SECONDS
        active = [entry for entry in _samples if entry["mono"] >= cutoff]
        current = sample
        smoothed: dict[str, Any] = {
            "cpu": {key: _mean(active, "cpu", key) for key in sample["cpu"]},
            "mem": {},
            "disk": {},
            "net": {key: _mean(active, "net", key) if value is not None else None for key, value in rates.items()},
            "temp_c": _mean(
                [{"temperature": {"temp_c": entry.get("temp_c")}} for entry in active],
                "temperature", "temp_c",
            ),
        }
        if memory:
            for key, value in memory.items():
                smoothed["mem"][key] = value if key in {"total_mb", "swap_total_mb"} else _mean(active, "mem", key)
        if disk:
            smoothed["disk"] = dict(disk)
            smoothed["disk"]["percent"] = _mean(active, "disk", "percent")
        traffic = _update_traffic(now, boot_id, interfaces, direct_counter, vpn, indexes)
        uptime = None
        try:
            uptime = float(_read_text(os.path.join(HOST_PROC, "uptime")).split()[0])
        except (OSError, ValueError, IndexError):
            pass
        _last_snapshot = {
            "ts": int(now.timestamp()),
            "sampled_at": now.isoformat(),
            "uptime_s": round(uptime, 1) if uptime is not None else None,
            "current": {
                "cpu": current["cpu"],
                "mem": current["mem"],
                "disk": current["disk"],
                "net": current["net"],
                "temp_c": current["temp_c"],
            },
            "cpu": smoothed["cpu"],
            "mem": smoothed["mem"],
            "disk": smoothed["disk"],
            "net": {
                "wan_ifaces": WAN_IFACES,
                "traffic_method": "physical_wan_plus_scoped_counters",
                "wan_rx_bytes": sum(interfaces[n][0] for n in WAN_IFACES) if interfaces else None,
                "wan_tx_bytes": sum(interfaces[n][1] for n in WAN_IFACES) if interfaces else None,
                "down_mbps": smoothed["net"]["down_mbps"],
                "up_mbps": smoothed["net"]["up_mbps"],
                "down_mbps_current": rates["down_mbps"],
                "up_mbps_current": rates["up_mbps"],
                "vpn_rx_bytes": None,
                "vpn_tx_bytes": None,
                "wan_forward_bytes_total": direct_counter["forwarded"] if direct_counter else None,
                "traffic_scope": {
                    "down_up": "physical WAN interface octet rate",
                    "forwarded": "WAN transit counter only",
                    "vpn": "Runtime payload totals for all proxy clients",
                },
            } if interfaces is not None else {},
            "traffic_month": traffic,
            "temp_c": smoothed["temp_c"],
            "averaging": {
                "interval_seconds": SAMPLE_INTERVAL,
                "window_seconds": SMOOTHING_SECONDS,
                "sample_count": len(active),
                "coverage_seconds": round(mono - active[0]["mono"], 1) if active else 0.0,
                "ready": bool(active) and mono - active[0]["mono"] >= SMOOTHING_SECONDS * 0.9,
            },
        }
        _queue_minute_history(now, _last_snapshot, len(active), mono - active[0]["mono"] if active else 0.0)
    if "pending_minute" in _state or mono - _last_history_flush >= HISTORY_FLUSH_INTERVAL:
        _flush_history(force="pending_minute" in _state)
    else:
        _save_state(mono)


def _snapshot() -> dict[str, Any]:
    with _lock:
        return dict(_last_snapshot)


async def _sampling_loop(stop: asyncio.Event) -> None:
    global _storage_ok
    while not stop.is_set():
        started = time.monotonic()
        try:
            await asyncio.to_thread(_sample_once)
            _storage_ok = True
        except Exception:
            _storage_ok = False
            LOG.exception("Metrics sample failed")
        elapsed = time.monotonic() - started
        try:
            await asyncio.wait_for(stop.wait(), timeout=max(0.1, SAMPLE_INTERVAL - elapsed))
        except TimeoutError:
            pass


@asynccontextmanager
async def lifespan(_: FastAPI):
    with _writer_lock():
        _init_history_db(state_loaded=_load_state())
        stop = asyncio.Event()
        task = asyncio.create_task(_sampling_loop(stop))
        try:
            yield
        finally:
            stop.set()
            await task
            await asyncio.to_thread(_flush_history, True)


app = FastAPI(title="fw-metrics", version="2.0", lifespan=lifespan)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])


def _live_sample(response: Response) -> dict:
    response.headers["Cache-Control"] = "no-store"
    sample = _snapshot()
    age = time.time() - sample["ts"] if sample.get("ts") else None
    status = "warming"
    if age is not None:
        status = "ok" if 0 <= age <= SAMPLE_INTERVAL * 3 else "stale"
    sample.update(sample_age_seconds=round(age, 2) if age is not None else None,
                  collector_status=status if _storage_ok else "error")
    return sample


@app.get("/health")
def health(response: Response):
    sample = _live_sample(response)
    ok = sample["collector_status"] == "ok"
    return {
        "ok": ok,
        "sampled_at": sample.get("sampled_at"),
        "age_seconds": sample["sample_age_seconds"],
        "sampling_interval_seconds": SAMPLE_INTERVAL,
        "smoothing_window_seconds": SMOOTHING_SECONDS,
    }


@app.get("/stats")
def stats(response: Response):
    return _live_sample(response)


@app.get("/api/v1/dns/events")
def dns_events() -> Response:
    return Response(content=dns_payload(), media_type="application/json", headers={"Cache-Control": "no-store"})


@app.get("/api/v1/fwrouter/traffic")
def client_traffic(response: Response) -> dict:
    response.headers["Cache-Control"] = "no-store"
    return _clients.traffic(datetime.now(UTC))


@app.get("/api/v1/traffic/period")
def traffic_period(response: Response, start: int, end: int, subject_id: str | None = None) -> dict:
    response.headers["Cache-Control"] = "no-store"
    try:
        with closing(_history_db()) as db:
            return periods.report(db, start, end, subject_id, datetime.now(UTC))
    except ValueError as exc:
        raise HTTPException(422, "Invalid traffic period") from exc
    except (sqlite3.Error, OSError, OverflowError) as exc:
        raise HTTPException(503, "Traffic history unavailable") from exc


@app.get("/api/v1/traffic/monthly")
def client_monthly(response: Response, limit: int = 500, offset: int = 0, snapshot_id: str | None = None) -> dict:
    response.headers["Cache-Control"] = "no-store"
    return _clients.monthly(datetime.now(UTC), limit, offset, snapshot_id)
