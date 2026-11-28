"""Self tests for the replay engine and the Flask API.

Run from the vxlab directory:
    python3 -I tests/test_vxlab.py          # engine only (stdlib)
    PYTHONPATH=.pylibs tests/test_vxlab.py  # + Flask API tests
"""

import json
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))

from engine import (  # noqa: E402
    MAX_REPLAY_STEPS,
    RESIDENT_STATE_LIMIT,
    ReplayStore,
    normalize_mac,
    normalize_vni,
    probe,
    replay,
    state_to_dict,
)
from scenario import build_scenario, validate_scenario  # noqa: E402
from tools_gen import build_long_scenario  # noqa: E402

MOVE = "00:1a:2b:3c:4d:5e"
STATIC = "00:0c:29:77:88:99"
VTEP_IDS = {"leaf1", "leaf2", "leaf3", "leaf4"}
SENDERS = ["leaf2", "leaf3"]
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")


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
        for s in self.states:
            self.assertEqual(s.attachment[(200, MOVE)], "leaf1")
            self.assertEqual(s.attachment[(100, STATIC)], "leaf1")
        self.assertNotIn((100, MOVE), s5.attachment)
        self.assertEqual(s6.attachment[(100, MOVE)], "leaf3")

    def test_step0_all_ribs_point_leaf1(self):
        for v in VTEP_IDS:
            rib = self.states[0].ribs[v]
            self.assertEqual(rib[(100, MOVE)].origin, "leaf1")
            self.assertEqual(rib[(100, MOVE)].seq, 100)
            self.assertEqual(rib[(200, MOVE)].origin, "leaf1")

    def test_higher_seq_preempts_and_tie_breaks(self):
        s2 = self.states[2]
        self.assertEqual(s2.ribs["leaf2"][(100, MOVE)].origin, "leaf4")
        self.assertEqual(s2.ribs["leaf2"][(100, MOVE)].seq, 200)
        self.assertEqual(s2.ribs["leaf3"][(100, MOVE)].origin, "leaf1")
        self.assertEqual(s2.ribs["leaf3"][(100, MOVE)].seq, 100)

        from engine import Route
        r1 = Route(100, MOVE, "leaf9", 300, 1)
        r2 = Route(100, MOVE, "leaf8", 300, 2)
        best = min((r1, r2), key=lambda r: (-r.seq, r.origin))
        self.assertEqual(best.origin, "leaf8")

    def test_withdraw_only_removes_same_origin(self):
        s3 = self.states[3]
        self.assertNotIn((100, MOVE), s3.ribs["leaf3"])
        self.assertEqual(s3.ribs["leaf2"][(100, MOVE)].origin, "leaf4")
        self.assertEqual(s3.ribs["leaf3"][(200, MOVE)].origin, "leaf1")
        wd = [e for e in s3.control_events if e["kind"] == "withdraw"][0]
        effects = {r["vtep"]: r["effect"] for r in wd["receivers"]}
        self.assertEqual(effects["leaf3"], "withdrawn")
        self.assertEqual(effects["leaf2"], "withdrawn")
        self.assertEqual(s3.ribs["leaf2"][(100, MOVE)].origin, "leaf4")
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
            self.assertIsNotNone(r200)
            self.assertEqual(r200.origin, "leaf1")
            self.assertEqual(r200.vni, 200)
            if r100 is not None:
                self.assertEqual(r100.vni, 100)

    def test_probe_delivery_and_drop_stages(self):
        def p(step, sender, vni=100, mac=MOVE):
            return probe(self.states[step], sender, vni, mac, VTEP_IDS)

        for sender in SENDERS:
            r = p(0, sender)
            self.assertTrue(r["delivered"], sender)
            self.assertEqual(r["selected_vtep"], "leaf1")

        for sender in SENDERS:
            r = p(1, sender)
            self.assertFalse(r["delivered"])
            self.assertEqual(r["drop_stage"], "egress_vni_miss")
            self.assertEqual(r["selected_vtep"], "leaf1")

        self.assertTrue(p(2, "leaf2")["delivered"])
        r3 = p(2, "leaf3")
        self.assertFalse(r3["delivered"])
        self.assertEqual(r3["selected_vtep"], "leaf1")
        self.assertEqual(r3["drop_stage"], "egress_vni_miss")

        r3 = p(3, "leaf3")
        self.assertFalse(r3["delivered"])
        self.assertIsNone(r3["selected_vtep"])
        self.assertEqual(r3["drop_stage"], "ingress_lookup_miss")
        self.assertTrue(p(3, "leaf2")["delivered"])

        for sender in SENDERS:
            self.assertTrue(p(4, sender)["delivered"])

        for sender in SENDERS:
            r = p(5, sender)
            self.assertFalse(r["delivered"])
            self.assertEqual(r["selected_vtep"], "leaf3")
            self.assertEqual(r["drop_stage"], "egress_vni_miss")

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

    def test_withdraw_falls_back_to_valid_alternative(self):
        """Preferred route withdrawn -> best remaining advertisement wins."""
        scenario = {
            "id": "fallback",
            "title": "fallback sample",
            "vteps": [
                {"id": "leaf1", "ip": "1.1.1.1"},
                {"id": "leaf2", "ip": "1.1.1.2"},
                {"id": "leaf3", "ip": "1.1.1.3"},
                {"id": "leaf4", "ip": "1.1.1.4"},
            ],
            "senders": ["leaf2"],
            "steps": [
                {
                    "title": "both origins advertise",
                    "events": [
                        {"type": "attach", "vni": 100, "mac": MOVE, "vtep": "leaf1"},
                        {"type": "advertise", "vni": 100, "mac": MOVE,
                         "origin": "leaf1", "seq": 300, "receivers": ["leaf2"]},
                        {"type": "advertise", "vni": 100, "mac": MOVE,
                         "origin": "leaf3", "seq": 200, "receivers": ["leaf2"]},
                    ],
                },
                {
                    "title": "preferred origin withdraws",
                    "events": [
                        {"type": "withdraw", "vni": 100, "mac": MOVE,
                         "origin": "leaf1", "seq": 300, "receivers": ["leaf2"]},
                    ],
                },
                {
                    "title": "vm attached on the alternative",
                    "events": [
                        {"type": "detach", "vni": 100, "mac": MOVE, "vtep": "leaf1"},
                        {"type": "attach", "vni": 100, "mac": MOVE, "vtep": "leaf3"},
                    ],
                },
            ],
        }
        states = replay(scenario)
        self.assertEqual(states[0].ribs["leaf2"][(100, MOVE)].origin, "leaf1")
        # after the withdraw the seq 200 leaf3 route is still valid -> active
        self.assertEqual(states[1].ribs["leaf2"][(100, MOVE)].origin, "leaf3")
        self.assertEqual(states[1].ribs["leaf2"][(100, MOVE)].seq, 200)
        # step 1: RIB -> leaf3, actual attachment still leaf1 -> egress miss
        r = probe(states[1], "leaf2", 100, MOVE, VTEP_IDS)
        self.assertFalse(r["delivered"])
        self.assertEqual(r["selected_vtep"], "leaf3")
        self.assertEqual(r["drop_stage"], "egress_vni_miss")
        # step 2: attachment follows the still-valid alternative -> delivered
        r = probe(states[2], "leaf2", 100, MOVE, VTEP_IDS)
        self.assertTrue(r["delivered"])
        self.assertEqual(r["selected_vtep"], "leaf3")

    def test_probe_uses_queried_step_attachment(self):
        """Delivery must be judged against the attachment of the queried step."""
        store = ReplayStore(build_scenario())
        # Same RIB destination (leaf1) in steps 0 and 1; only the attachment
        # differs, so the verdict may only differ because of the step queried.
        r_s0 = probe(store.probe_state_at(0), "leaf2", 100, MOVE, VTEP_IDS)
        r_s1 = probe(store.probe_state_at(1), "leaf2", 100, MOVE, VTEP_IDS)
        self.assertEqual(r_s0["selected_vtep"], "leaf1")
        self.assertEqual(r_s1["selected_vtep"], "leaf1")
        self.assertTrue(r_s0["delivered"])
        self.assertFalse(r_s1["delivered"])
        self.assertEqual(r_s1["drop_stage"], "egress_vni_miss")
        # Same RIB destination (leaf3) in steps 5 and 6; attachment appears
        # only at step 6.
        r_s5 = probe(store.probe_state_at(5), "leaf2", 100, MOVE, VTEP_IDS)
        r_s6 = probe(store.probe_state_at(6), "leaf2", 100, MOVE, VTEP_IDS)
        self.assertEqual(r_s5["selected_vtep"], "leaf3")
        self.assertEqual(r_s6["selected_vtep"], "leaf3")
        self.assertFalse(r_s5["delivered"])
        self.assertEqual(r_s5["drop_stage"], "egress_vni_miss")
        self.assertTrue(r_s6["delivered"])


