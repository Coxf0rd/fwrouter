"""Optional per-client metrics v1 source. Only the sampler writes history."""
from __future__ import annotations

from contextlib import closing
from datetime import UTC, datetime
import json
import sqlite3
from uuid import uuid4

from fwrouter_api.adapters.metrics_contract import SCHEMA_VERSION, counter_interval, decode_metrics_object, require_metrics_version
from observations import snapshot
import periods

_HEADER = {"source": "fw_metrics", "schema_version": SCHEMA_VERSION}
_UNAVAILABLE = {**_HEADER, "status": "unavailable", "source_complete": False}
_PATHS = ("direct", "vpn", "blocked")
_MAX_BYTES = 2 * 1024 * 1024
MONTHLY_PAGE = 500
MONTHLY_PAGES = 20
MONTHLY_ROWS = MONTHLY_PAGE * MONTHLY_PAGES
MONTHLY_BYTES = 5 * 1024 * 1024
_PAGE_OVERHEAD = 2048  # bounded snapshot ID, timestamps, cursors and envelope
_MAX_COUNTER = 2**63 - 1


def _text(value, limit=256):
    if not isinstance(value, str) or not value.isprintable() or not value.strip() or len(value) > limit:
        raise ValueError("Invalid counter identity")
    return value


def _fresh(when: datetime, now: datetime) -> bool:
    return when.tzinfo is not None and -15 <= (now - when).total_seconds() <= 600


def _read(path: str, now: datetime) -> dict:
    raw, _ = snapshot(path, limit=_MAX_BYTES)
    data = decode_metrics_object(raw)
    require_metrics_version(data)
    when = datetime.fromisoformat(data["sampled_at"])
    revision = data["inventory_revision"]
    rows = data["traffic_samples"]
    if (data["source_complete"] is not True or data.get("status", "ok") != "ok"
            or not _fresh(when, now) or type(revision) is not int or revision < 0
            or not isinstance(rows, list) or len(rows) > 4096):
        raise ValueError("Invalid or stale snapshot")
    samples = {}
    for row in rows:
        key = _text(row["counter_key"], 512)
        rx, tx = row["rx_bytes"], row["tx_bytes"]
        if (key in samples or row["path"] not in _PATHS
                or any(type(n) is not int or not 0 <= n < 2**63 for n in (rx, tx))):
            raise ValueError("Invalid counter")
        samples[key] = {"counter_key": key, "subject_id": _text(row["subject_id"]), "path": row["path"],
                        "rx_bytes": rx, "tx_bytes": tx,
                        "metadata": {"counter_epoch": _text(row["metadata"]["counter_epoch"])}}
    return {**_HEADER, "status": "ok", "source_complete": True, "inventory_revision": revision,
            "sampled_at": when.astimezone(UTC).isoformat(), "snapshot_id": _text(data["snapshot_id"]),
            "traffic_samples": [samples[key] for key in sorted(samples)]}


