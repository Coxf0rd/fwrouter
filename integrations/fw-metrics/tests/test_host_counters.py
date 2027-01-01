"""Pure fixtures. Every external read is replaced before collect is called."""
from datetime import UTC, datetime
from unittest import TestCase
from unittest.mock import patch

from host import counters


class HostCounterTests(TestCase):
    def setUp(self):
        self.items = [{"table": {"family": "inet", "name": "fwrouter_v2", "handle": 6}}]
        self.bindings = []
        for n, direction in enumerate(("tx", "rx")):
            name = "cnt_lan_device_direct_" + direction
            self.bindings.append({"counter_key": "nft:counter:" + name, "subject_id": "lan:device",
                                  "path": "direct", "direction": direction})
            self.items.append({"counter": {"family": "inet", "table": "fwrouter_v2", "handle": n + 4,
                                           "name": name, "bytes": n * 17}})
            self.items.append({"rule": {"family": "inet", "table": "fwrouter_v2", "expr": [{"counter": name}]}})
        self.clients = {"xray:subject:x": {"subject_id": "x", "path": "vpn", "source": "xray_api"}}
        self.runtime = [{"counter_key": "xray:subject:x", "subject_id": "x", "path": "vpn",
                         "rx_bytes": 4, "tx_bytes": 5, "metadata": {"source": "xray_api", "counter_epoch": "start"}}]
        self.nft = self.enterContext(patch.object(counters, "_nft", return_value=self.items))
        self.epoch = self.enterContext(patch.object(counters, "_network_epoch", return_value="nft:boot:ns"))
        self.core = self.enterContext(patch.object(counters, "_core", side_effect=self.export))

    def export(self, resource):
        base = {"schema_version": 1, "inventory_revision": 9, "complete": True}
        now = datetime.now(UTC).isoformat()
        if resource == "native-bindings":
            return {**base, "sampled_at": now, "bindings": self.bindings, "client_counters": self.clients}
        self.assertEqual(resource, "native-xray")
        return {**base, "collected_at": now, "enabled": True, "traffic_samples": self.runtime}

    def test_exact_direction_identity_and_epoch(self):
        result = counters.collect()
        self.assertTrue(result["source_complete"])
        self.assertEqual(result["inventory_revision"], 9)
        rx, tx, client = result["traffic_samples"]
        self.assertEqual((rx["rx_bytes"], rx["tx_bytes"]), (17, 0))
        self.assertEqual((tx["rx_bytes"], tx["tx_bytes"]), (0, 0))
        self.assertEqual(client["metadata"], {"counter_epoch": "start"})
        self.assertEqual(rx["metadata"]["counter_epoch"], "nft:boot:ns:6:5")
        self.items[3]["counter"]["bytes"] = 20
        self.assertEqual(counters.collect()["traffic_samples"][0]["metadata"], rx["metadata"])
        self.items[0]["table"]["handle"] = 7
        self.assertNotEqual(counters.collect()["traffic_samples"][0]["metadata"], rx["metadata"])

    def test_partial_or_misdirected_nft_fails_closed(self):
        for items in (self.items[:-1], self.items[1:], self.items + [self.items[1]]):
            self.nft.return_value = items
            with self.assertRaises(ValueError):
                counters.collect()
        self.nft.return_value = self.items
        self.items[1]["counter"]["table"] = "elsewhere"
        with self.assertRaises(ValueError):
            counters.collect()

    def test_unknown_provider_and_changed_inventory_fail_closed(self):
        self.clients["other:subject:y"] = {"subject_id": "y", "path": "direct", "source": "other"}
        with self.assertRaises(ValueError):
            counters.collect()
        del self.clients["other:subject:y"]

        def changed(resource):
            data = self.export(resource)
            if self.core.call_count >= 3:
                data["inventory_revision"] += 1
            return data

        self.core.reset_mock()
        self.core.side_effect = changed
        with self.assertRaises(ValueError):
            counters.collect()
        self.assertEqual(self.core.call_count, 3)

    def test_empty_inventory_skips_optional_runtime_and_nft(self):
        self.clients.clear()
        self.bindings.clear()
        self.assertEqual(counters.collect()["traffic_samples"], [])
        self.nft.assert_not_called()
        self.epoch.assert_not_called()
        self.assertEqual(self.core.call_count, 2)

    def test_wan_counter_is_scoped_to_the_selected_table(self):
        selector = ("inet", "operator_table", "mm_fwd_wan")
        row = {"family": "inet", "table": "operator_table", "name": "mm_fwd_wan", "bytes": 91}
        with patch.object(counters, "_nft", return_value=[{"counter": row}]) as nft:
            self.assertEqual(counters.wan_forwarded(*selector), 91)
            nft.assert_called_once_with("counter", *selector)
            row["table"] = "other"
            with self.assertRaises(ValueError):
                counters.wan_forwarded(*selector)

    def test_create_wan_counter_only_creates_when_dedicated_table_is_absent(self):
        with patch.object(counters, "_nft", return_value=[]) as nft, patch.object(counters.subprocess, "run") as run:
            run.return_value.returncode = 0
            counters.create_wan_counter("eth0")
            nft.assert_called_once_with("tables", "inet")
            run.assert_called_once()
            transaction = run.call_args.kwargs["input"]
            self.assertTrue(transaction.startswith(b"create table inet fw_metrics\n"))
            self.assertIn(b'iifname "eth0"', transaction)
            self.assertIn(b'oifname "eth0"', transaction)
            nft.return_value = [{"table": {"name": "fw_metrics"}}]
            counters.create_wan_counter("eth0")
            run.assert_called_once()