class LongRecordTest(unittest.TestCase):
    """10,000-step record: bounded state, bounded replay, order independence."""

    @classmethod
    def setUpClass(cls):
        cls.scenario = build_long_scenario()
        cls.steps = len(cls.scenario["steps"])
        cls.store = ReplayStore(cls.scenario)
        # Reference: materialise every state from step 0 (short-record helper).
        cls.reference = replay(cls.scenario)

    def test_step_count(self):
        self.assertEqual(self.steps, 10_000)
        self.assertEqual(len(self.reference), 10_000)

    def test_resident_state_limit(self):
        self.assertLessEqual(self.store.resident_states, RESIDENT_STATE_LIMIT)
        # 62 persistent checkpoints + replay workspace + returned RIB
        self.assertEqual(self.store.resident_states, 64)
        self.assertEqual(len(self.store._checkpoints), 62)
        self.assertLessEqual(self.store.resident_states, 64)

    def test_attachment_log_stored_once(self):
        self.assertEqual(self.store.attachment_log_copies, 1)
        expected = len(self.reference[-1].attachment_log)
        self.assertEqual(self.store.attachment_log_size, expected)

    def test_replay_bounded(self):
        # A worst-case query: the step just before a checkpoint's successor.
        probes = [0, 199, 200, 201, 5_001, 7_890, 9_998, self.steps - 1]
        for idx in probes:
            self.store.state_at(idx)
        self.assertLessEqual(self.store.stats()["max_step_replay"], MAX_REPLAY_STEPS)
        self.assertLessEqual(self.store.stats()["max_probe_replay"], MAX_REPLAY_STEPS)

    def test_any_order_matches_full_replay(self):
        rng = __import__("random").Random(20261128)
        indices = list(range(self.steps))
        rng.shuffle(indices)
        indices = indices[:300] + [0, 1, 199, 200, 201, 5_000, 9_999]
        senders = self.scenario["senders"]
        for idx in indices:
            state = self.store.state_at(idx)
            ref = self.reference[idx]
            self.assertEqual(
                state_to_dict(state, self.scenario["vteps"], senders),
                state_to_dict(ref, self.scenario["vteps"], senders),
                idx,
            )
            self.assertEqual(state_to_dict(
                self.store.probe_state_at(idx), self.scenario["vteps"], senders
            )["ribs"], state_to_dict(ref, self.scenario["vteps"], senders)["ribs"])

    def test_backward_jumps_are_consistent(self):
        # Visit in descending order (like a user paging backwards) and then
        # jump back to the start; results must be identical every time.
        picks = [9_999, 7_000, 6_999, 400, 399, 1, 0, 9_999]
        senders = self.scenario["senders"]
        seen = {}
        for idx in picks:
            data = state_to_dict(
                self.store.state_at(idx), self.scenario["vteps"], senders
            )
            key = json.dumps(data, sort_keys=True)
            seen.setdefault(idx, set()).add(key)
        for idx, variants in seen.items():
            self.assertEqual(len(variants), 1, idx)
            self.assertEqual(
                variants.pop(),
                json.dumps(
                    state_to_dict(
                        self.reference[idx], self.scenario["vteps"], senders
                    ),
                    sort_keys=True,
                ),
            )

    def test_withdraw_fallback_on_long_record(self):
        """Find a step where a preferred advertisement was withdrawn and the
        RIB switched to a still-valid alternative; the probe must use it."""
        scenario = self.scenario
        switch = None
        for idx in range(1, len(scenario["steps"])):
            for ev in scenario["steps"][idx]["events"]:
                if ev["type"] != "withdraw":
                    continue
                prev = self.reference[idx - 1].ribs["leaf2"].get((100, ev["mac"]))
                now = self.reference[idx].ribs["leaf2"].get((100, ev["mac"]))
                if prev and now and prev.origin != now.origin and prev.origin == ev["origin"]:
                    switch = (idx, ev["mac"], prev, now)
                    break
            if switch:
                break
        self.assertIsNotNone(switch, "long record should exercise withdraw fallback")
        idx, mac, before, after = switch
        self.assertLess(after.seq, before.seq)  # fell back to a lower seq
        state = self.store.state_at(idx)
        self.assertEqual(state.ribs["leaf2"][(100, mac)].origin, after.origin)
        result = probe(state, "leaf2", 100, mac, VTEP_IDS)
        self.assertEqual(result["selected_vtep"], after.origin)
        self.assertEqual(
            result["delivered"],
            state.attachment.get((100, mac)) == after.origin,
        )

    def test_probe_order_independence_on_long_record(self):
        """Probe results must match a from-scratch replay in any query order."""
        rng = __import__("random").Random(7)
        indices = rng.sample(range(self.steps), 120)
        for idx in indices:
            got = self.store.probe_state_at(idx)
            ref = self.reference[idx]
            for sender in self.scenario["senders"]:
                for mac in (
                    self.scenario["vms"][idx % len(self.scenario["vms"])]["mac"],
                    "aa:bb:cc:dd:ee:ff",
                ):
                    self.assertEqual(
                        probe(got, sender, 100, mac, VTEP_IDS),
                        probe(ref, sender, 100, mac, VTEP_IDS),
                        (idx, sender, mac),
                    )


