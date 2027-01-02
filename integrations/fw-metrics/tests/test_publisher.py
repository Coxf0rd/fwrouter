"""Host -> read-only service contract, without sockets, journal or privileges."""
from argparse import Namespace
from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
import tempfile
from unittest import TestCase
from unittest.mock import patch

from dns_inputs import dns_payload
from host import domains, publish


class ControllerGenerationTests(TestCase):
    def test_listener_change_during_read_invalidates_totals(self):
        from io import StringIO

        def listener(inode):
            return StringIO(f"0: 0100007F:2382 00000000:0000 0A 0:0 00:0 0 0 0 {inode}\n")

        with patch.object(domains, "_config_identity", return_value=(1,)), \
                patch.object(domains, "_generated_secret", return_value="fixture"), \
                patch.object(domains, "HTTPConnection") as client, \
                patch.object(Path, "read_text", return_value="test-boot"), \
                patch.object(Path, "open", side_effect=[listener(10), listener(10), listener(10), listener(11)]):
            response = client.return_value.getresponse.return_value
            response.status = 200
            response.read.return_value = b'{"uploadTotal":10,"downloadTotal":20,"connections":[]}'
            _, totals = domains.mihomo_connections(9090, config=Path("fixture"))
            self.assertEqual(len(totals["vpn_epoch"]), 64)
            with self.assertRaises(ValueError):
                domains.mihomo_connections(9090, config=Path("fixture"), totals_only=True)


