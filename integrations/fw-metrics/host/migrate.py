"""Import a verified Core history snapshot into the canonical fw-metrics volume."""
from __future__ import annotations

import argparse
from contextlib import closing
import ctypes
import json
import os
from pathlib import Path
import sqlite3
import stat
import sys
import tempfile
from datetime import datetime, UTC

if __name__ == "__main__":
    project = Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(project), str(project.parents[1] / "backend")]

from client_metrics import (
    MONTHLY_ROWS, initialize_history, monthly_capacity, projected_capacity,
)

CORE = "fwrouter.db"
HISTORY = "history.sqlite3"
STATE = "state.json"


def _inventory(source: Path) -> dict[str, tuple[int, int, int, int, int]]:
    if source.is_symlink() or not source.is_dir():
        raise ValueError("Expected an offline snapshot directory")
    result = {}
    for entry in source.iterdir():
        info = entry.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size == 0:
            raise ValueError("Expected standalone regular files")
        result[entry.name] = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    if set(result) != {CORE}:
        raise ValueError("Snapshot must contain only fwrouter.db")
    return result


def _check(db: sqlite3.Connection) -> None:
    if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise ValueError("SQLite integrity check failed")


def _counter(value: object) -> int:
    if type(value) is not int or not 0 <= value < 2**63:
        raise ValueError("Invalid byte counter")
    return value


def _month(value: object) -> str:
    if not isinstance(value, str) or len(value) != 7 or value[4] != "-" or not value[:4].isdigit() or not value[5:].isdigit():
        raise ValueError("Invalid calendar month")
    datetime.strptime(value, "%Y-%m")
    return value


def _core(src: sqlite3.Connection, dest: sqlite3.Connection) -> int:
    source_table = src.execute(
        "SELECT 1 FROM pragma_table_list WHERE schema='main' AND name='traffic_monthly' AND type='table'"
    ).fetchone()
    if source_table is None:
        raise ValueError("Core history table is missing")
    rows = src.execute("SELECT period_month, subject_id, direct_rx_bytes, direct_tx_bytes, vpn_rx_bytes, vpn_tx_bytes, blocked_rx_bytes, blocked_tx_bytes FROM traffic_monthly ORDER BY period_month, subject_id LIMIT ?", (MONTHLY_ROWS + 1,)).fetchall()
    if len(rows) > MONTHLY_ROWS:
        raise ValueError("Core history exceeds the monthly API row limit")
    for row in rows:
        values = tuple(row)
        if len(values) != 8:
            raise ValueError("Unexpected Core history schema")
        month, subject, *counts = values
        _month(month)
        if not isinstance(subject, str) or not subject.strip() or not subject.isprintable() or len(subject) > 256:
            raise ValueError("Invalid Core subject")
        for value in counts:
            _counter(value)
        dest.execute("INSERT INTO client_months VALUES (?,?,?,?,?,?,?,?)", values)
    dest.execute("INSERT INTO migration_meta SELECT 'core_last_month', coalesce(max(period_month), '') FROM client_months")
    return len(rows)


def _publish(data: Path, output: Path) -> None:
    rename = getattr(ctypes.CDLL(None, use_errno=True), "renameat2", None)
    if rename is None:
        raise OSError("Atomic no-replace rename unavailable")
    for path in data.iterdir():
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            if os.geteuid() == 0:
                os.fchown(fd, 65532, 65532)
            os.fchmod(fd, 0o600)
            os.fsync(fd)
        finally:
            os.close(fd)
    fd = os.open(data, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        # The unprivileged service must traverse the volume and create WAL files.
        if os.geteuid() == 0:
            os.fchown(fd, 65532, 65532)
        os.fchmod(fd, 0o700)
        os.fsync(fd)
    finally:
        os.close(fd)
    parent = os.open(output.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if rename(-100, os.fsencode(data), parent, os.fsencode(output.name), 1):
            raise OSError(ctypes.get_errno(), os.strerror(ctypes.get_errno()))
        os.fsync(parent)
    finally:
        os.close(parent)


def _load(source: Path, data: Path | None) -> dict:
    source = source.absolute()
    inventory = _inventory(source)
    target = ":memory:" if data is None else str(data / HISTORY)
    with closing(sqlite3.connect(target)) as dest, dest:
        initialize_history(dest)
        with closing(sqlite3.connect(f"{(source / CORE).as_uri()}?mode=ro&immutable=1", uri=True)) as core:
            core.execute("PRAGMA trusted_schema=OFF")
            core.execute("PRAGMA query_only=ON")
            _check(core)
            count = _core(core, dest)
        dest.execute("INSERT INTO migration_meta VALUES ('core_imported','1')")
        dest.execute("INSERT INTO migration_meta VALUES ('format','fw-metrics-v1')")
        dest.commit()
        _check(dest)
        capacity = monthly_capacity(dest)
        # Forecast only. The real number of active subjects can change after cutover.
        summary = {"sources": ["core"], "client_months": count, "capacity": capacity,
                   "projection": projected_capacity(dest, capacity)}
    if _inventory(source) != inventory:
        raise ValueError("Offline snapshot set changed")
    if data is not None:
        now = datetime.now(UTC).isoformat()
        (data / STATE).write_text(json.dumps({
            "schema": 1, "month": now[:7], "collection_started_at": now,
            "wan_rx_bytes": 0, "wan_tx_bytes": 0, "direct_forwarded_bytes": 0,
            "vpn_download_bytes": 0, "vpn_upload_bytes": 0,
            "availability": {"wan": False, "direct": False, "vpn": False},
            "quality": {"wan": "unavailable", "direct": "unavailable", "vpn": "unavailable"},
            "last": {},
        }, separators=(",", ":"), sort_keys=True), encoding="utf-8")
    return summary


def check_only(source: Path) -> dict:
    return _load(source, None)


def migrate(source: Path, output: Path) -> None:
    output = output.absolute()
    if output.exists() or output.is_symlink() or output.resolve().is_relative_to(source.resolve()):
        raise ValueError("Output must be a new directory outside the snapshot")
    with tempfile.TemporaryDirectory(dir=output.parent, prefix=".fw-metrics-") as work:
        data = Path(work) / "data"
        data.mkdir(mode=0o700)
        _load(source, data)
        _publish(data, output)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--output", type=Path)
    mode.add_argument("--check-only", action="store_true")
    args = parser.parse_args(argv)
    try:
        result = check_only(args.source) if args.check_only else (migrate(args.source, args.output), None)[1]
        if result is not None:
            print(json.dumps(result, sort_keys=True))
    except (ValueError, KeyError, TypeError, OSError, sqlite3.Error) as exc:
        parser.exit(1, f"Migration failed ({type(exc).__name__}). Check offline inputs.\n")


if __name__ == "__main__":
    main()
