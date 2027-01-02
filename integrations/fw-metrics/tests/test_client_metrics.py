from contextlib import closing
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from client_metrics import ClientMetrics, initialize
import periods
from fwrouter_api.adapters.metrics_contract import validate_period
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

    def period(self, subject="user-a", seconds=120):
        end = int(self.now.timestamp())
        with closing(self.connect()) as db:
            result = periods.report(db, end - seconds, end, subject, self.now)
        validate_period(result, "fw_metrics", end - seconds, end, subject)
        return result

    def test_measured_intervals_need_continuous_subject_and_counter_set(self):
        def rows(n, epoch="a", subject="user-a"):
            values = [sample("a", n, n, epoch), sample("b", n, route="vpn"),
                      sample("z", 10*n, route="blocked")]
            return [dict(row, subject_id=subject) for row in values]

        self.collect("1", rows(100))
        self.assertTrue(self.period()["empty"])
        self.collect("2", rows(100), delay=15)
        self.assertEqual(self.period(seconds=15)["totals"], {"rxBytes": 0, "txBytes": 0, "coveredSeconds": 15})
        self.assertTrue(self.period(seconds=15)["complete"])
        self.collect("3", rows(109), delay=15)
        self.reader = ClientMetrics(str(self.feed), self.connect)
        self.reader.sample(self.now)
        self.assertTrue(self.period(seconds=14)["empty"])  # no interpolation
        self.collect("4", rows(200, "b"))
        self.collect("5", rows(300, "b", "user-b"))
        self.collect("6", rows(350, "b", "user-b"), delay=45)
        self.assertTrue(self.period("user-b")["empty"])
        self.collect("7", rows(355, "b", "user-b"))
        self.assertEqual(self.period("user-b")["totals"]["rxBytes"], 10)
        self.assertEqual(self.period()["totals"], {"rxBytes": 18, "txBytes": 9, "coveredSeconds": 30})
        self.assertFalse(self.period()["complete"])
        self.assertTrue(self.period(None)["empty"])

    def test_period_rejected_snapshot_interrupts_coverage_across_restart(self):
        self.collect("1", [sample("a", 9)])
        self.collect("2", [sample("a", 99)], source_complete=False)
        self.reader = ClientMetrics(str(self.feed), self.connect)
        self.collect("3", [sample("a", 20)])
        self.assertTrue(self.period()["empty"])
        self.collect("4", [sample("a", 27)])
        self.assertEqual(self.period()["totals"]["rxBytes"], 7)
        self.assertEqual(self.monthly()["traffic_monthly"][0]["direct_rx_bytes"], 18)

    def test_wan_graph_and_ledger_across_boundaries(self):
        start = int(self.now.timestamp())

        def observe(delay, n, idx=1, boot="boot"):
            self.now += timedelta(seconds=delay)
            with closing(self.connect()) as db, db:
                periods.record_wan(db, self.now, boot, {"wan": idx}, {"wan": (n, 2*n)}, ["wan"], 5)

        observe(0, 100)
        observe(5, 120)
        observe(0, 300)
        observe(5, 1)
        observe(5, 100, idx=2)
        observe(5, 130, idx=2, boot="new")
        observe(3578, 200)
        observe(5, 201)
        observe(3600, 350)
        result = self.period(None, int(self.now.timestamp()) - start)
        self.assertEqual(result["totals"], {"rxBytes": 21, "txBytes": 42, "coveredSeconds": 10})
        self.assertEqual([b["rxBytes"] for b in result["buckets"]], [20, 1, None])
        self.assertEqual([b["coveredSeconds"] for b in result["buckets"]], [7, 3, 0])
        # Exclude the initial observation. Only one interval remains, spanning
        # two chart buckets. The first is partially covered without a zero bar.
        shifted = self.period(None, int(self.now.timestamp()) - start - 1)
        self.assertEqual(shifted["totals"], {"rxBytes": 1, "txBytes": 2, "coveredSeconds": 5})
        self.assertEqual([b["rxBytes"] for b in shifted["buckets"]], [None, 1, None])
        self.assertEqual([b["coveredSeconds"] for b in shifted["buckets"]], [3, 2, 0])
        with closing(self.connect()) as db, db:
            periods.prune(db, self.now + timedelta(days=86))
        self.assertTrue(self.period(None, 8000)["empty"])
        for duration in (0, 84 * 86400 + 1):
            with self.assertRaises(ValueError):
                self.period(None, duration)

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

    def test_integer_overflow_rolls_back_whole_snapshot(self):
        self.collect("1", [sample("a", 0), sample("b", 0)])
        self.collect("2", [sample("a", 1), sample("b", 2**63 - 1)])
        self.assertFalse(self.collect("3", [sample("a", 2), sample("b", 1, epoch="b")])["source_complete"])
        with closing(self.connect()) as db:
            self.assertEqual(db.execute("SELECT direct_rx_bytes FROM client_months ORDER BY subject_id").fetchall(),
                             [(1,), (2**63 - 1,)])
            self.assertEqual(json.loads(db.execute("SELECT snapshot FROM client_feed").fetchone()[0])["snapshot_id"], "2")

    def test_oversized_archive_rejected_before_first_page(self):
        self.collect("1", [sample("a", 10)])
        with closing(self.connect()) as db, db:
            db.executemany("INSERT INTO client_months(period_month,subject_id) VALUES('2026-12',?)",
                           [(str(i) + "界" * 230,) for i in range(6000)])
        self.assertFalse(self.monthly()["source_complete"])
        with closing(self.connect()) as db, db:
            db.executemany("INSERT INTO client_months(period_month,subject_id) VALUES('2026-12',?)",
                           [(str(i),) for i in range(4001)])
        self.assertFalse(self.monthly()["source_complete"])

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
        report = check_only(self.source)
        self.assertEqual((report["sources"], report["client_months"]), (["core"], 2))
        self.assertEqual(report["projection"]["rows"], 26)
        self.assertTrue(report["projection"]["fits"])
        migrate(self.source, self.output)
        self.assertEqual((self.source / "fwrouter.db").read_bytes(), original)
        self.assertTrue((self.output / "history.sqlite3").is_file())
        self.assertTrue((self.output / "state.json").is_file())
        with closing(sqlite3.connect(self.output / "history.sqlite3")) as db:
            self.assertEqual(dict(db.execute("SELECT key, value FROM migration_meta")),
                             {"core_imported": "1", "format": "fw-metrics-v1", "core_last_month": "2026-12"})

        feed = self.root / "feed"
        now = datetime(2029, 1, 1, tzinfo=UTC)
        feed.write_text(json.dumps({"schema_version": 1, "source_complete": True, "inventory_revision": 5,
                                    "snapshot_id": "first", "sampled_at": now.isoformat(), "traffic_samples": []}))
        reader = ClientMetrics(str(feed), lambda: sqlite3.connect(self.output / "history.sqlite3"))
        reader.sample(now)
        self.assertEqual(len(reader.monthly(now, 500, 0, None)["traffic_monthly"]), 2)

    def test_root_publication_hands_directory_and_files_to_sampler(self):
        import os
        import stat
        from unittest.mock import patch

        self.core()
        owners = []

        def observe(fd, uid, gid):
            owners.append((stat.S_ISDIR(os.fstat(fd).st_mode), uid, gid))

        with patch("host.migrate.os.geteuid", return_value=0), patch("host.migrate.os.fchown", side_effect=observe):
            migrate(self.source, self.output)
        self.assertEqual(owners.count((True, 65532, 65532)), 1)
        self.assertEqual(owners.count((False, 65532, 65532)), len(list(self.output.iterdir())))
        self.assertEqual(self.output.stat().st_mode & 0o777, 0o700)

    def test_preflight_reports_growth_before_hitting_core_limits(self):
        self.core()
        with closing(sqlite3.connect(self.source / "fwrouter.db")) as db, db:
            db.executemany("INSERT INTO traffic_monthly VALUES (?, '2026-12',1,2,3,4,5,6,'unused')",
                           [(str(i),) for i in range(900)])
        report = check_only(self.source)
        self.assertEqual(report["capacity"]["pages"], 2)
        self.assertGreater(report["projection"]["pages"], 20)
        self.assertFalse(report["projection"]["fits"])
        with closing(sqlite3.connect(self.source / "fwrouter.db")) as db, db:
            db.execute("UPDATE traffic_monthly SET period_month='2026-13'")
        with self.assertRaises(ValueError):
            migrate(self.source, self.output)
        self.assertFalse(self.output.exists())