class PublisherTests(TestCase):
    def test_readiness_checks_both_aggregates_without_publication(self):
        argv = ["publish", "--check-counters", "--wan-counter", "inet", "example", "wan",
                "--expected-wan-interface", "eth1", "--mihomo-totals-port", "9090"]
        with patch("sys.argv", argv), patch("builtins.print") as output, patch.object(publish, "run") as run, \
                patch.object(publish.counters, "check_counters", return_value={"ok": True}), \
                patch.object(publish.counters, "wan_forwarded", side_effect=ValueError("private")) as wan, \
                patch.object(domains, "mihomo_connections", return_value=(None, {"vpn_epoch": "private"})):
            self.assertEqual(publish.main(), 1)
            wan.assert_called_once_with("inet", "example", "wan", iface="eth1")
            self.assertEqual(json.loads(output.call_args.args[0]), {"ok": False, "wan_ready": False, "vpn_ready": True})
            run.assert_not_called()

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / "inputs").mkdir(mode=0o700)
        self.feed = self.root / "inputs/dns-events.jsonl"
        self.enterContext(patch.dict(os.environ, DNS_EVENTS_FILE=str(self.feed), DNS_EVENTS_FORMAT="jsonl"))
        self.enterContext(patch.object(publish, "INPUT_GID", os.getgid()))
        self.now = datetime.now(UTC) - timedelta(seconds=40)
        self.bindings = self.root / "bindings.jsonl"
        self.bindings.write_text(json.dumps({
            "address": "192.0.2.9", "subject_id": "lan:one",
            "start_at": (self.now - timedelta(hours=1)).isoformat(),
            "end_at": (self.now + timedelta(hours=1)).isoformat(),
        }))
        self.connection = {"id": "private", "start": (self.now - timedelta(seconds=5)).isoformat(),
                           "metadata": {"sourceIP": "192.0.2.9", "sniffHost": "Example.test"},
                           "download": 101, "upload": 33}
        self.enterContext(patch.object(domains, "mihomo_connections", return_value=([self.connection], {"vpn_download_bytes": 1000, "vpn_upload_bytes": 120, "vpn_epoch": "a" * 64})))
        self.enterContext(patch.object(domains.subprocess, "run", side_effect=self.journal))

    def journal(self, argv, *, stdout, **kwargs):
        self.assertEqual(argv[0], "/usr/bin/journalctl")
        for message in ["reply example.test is 192.0.2.5", "query[A] Example.test from 192.0.2.9"]:
            stdout.write(json.dumps({"_COMM": "dnsmasq", "__CURSOR": "private",
                                     "__REALTIME_TIMESTAMP": str(int(self.now.timestamp() * 1_000_000)),
                                     "MESSAGE": message}).encode() + b"\n")

    def observe(self, seconds):
        publish.publish_domains(self.root, str(self.bindings), 9090, True, self.now + timedelta(seconds=seconds),
                                [self.connection], controller_epoch="a" * 64)
        batch = json.loads(dns_payload())
        self.assertTrue(batch["source_complete"])
        self.assertNotIn("private", str(batch))
        self.assertNotIn("192.0.2.", str(batch))
        return batch["dns_events"]

    def test_journal_and_flow_are_independent_across_failed_publication(self):
        query, = self.observe(0)
        self.assertEqual(query["queries"], 1)
        self.connection.update(download=112, upload=37)
        original = publish.atomic

        def interrupted(path, data, *, shared):
            if shared:
                raise OSError("publication interrupted")
            original(path, data, shared=False)

        with patch.object(publish, "atomic", side_effect=interrupted), self.assertRaises(OSError):
            self.observe(10)
        replay, flow = self.observe(20)
        self.assertEqual(replay, query)
        self.assertEqual((flow["queries"], flow["traffic_bytes"], flow["kind"]), (0, 15, "flow"))
        self.assertEqual((flow["domain"], flow["subject_id"]), (None, "lan:one"))
        self.assertEqual(flow["domain_attribution"], "unverified")
        self.assertEqual(self.observe(30), [query, flow])
        self.assertEqual(self.feed.stat().st_mode & 0o777, 0o640)
        self.assertEqual((self.root / "flows.json").stat().st_mode & 0o777, 0o600)

    def test_no_inference_from_cached_name_or_new_lease_or_reset(self):
        query, = self.observe(0)
        self.connection.update(download=3, upload=4)
        self.assertEqual(self.observe(5), [query])
        self.connection.update(download=8, upload=9)
        meta = self.connection["metadata"]
        meta["host"] = meta.pop("sniffHost")
        _, flow = self.observe(10)
        self.assertIsNone(flow["domain"])
        self.assertEqual(flow["traffic_bytes"], 10)
        meta["sniffHost"] = "Example.test"
        self.connection["start"] = (self.now - timedelta(hours=2)).isoformat()
        self.assertEqual(self.observe(15), [query, flow])
        self.assertEqual(json.loads((self.root / "flows.json").read_text())["counters"], {})

    def test_ech_multiplexing_and_short_lived_connections(self):
        self.connection["metadata"]["sniffHost"] = "cloudflare-ech.com"
        self.observe(0)
        self.connection.update(download=105, upload=41)
        self.connection["metadata"]["sniffHost"] = "another.example"
        _, flow = self.observe(5)
        self.assertIsNone(flow["domain"])
        self.assertEqual(flow["traffic_bytes"], 12)
        self.connection.update(id="short", start=(self.now + timedelta(seconds=6)).isoformat(), download=3, upload=7)
        _, _, short = self.observe(10)
        self.assertEqual((short["queries"], short["traffic_bytes"]), (0, 10))
        for path in (self.feed, self.root / "flows.json"):
            self.assertNotIn("cloudflare-ech.com", path.read_text())
            self.assertNotIn("another.example", path.read_text())
        self.connection.update(download=900)
        self.assertEqual(self.observe(191), [])  # gap, no invented delta or old query

    def test_quiet_journal_and_access_failure_are_distinct(self):
        args = Namespace(counters=False, dnsmasq=True, mihomo_port=None, mihomo_totals_port=None, mihomo_config=None,
                         bindings=str(self.bindings), create_wan_counter=None, wan_counter=None)
        with patch.object(domains.subprocess, "run", return_value=None):
            self.assertEqual(publish.run(args, self.root), 0)
        self.assertTrue(json.loads(dns_payload())["source_complete"])

        def denied(*args, stderr, **kwargs):
            stderr.write(b"access denied")

        with patch.object(domains.subprocess, "run", side_effect=denied):
            self.assertEqual(publish.run(args, self.root), 1)
        self.assertFalse(json.loads(dns_payload())["source_complete"])
        self.assertNotIn("access denied", self.feed.read_text())

    def test_publisher_keeps_client_and_aggregate_feeds_independent(self):
        from host import counters
        args = Namespace(counters=True, dnsmasq=True, mihomo_port=9090, mihomo_totals_port=None, mihomo_config=None, bindings=str(self.bindings),
                         create_wan_counter=None, expected_wan_interface="eth1",
                         wan_counter=["inet", "fw_metrics", "mm_fwd_wan"])
        with patch.object(counters, "wan_forwarded", return_value=(42, "b" * 64)) as wan, \
                patch.object(counters, "collect", return_value={"snapshot_id": "one"}):
            self.assertEqual(publish.run(args, self.root), 0)
            wan.assert_called_once_with(*args.wan_counter, iface="eth1")
        totals = json.loads((self.root / "inputs/counters.json").read_bytes())
        self.assertEqual(totals, {"direct_forwarded_bytes": 42, "direct_epoch": "b" * 64,
                                  "vpn_download_bytes": 1000, "vpn_upload_bytes": 120, "vpn_epoch": "a" * 64})
        self.assertEqual(json.loads((self.root / "inputs/traffic.json").read_bytes()), {"snapshot_id": "one"})
        self.assertEqual(len(json.loads(dns_payload())["dns_events"]), 1)

        args.mihomo_port = None
        args.dnsmasq = False
        with patch.object(counters, "wan_forwarded", side_effect=ValueError), \
                patch.object(counters, "collect", side_effect=ValueError):
            self.assertEqual(publish.run(args, self.root), 1)
        self.assertEqual(json.loads((self.root / "inputs/counters.json").read_bytes()), {})
        current = json.loads((self.root / "inputs/traffic.json").read_bytes())
        self.assertFalse(current["source_complete"])
        self.assertNotIn("traffic_samples", current)

    def test_totals_only_does_not_read_bindings_or_publish_events(self):
        args = Namespace(counters=False, dnsmasq=False, mihomo_port=None, mihomo_totals_port=9090,
                         mihomo_config=None, bindings="/missing/bindings", create_wan_counter=None, wan_counter=None)
        with patch.object(domains, "mihomo_connections", return_value=([], {"vpn_download_bytes": 6, "vpn_upload_bytes": 8})) as read:
            self.assertEqual(publish.run(args, self.root), 0)
        read.assert_called_once_with(9090, config=None, totals_only=True)
        totals = json.loads((self.root / "inputs/counters.json").read_bytes())
        self.assertEqual(totals, {"vpn_download_bytes": 6, "vpn_upload_bytes": 8})
        self.assertFalse(self.feed.exists())

    def test_invalid_dns_bindings_do_not_interrupt_aggregate_totals(self):
        args = Namespace(counters=False, dnsmasq=False, mihomo_port=9090, mihomo_totals_port=None,
                         mihomo_config=None, bindings=str(self.root / "absent"), create_wan_counter=None, wan_counter=None)
        self.assertEqual(publish.run(args, self.root), 1)
        self.assertFalse(self.feed.exists())
        self.assertEqual(json.loads((self.root / "inputs/counters.json").read_bytes())["vpn_upload_bytes"], 120)
