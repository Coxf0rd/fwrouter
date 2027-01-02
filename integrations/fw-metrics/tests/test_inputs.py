from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from dns_inputs import dns_payload
from observations import runtime_counters
import sampler


class InterfaceTests(unittest.TestCase):
    def test_package_temperature_uses_identified_zone_without_working_hwmon(self):

        with tempfile.TemporaryDirectory() as work, patch.object(sampler, "HOST_SYS", work):
            thermal = Path(work) / "class/thermal/thermal_zone0"
            thermal.mkdir(parents=True)
            (thermal / "type").write_text("x86_pkg_temp")
            (thermal / "temp").write_text("48500")
            self.assertEqual(sampler._package_temperature(), 48.5)
            sensor = Path(work) / "class/hwmon/hwmon0"
            sensor.mkdir(parents=True)
            (sensor / "name").write_text("coretemp")
            (sensor / "temp1_label").write_text("Package id 0")
            self.assertEqual(sampler._package_temperature(), 48.5)
            (sensor / "temp1_input").write_text("0")
            self.assertEqual(sampler._package_temperature(), 48.5)
            (thermal / "type").write_text("unrelated")
            self.assertIsNone(sampler._package_temperature())

    def test_pending_minute_survives_interrupted_flush_and_replay(self):
        from contextlib import closing

        now = datetime(2027, 1, 2, tzinfo=UTC)
        with tempfile.TemporaryDirectory() as work, patch.multiple(
            sampler, STATE_FILE=str(Path(work) / "state.json"), HISTORY_FILE=str(Path(work) / "history.sqlite3"),
            _state=sampler._empty_state("2027-01"), _last_save=0, _last_history_flush=0,
            _last_history_bucket=None, _last_prune_day=None,
        ), patch.object(sampler, "_now", return_value=now):
            sampler._init_history_db(state_loaded=False)
            sampler._queue_minute_history(now, {"traffic_month": {}, "cpu": {"percent": 37}, "net": {}},
                                      12, sampler.SMOOTHING_SECONDS)
            with patch.object(sampler, "_history_db", side_effect=OSError), self.assertRaises(OSError):
                sampler._flush_history(force=True)
            for _ in range(2):
                sampler._state = sampler._empty_state("2027-01")
                sampler._init_history_db(state_loaded=sampler._load_state())
                self.assertIn("pending_minute", sampler._state)
                sampler._flush_history(force=True)
                self.assertNotIn("pending_minute", sampler._state)
            with closing(sampler._history_db()) as db:
                self.assertEqual(db.execute("SELECT cpu_percent, sample_count FROM metric_history").fetchall(),
                                 [(37, 12)])

    def test_restart_generations_and_repeated_feed(self):

        now = datetime(2027, 1, 2, tzinfo=UTC)
        with tempfile.TemporaryDirectory() as work, patch.multiple(
            sampler, WAN_IFACES=["wan"], STATE_FILE=str(Path(work) / "state.json"),
            HISTORY_FILE=str(Path(work) / "history.sqlite3"), _state=sampler._empty_state("2027-01"),
            _last_save=0, _last_history_flush=0, _last_prune_day=None,
        ), patch.object(sampler, "_now", return_value=now):
            sampler._init_history_db(state_loaded=False)

            def observe(tick, n, generation="a", boot="one", index=3):
                common = {"sampled": (now + timedelta(seconds=tick)).isoformat(), "epoch": generation * 64}
                return sampler._update_traffic(now, boot, {"wan": (n, n)}, dict(common, forwarded=n),
                                           dict(common, download=n, upload=n), {"wan": index})

            self.assertEqual(observe(1, 10)["status"], "warming")
            self.assertEqual(observe(1, 10)["vpn_download_bytes"], None)
            self.assertEqual(observe(2, 20)["direct_forwarded_bytes"], 10)
            sampler._flush_history(force=True)
            sampler._state = sampler._empty_state("2027-01")
            sampler._init_history_db(state_loaded=sampler._load_state())
            self.assertEqual(observe(3, 25)["vpn_download_bytes"], 15)
            self.assertEqual(observe(4, 500, "b", index=7)["status"], "warming")
            restored = observe(5, 503, "b", index=7)
            self.assertEqual([restored[k] for k in ("total_rx_bytes", "direct_forwarded_bytes", "vpn_upload_bytes")],
                             [18, 18, 18])
            self.assertEqual(observe(6, 900, "b", boot="two", index=7)["status"], "warming")
            self.assertEqual(observe(7, 902, "b", boot="two", index=7)["total_tx_bytes"], 20)
            self.assertEqual(observe(8, 1, "b", boot="two", index=7)["status"], "warming")
            self.assertEqual(observe(9, 4, "b", boot="two", index=7)["vpn_download_bytes"], 23)

    def test_one_uplink_cannot_hide_a_reset_on_another(self):

        with patch.object(sampler, "WAN_IFACES", ["first", "second"]), patch.object(sampler, "_previous_net", None):
            missing = {"down_mbps": None, "up_mbps": None}
            self.assertEqual(sampler._wan_rates(0, {"first": (200, 300), "second": (0, 0)}), missing)
            self.assertEqual(sampler._wan_rates(1, {"first": (10, 300), "second": (500, 300)}), missing)
            self.assertEqual(sampler._wan_rates(2, {"first": (125010, 300), "second": (500, 250300)}),
                             {"down_mbps": 1.0, "up_mbps": 2.0})
            self.assertEqual(sampler._wan_rates(3, None), missing)
            row = "  first: 1 0 0 0 0 0 0 0 2 0 0 0 0 0 0 0\n"
            with patch.object(sampler, "_read_text", return_value="header\nheader\n" + row) as read:
                self.assertIsNone(sampler._interfaces())
                read.return_value += row.replace("first", "second")
                self.assertEqual(sampler._interfaces(), {"first": (1, 2), "second": (1, 2)})
                read.return_value += row
                self.assertIsNone(sampler._interfaces())


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.feed = Path(directory.name) / "events"
        self.bindings = Path(directory.name) / "bindings"
        env = patch.dict(os.environ, DNS_EVENTS_FILE=str(self.feed), DNS_BINDINGS_FILE=str(self.bindings),
                         DNS_EVENTS_FORMAT="jsonl", DNS_EVENTS_EPOCH="era-1")
        env.start()
        self.addCleanup(env.stop)
        self.now = datetime.now(UTC).replace(microsecond=0)
        self.event = {"event_id": "id1", "subject_id": "device-1", "domain": "Example.test.",
                      "observed_at": self.now.isoformat()}

    def report(self):
        result = dns_payload()
        self.assertLessEqual(len(result), 2 * 1024 * 1024)
        return json.loads(result)

    def rejected(self):
        report = self.report()
        self.assertFalse(report["source_complete"])
        self.assertEqual(report["dns_events"], [])

    def test_journal_uses_lease_at_event_time_and_stable_cursor(self):
        os.environ["DNS_EVENTS_FORMAT"] = "dnsmasq_journal"
        before = self.now - timedelta(hours=1)
        after = self.now + timedelta(hours=1)
        def lease(start, end, subject):
            return json.dumps({"address": "192.0.2.3", "subject_id": subject,
                               "start_at": start.isoformat(), "end_at": end.isoformat()})

        old = lease(before, self.now, "old")
        new = lease(self.now, after, "new")
        self.bindings.write_text(new + "\n" + old)
        self.feed.write_text(json.dumps({
            "_COMM": "dnsmasq", "__CURSOR": "source-private",
            "__REALTIME_TIMESTAMP": str(int(self.now.timestamp()) * 1_000_000),
            "MESSAGE": "47 192.0.2.3/53210 query[A] Example.test from 192.0.2.3",
        }))
        first = self.report()
        self.assertEqual(first, self.report())
        item, = first["dns_events"]
        self.assertEqual(item["subject_id"], "new")
        self.assertEqual(item["domain"], "example.test")
        self.assertIsNone(item.get("traffic_bytes"))
        self.assertNotIn("source-private", str(first))
        self.assertNotIn("192.0.2.3", str(first))
        self.bindings.write_text(old)
        self.rejected()
        self.bindings.write_text(new + "\n" + lease(before, after, "other"))
        self.rejected()

    def test_shared_resolver_and_mapped_address_cannot_acquire_a_second_owner(self):
        from dns_inputs import dnsmasq_journal as journal

        def lease(address, **attrs):
            return json.dumps(dict(address=address, start_at=(self.now - timedelta(hours=1)).isoformat(),
                                   end_at=(self.now + timedelta(hours=1)).isoformat(), **attrs))

        shared = lease("192.0.2.3", shared=True)
        self.bindings.write_text(shared)
        mapping = journal.bindings(str(self.bindings))
        with self.assertRaises(KeyError):
            journal.lookup(mapping, "::ffff:192.0.2.3", self.now)
        self.bindings.write_text(shared + "\n" + lease("::ffff:192.0.2.3", subject_id="device-a"))
        with self.assertRaises(ValueError):
            journal.bindings(str(self.bindings))

    def test_only_explicitly_measured_zero_is_relayed(self):
        self.feed.write_text(json.dumps(dict(self.event, traffic_bytes=0)))
        self.rejected()
        self.feed.write_text(json.dumps(dict(self.event, traffic_bytes=0, traffic_attribution="measured")))
        report = self.report()
        self.assertTrue(report["source_complete"])
        self.assertEqual(report["dns_events"][0]["traffic_bytes"], 0)
        self.assertEqual(report["dns_events_epoch"], "era-1")
        self.assertEqual(report["sampled_at"], datetime.fromtimestamp(self.feed.stat().st_mtime, UTC).isoformat())

    def test_missing_stale_truncated_or_oversized_is_never_complete(self):
        self.rejected()
        self.feed.write_bytes(b"")
        self.assertTrue(self.report()["source_complete"])
        os.utime(self.feed, (0, 0))
        self.rejected()
        line = json.dumps(self.event) + "\n"
        for body in [line + "{", line * 4097, line + '{"a":1,"a":2}', "x" * (2 * 1024 * 1024 + 1)]:
            self.feed.write_text(body)
            self.rejected()
        self.bindings.symlink_to(self.feed)
        os.environ["DNS_EVENTS_FILE"] = str(self.bindings)
        self.rejected()

    def test_runtime_totals_are_optional_and_bounded(self):
        self.feed.write_text(json.dumps({"direct_forwarded_bytes": 0, "direct_epoch": "a" * 64,
                                         "vpn_upload_bytes": 1, "vpn_download_bytes": 2, "vpn_epoch": "b" * 64}))
        direct, vpn = runtime_counters(str(self.feed))
        self.assertEqual((direct["forwarded"], vpn["download"], vpn["upload"]), (0, 2, 1))
        self.assertNotEqual(direct["epoch"], vpn["epoch"])
        stamp = self.now.timestamp() - 50
        os.utime(self.feed, (stamp, stamp))
        self.assertEqual(runtime_counters(str(self.feed), max_age=45), (None, None))
        self.feed.write_text('{"direct_forwarded_bytes":false}')
        self.assertEqual(runtime_counters(str(self.feed)), (None, None))
