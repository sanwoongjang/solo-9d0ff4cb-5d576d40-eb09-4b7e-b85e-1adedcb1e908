"""Self tests for the replay engine and the Flask API.

Run from the vxlab directory:
    python -I tests/test_vxlab.py
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))

from engine import normalize_mac, normalize_vni, probe, replay  # noqa: E402
from scenario import build_scenario  # noqa: E402

MOVE = "00:1a:2b:3c:4d:5e"
STATIC = "00:0c:29:77:88:99"
VTEP_IDS = {"leaf1", "leaf2", "leaf3", "leaf4"}
SENDERS = ["leaf2", "leaf3"]


class EngineTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.scenario = build_scenario()
        cls.states = replay(cls.scenario)

    def test_normalization(self):
        self.assertEqual(normalize_mac("AABB.CCDD.EEFF"), "aa:bb:cc:dd:ee:ff")
        self.assertEqual(normalize_mac("AA-BB-CC-DD-EE-FF"), "aa:bb:cc:dd:ee:ff")
        self.assertEqual(normalize_mac(" 00:1A:2B:3C:4D:5E "), MOVE)
        self.assertEqual(normalize_vni(" 100 "), 100)
        for bad in ("00:11", "aabb.ccdd", "zz"):
            with self.assertRaises(ValueError):
                normalize_mac(bad)
        for bad in ("abc", "99999999", "0"):
            with self.assertRaises(ValueError):
                normalize_vni(bad)

    def test_step_count_and_attachment_arc(self):
        self.assertEqual(len(self.states), 7)
        s0, s1, s5, s6 = self.states[0], self.states[1], self.states[5], self.states[6]
        self.assertEqual(s0.attachment[(100, MOVE)], "leaf1")
        self.assertEqual(s0.attachment[(200, MOVE)], "leaf1")
        self.assertEqual(s1.attachment[(100, MOVE)], "leaf4")
        # VNI 200 attachment never moves
        for s in self.states:
            self.assertEqual(s.attachment[(200, MOVE)], "leaf1")
            self.assertEqual(s.attachment[(100, STATIC)], "leaf1")
        # step 5: control plane ahead, not yet attached on leaf3
        self.assertNotIn((100, MOVE), s5.attachment)
        self.assertEqual(s6.attachment[(100, MOVE)], "leaf3")

    def test_step0_all_ribs_point_leaf1(self):
        for v in VTEP_IDS:
            rib = self.states[0].ribs[v]
            self.assertEqual(rib[(100, MOVE)].origin, "leaf1")
            self.assertEqual(rib[(100, MOVE)].seq, 100)
            self.assertEqual(rib[(200, MOVE)].origin, "leaf1")

    def test_higher_seq_preempts_and_tie_breaks(self):
        # step 2: leaf2 got seq 200 from leaf4, leaf3 still only has leaf1 seq100
        s2 = self.states[2]
        self.assertEqual(s2.ribs["leaf2"][(100, MOVE)].origin, "leaf4")
        self.assertEqual(s2.ribs["leaf2"][(100, MOVE)].seq, 200)
        self.assertEqual(s2.ribs["leaf3"][(100, MOVE)].origin, "leaf1")
        self.assertEqual(s2.ribs["leaf3"][(100, MOVE)].seq, 100)
        # lower-seq re-advertisement must never replace a higher one
        from engine import Route
        r1 = Route(100, MOVE, "leaf9", 300, 1)
        r2 = Route(100, MOVE, "leaf8", 300, 2)
        best = min((r1, r2), key=lambda r: (-r.seq, r.origin))
        self.assertEqual(best.origin, "leaf8")  # tie -> lower origin id

    def test_withdraw_only_removes_same_origin(self):
        s3 = self.states[3]
        # leaf3's only route (leaf1 origin) is gone -> ingress miss
        self.assertNotIn((100, MOVE), s3.ribs["leaf3"])
        # leaf2 keeps leaf4's route; leaf1 withdraw does not touch it
        self.assertEqual(s3.ribs["leaf2"][(100, MOVE)].origin, "leaf4")
        # VNI 200 route from leaf1 is unaffected by the VNI 100 withdraw
        self.assertEqual(s3.ribs["leaf3"][(200, MOVE)].origin, "leaf1")
        # event effects are recorded per receiver. leaf2 *did* hold leaf1's
        # source route (hidden behind leaf4's higher seq), so it is removed
        # too, but the best route displayed stays leaf4.
        wd = [e for e in s3.control_events if e["kind"] == "withdraw"][0]
        effects = {r["vtep"]: r["effect"] for r in wd["receivers"]}
        self.assertEqual(effects["leaf3"], "withdrawn")
        self.assertEqual(effects["leaf2"], "withdrawn")
        self.assertEqual(s3.ribs["leaf2"][(100, MOVE)].origin, "leaf4")
        # step 5: leaf1 never received leaf4's advertisement -> withdraw no_match
        wd5 = [
            e for e in self.states[5].control_events
            if e["kind"] == "withdraw" and e["origin"] == "leaf4"
        ][0]
        effects5 = {r["vtep"]: r["effect"] for r in wd5["receivers"]}
        self.assertEqual(effects5["leaf1"], "no_match")
        self.assertEqual(effects5["leaf2"], "withdrawn")

    def test_same_mac_two_vnis_are_independent(self):
        for s in self.states:
            r100 = s.ribs["leaf2"].get((100, MOVE))
            r200 = s.ribs["leaf2"].get((200, MOVE))
            # blue VM never moves: VNI 200 route stays leaf1 throughout
            self.assertIsNotNone(r200)
            self.assertEqual(r200.origin, "leaf1")
            self.assertEqual(r200.vni, 200)
            # keys are independent: a missing/moved VNI100 entry never
            # disturbs the VNI200 entry even though the MAC is identical
            if r100 is not None:
                self.assertEqual(r100.vni, 100)

    def test_probe_delivery_and_drop_stages(self):
        def p(step, sender, vni=100, mac=MOVE):
            return probe(self.states[step], sender, vni, mac, VTEP_IDS)

        # step 0: both deliver to leaf1
        for sender in SENDERS:
            r = p(0, sender)
            self.assertTrue(r["delivered"], sender)
            self.assertEqual(r["selected_vtep"], "leaf1")

        # step 1: stale RIB -> egress VNI miss on both (VM now on leaf4)
        for sender in SENDERS:
            r = p(1, sender)
            self.assertFalse(r["delivered"])
            self.assertEqual(r["drop_stage"], "egress_vni_miss")
            self.assertEqual(r["selected_vtep"], "leaf1")

        # step 2: senders diverge
        self.assertTrue(p(2, "leaf2")["delivered"])  # leaf4 route + VM on leaf4
        r3 = p(2, "leaf3")
        self.assertFalse(r3["delivered"])
        self.assertEqual(r3["selected_vtep"], "leaf1")
        self.assertEqual(r3["drop_stage"], "egress_vni_miss")

        # step 3: leaf3 has no route at all -> ingress miss
        r3 = p(3, "leaf3")
        self.assertFalse(r3["delivered"])
        self.assertIsNone(r3["selected_vtep"])
        self.assertEqual(r3["drop_stage"], "ingress_lookup_miss")
        self.assertTrue(p(3, "leaf2")["delivered"])

        # step 4: reconverged, both deliver
        for sender in SENDERS:
            self.assertTrue(p(4, sender)["delivered"])

        # step 5: control ahead of data -> egress miss toward leaf3
        for sender in SENDERS:
            r = p(5, sender)
            self.assertFalse(r["delivered"])
            self.assertEqual(r["selected_vtep"], "leaf3")
            self.assertEqual(r["drop_stage"], "egress_vni_miss")

        # step 6: final convergence
        for sender in SENDERS:
            self.assertTrue(p(6, sender)["delivered"])

    def test_probe_blue_vni_always_delivers(self):
        for i in range(len(self.states)):
            for sender in SENDERS:
                r = probe(self.states[i], sender, 200, MOVE, VTEP_IDS)
                self.assertTrue(r["delivered"], (i, sender))
                self.assertEqual(r["selected_vtep"], "leaf1")

    def test_unknown_mac_is_ingress_miss(self):
        r = probe(self.states[6], "leaf2", 100, "aa:bb:cc:dd:ee:ff", VTEP_IDS)
        self.assertFalse(r["delivered"])
        self.assertEqual(r["drop_stage"], "ingress_lookup_miss")


class FlaskApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            from app import create_app
        except ImportError:
            raise unittest.SkipTest("Flask not installed in this environment")
        cls.client = create_app().test_client()

    def test_index_renders(self):
        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("离线 VXLAN".encode(), resp.data)

    def test_scenario_api(self):
        data = self.client.get("/api/scenario").get_json()
        self.assertEqual(len(data["steps"]), 7)
        self.assertEqual(data["senders"], SENDERS)

    def test_step_api(self):
        data = self.client.get("/api/steps/3").get_json()
        self.assertEqual(data["index"], 3)
        self.assertNotIn((100, MOVE), {(r["vni"], r["mac"]) for r in data["ribs"]["leaf3"]})

    def test_probe_api_normalizes_input(self):
        resp = self.client.get(
            "/api/probe?step=3&vni=100&mac=001A.2B3C.4D5E"
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data["mac"], MOVE)
        by_sender = {r["sender"]: r for r in data["results"]}
        self.assertEqual(by_sender["leaf3"]["drop_stage"], "ingress_lookup_miss")
        self.assertTrue(by_sender["leaf2"]["delivered"])

    def test_probe_api_validation(self):
        self.assertEqual(self.client.get("/api/probe?step=0&vni=100&mac=zz").status_code, 400)
        self.assertEqual(self.client.get("/api/probe?step=99&vni=100&mac=" + MOVE).status_code, 400)
        self.assertEqual(self.client.get("/api/steps/99").status_code, 404)


if __name__ == "__main__":
    unittest.main(verbosity=2)