def initialize(db: sqlite3.Connection) -> None:
    periods.initialize(db)
    db.execute("CREATE TABLE IF NOT EXISTS migration_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    db.execute("CREATE TABLE IF NOT EXISTS client_seen(snapshot_id TEXT PRIMARY KEY, sampled INTEGER)")
    db.execute("""CREATE TABLE IF NOT EXISTS client_feed (
        id INTEGER PRIMARY KEY CHECK(id=1), snapshot TEXT, accounting_epoch TEXT, coverage TEXT)""")
    db.execute("""CREATE TABLE IF NOT EXISTS client_months (
        period_month TEXT, subject_id TEXT, direct_rx_bytes INTEGER, direct_tx_bytes INTEGER,
        vpn_rx_bytes INTEGER, vpn_tx_bytes INTEGER, blocked_rx_bytes INTEGER, blocked_tx_bytes INTEGER,
        PRIMARY KEY(period_month, subject_id))""")


def initialize_history(connection: sqlite3.Connection) -> None:
    """Shared by the offline importer and the live sampler."""
    initialize(connection)
    # A volume imported without a cutoff cannot distinguish older imported
    # months from subsequently collected ones. Preserve all existing months once.
    connection.execute("""INSERT OR IGNORE INTO migration_meta(key, value)
        SELECT 'core_last_month', coalesce(max(period_month), '') FROM client_months
        HAVING EXISTS (SELECT 1 FROM migration_meta WHERE key='core_imported' AND value='1')""")
    connection.execute(
        """CREATE TABLE IF NOT EXISTS metric_history (
            sample_ts INTEGER PRIMARY KEY,
            sampled_at TEXT NOT NULL,
            cpu_percent REAL,
            mem_percent REAL,
            disk_percent REAL,
            temp_c REAL,
            wan_down_mbps REAL,
            wan_up_mbps REAL,
            wan_total_gib REAL,
            direct_forwarded_gib REAL,
            vpn_proxy_gib REAL,
            wan_available INTEGER NOT NULL,
            direct_available INTEGER NOT NULL,
            vpn_available INTEGER NOT NULL,
            sample_count INTEGER NOT NULL,
            quality TEXT NOT NULL
        )"""
    )
    connection.execute("CREATE INDEX IF NOT EXISTS metric_history_sample_ts ON metric_history(sample_ts)")
    connection.execute(
        """CREATE TABLE IF NOT EXISTS traffic_monthly (
            month TEXT PRIMARY KEY,
            collection_started_at TEXT NOT NULL,
            total_rx_bytes INTEGER,
            total_tx_bytes INTEGER,
            direct_forwarded_bytes INTEGER,
            vpn_download_bytes INTEGER,
            vpn_upload_bytes INTEGER,
            total_available INTEGER NOT NULL,
            direct_available INTEGER NOT NULL,
            vpn_available INTEGER NOT NULL,
            quality TEXT NOT NULL
        )"""
    )


def _record(db: sqlite3.Connection, incoming: dict) -> None:
    wire = json.dumps(incoming, separators=(",", ":"), ensure_ascii=False)
    if len(wire.encode()) > _MAX_BYTES:
        raise ValueError("Snapshot response too large")
    when = incoming["sampled_at"]
    db.execute("BEGIN IMMEDIATE")
    saved = db.execute("SELECT snapshot FROM client_feed").fetchone()
    previous = {}
    old = {}
    if saved:
        if saved[0] == wire:
            return
        old = json.loads(saved[0])
        if (old["snapshot_id"] == incoming["snapshot_id"]
                or datetime.fromisoformat(when) <= datetime.fromisoformat(old["sampled_at"])
                or incoming["inventory_revision"] < old["inventory_revision"]):
            raise ValueError("Replayed or regressed snapshot")
        previous = {row["counter_key"]: row for row in old["traffic_samples"]}
    # Keep IDs for the entire accepted freshness window. Older original
    # snapshots are excluded by the monotonic sample time across restarts.
    sampled = int(datetime.fromisoformat(when).timestamp())
    db.execute("DELETE FROM client_seen WHERE sampled < ?", (sampled - 615,))
    db.execute("INSERT INTO client_seen VALUES (?,?)", (incoming["snapshot_id"], sampled))
    deltas = {}
    for row in incoming["traffic_samples"]:
        prior = previous.get(row["counter_key"])
        path = row["path"]
        if not prior or prior["subject_id"] != row["subject_id"] or prior["path"] != path:
            continue  # First observation establishes a baseline only.
        rx, tx, kind = counter_interval(row["rx_bytes"], row["tx_bytes"], row["metadata"]["counter_epoch"], prior)
        if kind == "delta":
            deltas[row["counter_key"]] = (rx, tx)
        # Only the three fixed path identifiers validated by _read reach the SQL.
        changed = db.execute(f"""INSERT INTO client_months(period_month, subject_id, {path}_rx_bytes, {path}_tx_bytes)
            VALUES (?, ?, ?, ?) ON CONFLICT(period_month, subject_id) DO UPDATE SET
            {path}_rx_bytes=coalesce({path}_rx_bytes,0)+excluded.{path}_rx_bytes,
            {path}_tx_bytes=coalesce({path}_tx_bytes,0)+excluded.{path}_tx_bytes
            WHERE coalesce({path}_rx_bytes,0) <= ? AND coalesce({path}_tx_bytes,0) <= ?""",
            (when[:7], row["subject_id"], rx, tx, _MAX_COUNTER - rx, _MAX_COUNTER - tx))
        if changed.rowcount != 1:
            raise ValueError("Monthly counter overflow")
    periods.record_clients(db, incoming, old, deltas)
    db.execute("""INSERT INTO client_feed VALUES(1,?,?,?)
        ON CONFLICT(id) DO UPDATE SET snapshot=excluded.snapshot""", (wire, uuid4().hex, when))
    cutoff = db.execute("SELECT strftime('%Y-%m',?,'start of month','-11 months')", (when[:10],)).fetchone()[0]
    # Keep every imported month. Only expire periods generated entirely
    # after cutover, under the same 12-month policy as the former Core.
    db.execute("DELETE FROM client_months WHERE period_month < ? AND period_month > "
               "coalesce((SELECT value FROM migration_meta WHERE key='core_last_month'), '')", (cutoff,))
    db.execute("UPDATE client_feed SET coverage=max(coverage, ?)", (cutoff + "-01T00:00:00+00:00",))


class ClientMetrics:
    def __init__(self, path, connect):
        self.path = path
        self.connect = connect
        self.current = None
        self._sized = None

    def sample(self, now: datetime) -> None:
        if not self.path:
            return
        try:
            incoming = _read(self.path, now)
            if self.current == incoming:
                return
            with closing(self.connect()) as db, db:
                _record(db, incoming)
            self.current = incoming
        except (OSError, sqlite3.Error, ValueError, OverflowError, TypeError, KeyError):
            self.current = None
            with closing(self.connect()) as db, db:
                periods.interrupt_clients(db)

    def traffic(self, now: datetime) -> dict:
        current = self.current
        if current and _fresh(datetime.fromisoformat(current["sampled_at"]), now):
            return current
        return _UNAVAILABLE

    def monthly(self, now: datetime, limit: int, offset: int, snapshot_id: str | None) -> dict:
        current = self.traffic(now)
        if (not current["source_complete"] or not 1 <= limit <= MONTHLY_PAGE or not 0 <= offset < MONTHLY_ROWS
                or (offset and not snapshot_id) or (snapshot_id is not None and snapshot_id != current["snapshot_id"])):
            return _UNAVAILABLE
        try:
            with closing(self.connect()) as db:
                db.row_factory = sqlite3.Row
                db.execute("BEGIN")
                saved = db.execute("SELECT snapshot, accounting_epoch, coverage FROM client_feed").fetchone()
                if not saved or json.loads(saved[0]) != current:
                    return _UNAVAILABLE
                # Check the whole archive before returning even its first page.
                # All pages are bound to the same committed feed and read transaction.
                if self._sized is not current:
                    monthly_capacity(db)
                    self._sized = current
                rows = db.execute("""SELECT * FROM client_months ORDER BY period_month DESC, subject_id
                                    LIMIT ? OFFSET ?""", (limit + 1, offset)).fetchall()
        except (OSError, sqlite3.Error, ValueError):
            return _UNAVAILABLE
        try:
            items = monthly_items(rows[:limit])
        except ValueError:
            return _UNAVAILABLE
        done = len(rows) <= limit
        return {**_HEADER, "sampled_at": current["sampled_at"], "snapshot_id": current["snapshot_id"],
                "source_complete": True, "status": "ok", "period_timezone": "UTC",
                "accounting_epoch": saved[1], "coverage_started_at": saved[2], "traffic_monthly": items,
                "page_complete": done, "next_offset": None if done else offset + limit}


def monthly_items(rows: list[sqlite3.Row]) -> list[dict]:
    """Use the same wire representation for migration sizing and API pages."""
    items = [dict(row) for row in rows]
    for row in items:
        for path in _PATHS:
            rx, tx = row[f"{path}_rx_bytes"], row[f"{path}_tx_bytes"]
            if rx is not None or tx is not None:
                if type(rx) is not int or type(tx) is not int or min(rx, tx) < 0:
                    raise ValueError("Invalid monthly counter")
                row[f"total_{path}_bytes"] = rx + tx
    return items


def monthly_capacity(db: sqlite3.Connection) -> dict[str, int]:
    """Bound a complete Core read, including response metadata for every page."""
    count = db.execute("SELECT count(*) FROM client_months").fetchone()[0]
    if count > MONTHLY_ROWS:
        raise ValueError("History exceeds the monthly API row limit")
    cursor = db.execute("SELECT * FROM client_months ORDER BY period_month DESC, subject_id")
    cursor.row_factory = sqlite3.Row
    size = 0
    while page := cursor.fetchmany(MONTHLY_PAGE):
        size += len(json.dumps(monthly_items(page), ensure_ascii=False, separators=(",", ":")).encode()) + _PAGE_OVERHEAD
        if size > MONTHLY_BYTES:
            raise ValueError("History exceeds the monthly API byte limit")
    return {"rows": count, "pages": max(1, (count + MONTHLY_PAGE - 1) // MONTHLY_PAGE),
            "bytes_upper_bound": size or _PAGE_OVERHEAD}


def projected_capacity(db: sqlite3.Connection, capacity: dict[str, int]) -> dict:
    """Upper bound for 12 additional months with the same distinct clients."""
    subjects = 0
    growth = 0
    for (subject,) in db.execute("SELECT DISTINCT subject_id FROM client_months"):
        subjects += 1
        row = {"subject_id": subject, "period_month": "9999-12"}
        for path in _PATHS:
            row.update({f"{path}_rx_bytes": _MAX_COUNTER, f"{path}_tx_bytes": _MAX_COUNTER,
                        f"total_{path}_bytes": 2 * _MAX_COUNTER})
        growth += 1 + len(json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode())
    count = capacity["rows"] + subjects * 12
    pages = max(1, (count + MONTHLY_PAGE - 1) // MONTHLY_PAGE)
    size = capacity["bytes_upper_bound"] + 12 * growth + (pages - capacity["pages"]) * (_PAGE_OVERHEAD + 1)
    return {"subjects": subjects, "months": 12, "rows": count, "pages": pages, "bytes_upper_bound": size,
            "fits": count <= MONTHLY_ROWS and size <= MONTHLY_BYTES and pages <= MONTHLY_PAGES}
