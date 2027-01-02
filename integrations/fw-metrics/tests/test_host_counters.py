"""Pure fixtures. Every external read is replaced before collect is called."""
from copy import deepcopy
from datetime import UTC, datetime
import hashlib
from unittest import TestCase
from unittest.mock import patch

from host import counters


class HostCounterTests(TestCase):
    def setUp(self):
        self.items = [{"table": {"family": "inet", "name": "fwrouter_v2", "handle": 6}}]
        self.bindings = []
        for n, (path, direction, chains) in enumerate((
            ("direct", "tx", ["fwrouter_direct"]), ("direct", "rx", ["forward"]),
            ("vpn", "tx", ["fwrouter_vpn", "fwrouter_vpn_full"]), ("vpn", "rx", ["output"]),
        )):
            name = f"cnt_lan_device_{path}_{direction}"
            self.bindings.append({"counter_key": "nft:counter:" + name, "subject_id": "lan:device",
                                  "path": path, "direction": direction,
                                  "address_digest": hashlib.sha256(b"192.0.2.1").hexdigest()})
            self.items.append({"counter": {"family": "inet", "table": "fwrouter_v2", "handle": n + 4,
                                           "name": name, "bytes": n * 17}})
            address = {"match": {"op": "==", "left": {"payload": {"protocol": "ip",
                                "field": "saddr" if direction == "tx" else "daddr"}}, "right": "192.0.2.1"}}
            for chain in chains:
                for transport in ([None, "tcp", "udp"] if chain == "output" else [None]):
                    expr = []
                    if chain == "output":
                        expr.append({"match": {"op": "!=" if transport else "==",
                                              "left": {"meta": {"key": "mark"}}, "right": 512}})
                    if transport:
                        expr.append({"match": {"op": "==", "left": {"payload": {
                            "protocol": transport, "field": "sport"}}, "right": {"set": [5202, 5204]}}})
                    self.items.append({"rule": {"family": "inet", "table": "fwrouter_v2", "chain": chain,
                                                "expr": [*expr, deepcopy(address), {"counter": name}]}})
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

    def test_readiness_does_not_expose_samples_or_accept_incomplete_rules(self):
        self.assertEqual(counters.check_counters(), {
            "ok": True, "stage": "complete", "nft_expected": 4, "nft_matched": 4,
            "clients_expected": 1, "samples": 5, "inventory_revision": 9,
        })
        del self.items[1]
        self.assertEqual(counters.check_counters(), {
            "ok": False, "stage": "nft_rules", "nft_expected": 4, "nft_matched": 3, "clients_expected": 1,
        })
        del self.bindings[0]["address_digest"]
        self.assertEqual(counters.check_counters(), {"ok": False, "stage": "core_bindings"})
        self.core.side_effect = lambda _: dict(self.export("native-bindings"), bindings=[], client_counters=None)
        self.assertEqual(counters.check_counters(), {"ok": False, "stage": "core_bindings"})

    def test_readiness_binds_owners_even_when_counts_are_unchanged(self):
        pin = counters.bindings_digest(self.export("native-bindings"))
        self.bindings.reverse()
        self.assertTrue(counters.check_counters(pin)["ok"])
        self.clients["xray:subject:x"]["subject_id"] = "other"
        self.runtime[0]["subject_id"] = "other"
        report = counters.check_counters(pin)
        self.assertFalse(report["ok"])
        self.assertEqual(report["stage"], "bindings_changed")

    def test_exact_direction_identity_and_epoch(self):
        result = counters.collect()
        self.assertTrue(result["source_complete"])
        self.assertEqual(result["inventory_revision"], 9)
        rx, tx, _, _, client = result["traffic_samples"]
        self.assertEqual((rx["rx_bytes"], rx["tx_bytes"]), (17, 0))
        self.assertEqual((tx["rx_bytes"], tx["tx_bytes"]), (0, 0))
        self.assertEqual(client["metadata"], {"counter_epoch": "start"})
        self.assertEqual(rx["metadata"]["counter_epoch"], "nft:boot:ns:6:5")
        self.items[3]["counter"]["bytes"] = 20
        self.assertEqual(counters.collect()["traffic_samples"][0]["metadata"], rx["metadata"])
        self.items[0]["table"]["handle"] = 7
        self.assertNotEqual(counters.collect()["traffic_samples"][0]["metadata"], rx["metadata"])

    def test_checks_address_set_and_direction_in_each_chain(self):
        for binding in self.bindings:
            binding["address_digest"] = hashlib.sha256(b"2001:db8::1,2001:db8::2").hexdigest()
        for item in self.items:
            if "rule" in item:
                match = item["rule"]["expr"][-2]["match"]
                match["left"]["payload"]["protocol"] = "ip6"
                match["right"] = {"set": ["2001:db8::2", "2001:db8::1"]}
        self.assertTrue(counters.collect()["source_complete"])
        for index in (2, 4, 6, 7, 9, 10, 11):
            with self.subTest(index=index):
                bad = deepcopy(self.items)
                bad[index]["rule"]["expr"][-2]["match"]["right"] = "2001:db8::1"
                self.nft.return_value = bad
                with self.assertRaises(ValueError):
                    counters.collect()
        self.nft.return_value = self.items
        self.items[4]["rule"]["expr"][0]["match"]["left"]["payload"]["field"] = "saddr"
        with self.assertRaises(ValueError):
            counters.collect()

    def test_rejects_duplicate_wrong_chain_and_missing_binding(self):
        self.items.append(self.items[2])
        with self.assertRaises(ValueError):
            counters.collect()
        self.items.pop()
        self.items[2]["rule"]["chain"] = "forward"
        with self.assertRaises(ValueError):
            counters.collect()
        self.items[2]["rule"]["chain"] = "fwrouter_direct"
        self.bindings.pop()
        with self.assertRaises(ValueError):
            counters.collect()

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
        row = {"family": "inet", "table": "operator_table", "name": "mm_fwd_wan", "bytes": 91, "handle": 3}
        table = {"family": "inet", "table": "operator_table"}
        items = [{"table": {"family": "inet", "name": "operator_table", "handle": 4}},
                 {"counter": row}, {"chain": {**table, "name": "forward", "hook": "forward"}}]
        for direction in ("iifname", "oifname"):
            items.append({"rule": {**table, "chain": "forward", "expr": [
                {"match": {"op": "==", "left": {"meta": {"key": direction}}, "right": "eth0"}},
                {"counter": {"name": "mm_fwd_wan"}}]}})
        with patch.object(counters, "_nft", return_value=items) as nft:
            value, epoch = counters.wan_forwarded(*selector)
            self.assertEqual(value, 91)
            nft.assert_called_once_with("table", *selector[:2])
            row["handle"] += 1
            self.assertNotEqual(counters.wan_forwarded(*selector)[1], epoch)
            with self.assertRaises(ValueError):
                counters.wan_forwarded(*selector, iface="eth1")
            last = items.pop()
            with self.assertRaises(ValueError):
                counters.wan_forwarded(*selector)
            items.append(last)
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
