"""UTC interval ledger. Only successive observations of the same counters qualify."""
from datetime import UTC, datetime
import json
import sqlite3

from fwrouter_api.adapters.metrics_contract import SCHEMA_VERSION, period_step

SECOND = 1_000_000
DAY = 86400
MAX_RANGE = 84 * DAY
MAX_BYTES = 2**53 - 1  # Exact JSON integer for the browser.
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _us(when: datetime) -> int:
    delta = when.astimezone(UTC) - _EPOCH
    return (delta.days * DAY + delta.seconds) * SECOND + delta.microseconds


def initialize(db: sqlite3.Connection) -> None:
    # Normalize variable-length IDs once, so a period scan is a contiguous
    # primary-key range. Empty ID is reserved for the physical WAN.
    db.execute("""CREATE TABLE IF NOT EXISTS period_series(
        id INTEGER PRIMARY KEY, subject TEXT NOT NULL UNIQUE)""")
    db.execute("""CREATE TABLE IF NOT EXISTS period_intervals(
        series INTEGER NOT NULL, ended INTEGER NOT NULL,
        duration INTEGER NOT NULL CHECK(duration > 0),
        rx INTEGER NOT NULL CHECK(rx >= 0), tx INTEGER NOT NULL CHECK(tx >= 0),
        PRIMARY KEY(series, ended)) WITHOUT ROWID""")
    db.execute("""CREATE TABLE IF NOT EXISTS period_baselines(
        source TEXT PRIMARY KEY, sampled INTEGER NOT NULL, identity TEXT)""")


def prune(db: sqlite3.Connection, now: datetime) -> None:
    # Daily job. Keep a day of headroom even at the oldest selectable edge.
    cutoff = _us(now) - (MAX_RANGE + DAY) * SECOND
    for series, in db.execute("SELECT id FROM period_series").fetchall():
        db.execute("DELETE FROM period_intervals WHERE series=? AND ended<=?", (series, cutoff))
    db.execute("""DELETE FROM period_series WHERE NOT EXISTS
                  (SELECT 1 FROM period_intervals WHERE series=period_series.id)""")


def _append(db, subject: str, start: int, end: int, rx: int, tx: int) -> None:
    db.execute("INSERT OR IGNORE INTO period_series(subject) VALUES (?)", (subject,))
    db.execute("""INSERT INTO period_intervals(series,ended,duration,rx,tx)
                  SELECT id,?,?,?,? FROM period_series WHERE subject=?""",
               (end, end - start, rx, tx, subject))


def record_wan(db, now: datetime, boot, indexes, interfaces, names, sample_interval: float) -> None:
    """Persist the counter baseline and the delta in one transaction, even at rollover."""
    end = _us(now)
    db.execute("BEGIN IMMEDIATE")
    old = db.execute("SELECT sampled, identity FROM period_baselines WHERE source='wan'").fetchone()
    if old and end <= old[0]:
        return
    current = None
    if boot and indexes and interfaces and indexes.keys() == set(names) and all(n in interfaces for n in names):
        current = [boot, indexes, {n: list(interfaces[n]) for n in names}]
    if current and old and old[1] and end - old[0] <= sample_interval * 1.75 * SECOND:
        prior = json.loads(old[1])
        if prior[:2] == current[:2]:
            deltas = [(current[2][n][0] - prior[2][n][0], current[2][n][1] - prior[2][n][1]) for n in names]
            if all(rx >= 0 and tx >= 0 for rx, tx in deltas):
                _append(db, "", old[0], end, sum(rx for rx, tx in deltas), sum(tx for rx, tx in deltas))
    db.execute("INSERT OR REPLACE INTO period_baselines VALUES ('wan',?,?)",
               (end, json.dumps(current) if current else None))


def interrupt_clients(db) -> None:
    # Keep the monthly restart checkpoint. A missing feed interrupts only
    # evidence of continuous period coverage, including across a restart.
    db.execute("DELETE FROM period_baselines WHERE source='clients'")


