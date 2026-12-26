"""Integration checks against a fresh temporary SQLite fixture (no HTTP/network)."""

from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from backend import Backend, Rejected
from seed import connect, create, verify


class LabTests(unittest.TestCase):
    def setUp(self):
        self.folder = TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.path = Path(self.folder.name) / "fwrouter-test.db"
        create(self.path)
        self.db = connect(self.path)
        self.addCleanup(self.db.close)
        self.api = Backend(self.db)

    def finish(self, job, reader):
        self.assertEqual(job["state"], "queued")
        self.api.sql("UPDATE jobs SET ready_at=0 WHERE job_id=?", (job["id"],))
        return reader(job["id"])

    def test_seed_and_links(self):
        verify(self.db)
        self.assertEqual(self.api.one("PRAGMA integrity_check")[0], "ok")
        self.assertFalse(self.api.rows("PRAGMA foreign_key_check"))
        for query, total in [
            ("SELECT count(*) FROM servers WHERE inventory_state='active'", 38),
            ("SELECT count(*) FROM servers WHERE inventory_state='missing'", 630),
            ("SELECT sum(vpn_auto) FROM server_preferences", 134),
            ("SELECT count(*) FROM subjects WHERE is_active=1", 107),
        ]:
            self.assertEqual(self.api.one(query)[0], total)
        s = self.api.getServerInventory()
        self.assertIsNone(s["activeServerId"])
        self.assertEqual(s["selection"]["targetServerId"], "vpn-0001")
        self.assertEqual(s["routing"]["mode"], "DIRECT")

    def test_auto_remains_available_without_candidates(self):
        a = self.api
        self.finish(a.setServerSelection({"mode": "manual", "serverId": "vpn-0002"}), a.getServerOperation)
        before = a.getServerInventory()["selection"]
        self.assertEqual(before["targetServerId"], "vpn-0002")
        self.assertTrue(before["autoAvailable"])
        self.assertTrue(before["autoCandidateAvailable"])

        a.sql("UPDATE server_ping_state SET status='stale'")
        selection = a.getServerInventory()["selection"]
        self.assertEqual(selection["mode"], "manual")
        self.assertEqual(selection["targetServerId"], "vpn-0002")
        self.assertTrue(selection["autoAvailable"])
        self.assertFalse(selection["autoCandidateAvailable"])
        self.finish(a.setServerSelection({"mode": "auto"}), a.getServerOperation)
        selection = a.getServerInventory()["selection"]
        self.assertEqual(selection["mode"], "auto")
        self.assertIsNone(selection["targetServerId"])
        self.assertTrue(selection["autoAvailable"])
        self.assertFalse(selection["autoCandidateAvailable"])

    def test_routing_selection_priority_and_ping(self):
        a = self.api
        j = a.setRoutingSettings({"mode": "VPN"})
        self.assertEqual(a.route()["desired_mode"], "VPN")
        self.assertEqual(a.route()["applied_mode"], "DIRECT")
        self.assertEqual(self.finish(j, a.getServerOperation)["state"], "succeeded")
        self.assertEqual(a.getServerInventory()["activeServerId"], "vpn-0001")
        self.finish(
            a.setServerSelection({"mode": "manual", "serverId": "vpn-0002"}),
            a.getServerOperation,
        )
        self.assertEqual(a.getServerInventory()["activeServerId"], "vpn-0002")
        a.setDemoFailure("priority")
        j = a.setServerAuto("vpn-0002", {"priority": 42})
        self.assertEqual(self.finish(j, a.getServerOperation)["state"], "failed")
        self.assertEqual(
            a.one(
                "SELECT vpn_auto_priority FROM server_preferences WHERE server_id='vpn-0002'"
            )[0],
            0,
        )
        self.finish(a.setServerAuto("vpn-0002", {"priority": 42}), a.getServerOperation)
        j = a.checkServers(None)
        reply = self.finish(j, a.getServerOperation)
        self.assertEqual(reply["progress"]["total"], 38)
        self.assertTrue(
            any(x["check"]["state"] == "failed" for x in reply["progress"]["checks"])
        )
        self.assertEqual(a.getServerInventory()["activeServerId"], "vpn-0002")
        self.assertEqual(
            a.one(
                "SELECT vpn_auto,vpn_auto_priority FROM server_preferences WHERE server_id='vpn-0002'"
            )[:],
            (1, 42),
        )
        self.finish(a.setServerSelection({"mode": "auto"}), a.getServerOperation)
        self.assertEqual(a.getServerInventory()["activeServerId"], "vpn-0001")
        self.db.commit()
        with closing(connect(self.path)) as fresh:
            self.assertEqual(Backend(fresh).route()["applied_mode"], "VPN")

    def test_reports_and_client(self):
        a = self.api
        for w in (1, 2, 3, 4, 8, 12):
            r = a.getTrafficReport({"weeks": w})
            self.assertEqual(r["period"]["weeks"], w)
            self.assertEqual(len(r["buckets"]), w * 7 if w <= 4 else w)
            for key in ("rxBytes", "txBytes"):
                for agg in ("buckets", "devices", "categories"):
                    self.assertEqual(r["totals"][key], sum(x[key] for x in r[agg]))
                self.assertEqual(
                    r["totals"][key], sum(x[key] for x in r["routes"].values())
                )
            self.assertEqual(r["activeClients"], len(r["devices"]))
        c = a.getClientTraffic("subject-001", {"weeks": 4})
        self.assertEqual(c["dns"]["trafficAttribution"], "measured")
        self.assertTrue(all(x["domain"].endswith(".test") for x in c["dns"]["items"]))
        self.assertNotIn(
            "trafficAttribution", a.getClientTraffic("subject-002", {"weeks": 4})["dns"]
        )
        self.assertTrue(a.getClientTraffic("subject-016", {"weeks": 1})["empty"])
        a.updateInventoryDevice(
            "subject-001", dict(name="Ноутбук стенда", ingress="VPN", egress="DIRECT")
        )
        self.assertEqual(a.getClientDetails("subject-001")["name"], "Ноутбук стенда")

    def test_subscription_and_module_isolation(self):
        a = self.api
        with self.assertRaises(Rejected):
            a.addSubscription({"url": "https://example.com/real"})
        src = a.addSubscription({"url": "https://synthetic.example.test/list"})["id"]
        self.assertEqual(a.getSubscriptions()["sources"][-1]["serverCount"], 0)
        self.assertTrue(
            any(x.get("error") for x in a.refreshSubscriptions(None)["items"])
        )
        a.removeSubscription(src)
        a.removeSubscription("src-2")
        self.assertEqual(len(a.getServerInventory()["items"]), 668)
        self.assertFalse(a.rows("PRAGMA foreign_key_check"))
        j = a.runModuleAction(
            dict(
                action="create",
                typeId="metrics",
                name="Тест",
                config=dict(host="device.example.test", port=443),
            )
        )
        m = self.finish(j, a.getModuleOperation)["moduleId"]
        self.assertIn(m, [r["id"] for r in a.getModules()["items"]])
        self.finish(
            a.runModuleAction(dict(action="remove", moduleId=m)), a.getModuleOperation
        )
        j = a.createExternalConnection(
            dict(
                typeId="demo-peer",
                name="Тестовый узел",
                config=dict(address="192.0.2.200"),
            )
        )
        key = self.finish(j, a.getExternalConnectionOperation)["connectionId"]
        self.assertTrue(
            a.one(
                "SELECT 1 FROM external_connection_generated_state WHERE connection_id=?",
                (key,),
            )
        )

    def test_refilter_keeps_manual_and_rejects_real_database(self):
        a = self.api
        before = a.getRules()["rawRules"]
        a.setDemoFailure("rules")
        out = self.finish(a.startRefilterUpdate(), a.getRefilterOperation)
        self.assertEqual(out["state"], "failed")
        self.assertEqual(a.getRules()["rawRules"], before)
        self.assertEqual(out["phases"]["validation"], "failed")
        bad = Path(self.folder.name) / "other.db"
        with closing(connect(bad)) as db:
            db.execute("CREATE TABLE data(x)")
            db.commit()
            with self.assertRaises(ValueError):
                verify(db)


if __name__ == "__main__":
    unittest.main()
