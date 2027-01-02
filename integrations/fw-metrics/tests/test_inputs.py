from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from dns_inputs import dns_payload
from observations import runtime_counters


class InterfaceTests(unittest.TestCase):
    def test_one_uplink_cannot_hide_a_reset_on_another(self):
        import app

        with patch.object(app, "WAN_IFACES", ["first", "second"]), patch.object(app, "_previous_net", None):
            missing = {"down_mbps": None, "up_mbps": None}
            self.assertEqual(app._wan_rates(0, {"first": (200, 300), "second": (0, 0)}), missing)
            self.assertEqual(app._wan_rates(1, {"first": (10, 300), "second": (500, 300)}), missing)
            self.assertEqual(app._wan_rates(2, {"first": (125010, 300), "second": (500, 250300)}),
                             {"down_mbps": 1.0, "up_mbps": 2.0})
            self.assertEqual(app._wan_rates(3, None), missing)
            row = "  first: 1 0 0 0 0 0 0 0 2 0 0 0 0 0 0 0\n"
            with patch.object(app, "_read_text", return_value="header\nheader\n" + row) as read:
                self.assertIsNone(app._interfaces())
                read.return_value += row.replace("first", "second")
                self.assertEqual(app._interfaces(), {"first": (1, 2), "second": (1, 2)})
                read.return_value += row
                self.assertIsNone(app._interfaces())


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
        self.feed.write_text('{"direct_forwarded_bytes":0,"vpn_upload_bytes":1,"vpn_download_bytes":2}')
        self.assertEqual(runtime_counters(str(self.feed)), (0, {"download": 2, "upload": 1}))
        stamp = self.now.timestamp() - 50
        os.utime(self.feed, (stamp, stamp))
        self.assertEqual(runtime_counters(str(self.feed), max_age=45), (None, None))
        self.feed.write_text('{"direct_forwarded_bytes":false}')
        self.assertEqual(runtime_counters(str(self.feed)), (None, None))