def record_clients(db, incoming: dict, previous: dict, deltas: dict) -> None:
    """Run inside the client_feed transaction. A partial set is not a subject total."""
    end = _us(datetime.fromisoformat(incoming["sampled_at"]))
    old = db.execute("SELECT sampled, identity FROM period_baselines WHERE source='clients'").fetchone()
    db.execute("INSERT OR REPLACE INTO period_baselines VALUES ('clients',?,?)",
               (end, incoming["snapshot_id"]))
    # The host publishes every 15 seconds. Do not bridge a lost publication.
    if not old or not previous or not 0 < end - old[0] <= 25 * SECOND:
        return
    if (previous["snapshot_id"] != old[1] or incoming["inventory_revision"] != previous["inventory_revision"]
            or _us(datetime.fromisoformat(previous["sampled_at"])) != old[0]):
        return

    def bindings(snapshot):
        grouped = {}
        for row in snapshot["traffic_samples"]:
            if row["path"] in ("direct", "vpn"):
                grouped.setdefault(row["subject_id"], set()).add((row["counter_key"], row["path"]))
        return grouped

    before = bindings(previous)
    for subject, keys in bindings(incoming).items():
        if before.get(subject) != keys or any(key not in deltas for key, _ in keys):
            continue
        rx = sum(deltas[key][0] for key, _ in keys)
        tx = sum(deltas[key][1] for key, _ in keys)
        _append(db, subject, old[0], end, rx, tx)


def _stamp(seconds):
    return datetime.fromtimestamp(seconds, UTC).isoformat()


def _values(rx, tx, coverage):
    if rx is not None and (rx < 0 or tx < 0 or rx + tx > MAX_BYTES):
        raise ValueError("Invalid period byte total")
    return {"rxBytes": rx if coverage else None, "txBytes": tx if coverage else None,
            "coveredSeconds": coverage / SECOND}


def report(db, start: int, end: int, subject_id: str | None, now: datetime) -> dict:
    if (start < 0 or end > int(now.timestamp()) or not 0 < end - start <= MAX_RANGE
            or subject_id is not None and (not subject_id.strip() or len(subject_id) > 256
                                            or not subject_id.isprintable())):
        raise ValueError("Invalid report boundaries")
    step = period_step(start, end)
    db.execute("BEGIN")
    row = db.execute("SELECT id FROM period_series WHERE subject=?", (subject_id or "",)).fetchone()
    buckets = []
    total_rx = total_tx = covered = 0
    for a in range(start, end, step):
        b = min(a + step, end)
        # Never prorate byte counts. Only samples wholly inside the requested
        # window qualify. Within it, assign bytes to the closing observation.
        rx = tx = None
        duration = 0
        if row:
            rx, tx, duration, first = db.execute("""
                SELECT sum(rx),sum(tx),coalesce(sum(duration),0),min(ended-duration)
                FROM period_intervals WHERE series=? AND ended>? AND ended<=? AND ended-duration>=?""",
                (row[0], a * SECOND, b * SECOND, start * SECOND)).fetchone()
            # Coverage, unlike bytes, is time. A sample can straddle a chart boundary.
            if first is not None and first < a * SECOND:
                spill = a * SECOND - first
                duration -= spill
                # Even if no observation closed in the previous bucket, the
                # elapsed time belongs there. Its bytes remain unknown, not 0.
                buckets[-1][4] += spill
                covered += spill
        buckets.append([a, b, rx, tx, duration])
        total_rx += rx or 0
        total_tx += tx or 0
        covered += duration
    if any(not 0 <= span <= (b - a) * SECOND for a, b, _, _, span in buckets):
        raise ValueError("Overlapping observations")
    return {
        "schema_version": SCHEMA_VERSION, "source": "fw_metrics", "status": "ok",
        "scope": "wan" if subject_id is None else "client", "clientId": subject_id,
        "period": {"startAt": _stamp(start), "endAt": _stamp(end), "stepSeconds": step},
        "empty": not covered, "complete": covered == (end - start) * SECOND,
        "totals": _values(total_rx, total_tx, covered),
        "buckets": [{"startAt": _stamp(a), "endAt": _stamp(b), **_values(rx, tx, duration)}
                    for a, b, rx, tx, duration in buckets],
    }
