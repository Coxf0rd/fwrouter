from contextlib import closing
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from client_metrics import ClientMetrics, initialize
from host.migrate import check_only, migrate


def sample(key, rx, tx=0, epoch="a", route="direct"):
    return {"counter_key": key, "subject_id": "user-" + key, "path": route,
            "rx_bytes": rx, "tx_bytes": tx, "metadata": {"counter_epoch": epoch}}


class ClientCounterTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.feed = Path(directory.name) / "traffic.json"
        self.now = datetime(2026, 12, 31, 23, 58, tzinfo=UTC)
        self.reader = ClientMetrics(str(self.feed), self.connect)
        db = self.connect()
        initialize(db)
        db.close()

    def connect(self):
        return sqlite3.connect(self.feed.with_suffix(".db"))

    def collect(self, key, rows, delay=1, **overrides):
        self.now += timedelta(seconds=delay)
        data = {"schema_version": 1, "source_complete": True, "inventory_revision": 5,
                "snapshot_id": key, "sampled_at": self.now.isoformat(), "traffic_samples": rows}
        self.feed.write_text(json.dumps({**data, **overrides}))
        self.reader.sample(self.now)
        return self.reader.traffic(self.now)

    def monthly(self, offset=0, sid=None):
        return self.reader.monthly(self.now, 1, offset, sid)

    def test_baseline_replay_reset_and_month_rollover(self):
        self.collect("1", [sample("a", 100, 50)])
        self.assertEqual(self.monthly()["traffic_monthly"], [])
        self.collect("2", [sample("a", 102, 50)])
        snapshot = self.monthly()
        row, = snapshot["traffic_monthly"]
        self.assertEqual((row["direct_rx_bytes"], row["direct_tx_bytes"]), (2, 0))
        self.assertIsNone(row["vpn_rx_bytes"])
        self.reader = ClientMetrics(str(self.feed), self.connect)
        self.reader.sample(self.now)
        self.assertEqual(self.monthly(), snapshot)
        self.collect("3", [sample("a", 5, 1, epoch="b")])
        self.assertEqual(self.monthly()["traffic_monthly"][0]["total_direct_bytes"], 8)
        self.collect("4", [sample("a", 6, 1, epoch="b")], delay=120)
        self.assertEqual(self.monthly()["traffic_monthly"][0]["period_month"], "2027-01")
        self.assertEqual(self.monthly()["traffic_monthly"][0]["total_direct_bytes"], 1)
        self.assertFalse(self.monthly(1, "3")["source_complete"])
        self.assertEqual(self.monthly(1, "4")["traffic_monthly"][0]["period_month"], "2026-12")
        self.assertFalse(self.collect("2", [sample("a", 9, 1, epoch="b")])["source_complete"])

    def test_rejection_preserves_all_baselines(self):
        initial = [sample("a", 1), sample("b", 10)]
        self.collect("1", initial)
        for key, rows, extra in [
            ("1", initial, {}),
            ("2", initial, {"source_complete": False}),
            ("3", initial, {"inventory_revision": 4}),
            ("4", initial, {"sampled_at": self.now.isoformat()}),
            ("5", [sample("a", 10), sample("b", 0)], {}),
            ("6", initial * 2, {}),
            ("7", [sample("a", False)], {}),
        ]:
            self.assertFalse(self.collect(key, rows, **extra)["source_complete"])
            self.assertFalse(self.monthly()["source_complete"])
        self.collect("8", [sample("a", 11), sample("b", 10)])
        self.assertEqual(self.monthly()["traffic_monthly"][0]["direct_rx_bytes"], 10)
        self.assertEqual(self.monthly(1, "8")["traffic_monthly"][0]["direct_rx_bytes"], 0)
        self.assertFalse(self.reader.traffic(self.now + timedelta(hours=1))["source_complete"])

    def test_unavailable_until_complete_and_fresh(self):
        self.reader.sample(self.now)
        self.assertFalse(self.reader.traffic(self.now)["source_complete"])
        self.collect("1", [sample("x", 1)])
        self.assertEqual(self.reader.traffic(self.now)["source"], "fw_metrics")
        self.feed.write_bytes(b"{")
        self.reader.sample(self.now)
        self.assertFalse(self.reader.traffic(self.now)["source_complete"])





class CanonicalMigrationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self.root, ignore_errors=True))
        self.source = self.root / "offline"
        self.source.mkdir()
        self.output = self.root / "new"

    def core(self):
        with closing(sqlite3.connect(self.source / "fwrouter.db")) as db, db:
            db.execute("""CREATE TABLE traffic_monthly(subject_id, period_month, direct_rx_bytes,
                        direct_tx_bytes, vpn_rx_bytes, vpn_tx_bytes, blocked_rx_bytes, blocked_tx_bytes, updated_at)""")
            db.executemany("INSERT INTO traffic_monthly VALUES (?,?,1,2,3,4,5,6,'unused')",
                           [("user-a", "2026-12"), ("user-b", "2026-12")])

    def test_core_import_is_canonical_and_preserves_source(self):
        self.core()
        original = (self.source / "fwrouter.db").read_bytes()
        self.assertEqual(check_only(self.source), {"sources": ["core"], "client_months": 2})
        migrate(self.source, self.output)
        self.assertEqual((self.source / "fwrouter.db").read_bytes(), original)
        self.assertTrue((self.output / "history.sqlite3").is_file())
        self.assertTrue((self.output / "state.json").is_file())
        with closing(sqlite3.connect(self.output / "history.sqlite3")) as db:
            self.assertEqual(dict(db.execute("SELECT key, value FROM migration_meta")),
                             {"core_imported": "1", "format": "fw-metrics-v1"})