class ScenarioLoadingTest(unittest.TestCase):
    def test_shipped_10k_sample_matches_shape(self):
        path = os.path.join(ROOT, "samples", "scenario_10000.json")
        self.assertTrue(os.path.exists(path), "shipped 10k sample missing")
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
        validate_scenario(data)
        self.assertEqual(len(data["steps"]), 10_000)
        self.assertEqual(data["senders"], SENDERS)
        # loading it must not materialise 10k states
        store = ReplayStore(data)
        self.assertLessEqual(store.resident_states, RESIDENT_STATE_LIMIT)
        self.assertLessEqual(len(store._checkpoints), 62)

    def test_validate_rejects_bad_shape(self):
        for bad in ({}, {"id": "x", "title": "y", "vteps": [], "steps": []}):
            with self.assertRaises(ValueError):
                validate_scenario(bad)
        with self.assertRaises(ValueError):
            validate_scenario(
                {
                    "id": "x", "title": "y",
                    "vteps": [{"id": "leaf1"}], "senders": ["leaf9"],
                    "steps": [{"title": "s", "events": []}],
                }
            )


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

    def test_runtime_reports_limits(self):
        data = self.client.get("/api/runtime").get_json()
        self.assertLessEqual(data["resident_states"], RESIDENT_STATE_LIMIT)
        self.assertLessEqual(data["max_step_replay"], MAX_REPLAY_STEPS)
        self.assertLessEqual(data["max_probe_replay"], MAX_REPLAY_STEPS)
        self.assertEqual(data["attachment_log_copies"], 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
