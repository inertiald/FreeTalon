"""QUEUE V Slice C slice C2: server-steered pool routing.

The server routing pass scores every pending POOL job against
healthy nodes with placement_score and records the preferred node
in routing/<job_id>.json. A non-preferred node's claim inside the
20 s steering window (from submitted_at) is refused BY NAME
(STEERED-TO-<node>); the window opens at once when the preferred
node goes down-stale / draining / hot, and steering applies only
while the job's pending age is < 120 s (aging escape, permanent
for that submission). Addressed jobs are never steered.
"""
from __future__ import annotations

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from freetalon.orchestrator.fleet_jobs import (
    STEERING_MAX_PENDING_AGE_S,
    STEERING_WINDOW_S,
    FleetJobsDispatcher,
    compute_routing,
    steering_refusal,
)

NOW = 1_700_000_000.0


def entry(**over):
    base = {"cores": 8, "ram_mib": 32768, "slots": 4,
            "reserved_mem_mib": 1024, "temp_ceiling_c": 85,
            "node_policy": "firm", "metrics": {"cpu_load": 0.8}}
    base.update(over)
    return base


def telem(**over):
    base = {"ts": NOW, "load1": 0.8, "temp_c": 50.0,
            "mem_avail_pct": 90.0, "cpu_busy_pct": 10.0,
            "slots_used": 0}
    base.update(over)
    return base


CENSUS = {"node-a": entry(), "node-b": entry()}
TELEM = {"node-a": telem(load1=0.4), "node-b": telem(load1=6.4)}
SEEN = {"node-a": NOW, "node-b": NOW}
OFFER = {"job_id": "run--pool--0", "node": None, "class": "firm",
         "cpu_slots": 1, "mem_mib": 512, "retryable": False,
         "submitted_at": NOW}


class RoutingRecordTests(unittest.TestCase):
    def test_routing_record_contents_exact(self):
        rec = compute_routing(OFFER, CENSUS, TELEM, SEEN, NOW)
        self.assertIsNotNone(rec)
        self.assertEqual(set(rec), {"preferred", "score", "runner_up",
                                    "computed_at", "components"})
        self.assertEqual(rec["preferred"], "node-a")
        self.assertEqual(rec["runner_up"], "node-b")
        self.assertEqual(rec["computed_at"], NOW)
        # node-a score: band 0, free 4-1=3, load 0.4/8, mem -90.0
        self.assertEqual(rec["score"], [0, 3, 0.05, -90.0, "node-a"])
        self.assertEqual(rec["components"], {
            "temp_band": 0, "best_fit_slots": 3,
            "load_per_core": 0.05, "mem_avail_pct": 90.0,
            "name": "node-a"})

    def test_no_feasible_node_no_record(self):
        census = {"node-a": entry(node_policy="none"),
                  "node-b": entry(node_policy="none")}
        self.assertIsNone(compute_routing(OFFER, census, TELEM, SEEN, NOW))

    def test_down_stale_node_not_preferred(self):
        seen = {"node-a": NOW - 1000.0, "node-b": NOW}
        rec = compute_routing(OFFER, CENSUS, TELEM, seen, NOW)
        self.assertEqual(rec["preferred"], "node-b")
        self.assertIsNone(rec["runner_up"])


class SteeringWindowTests(unittest.TestCase):
    def setUp(self):
        self.rec = compute_routing(OFFER, CENSUS, TELEM, SEEN, NOW)
        self.assertEqual(self.rec["preferred"], "node-a")

    def test_constants(self):
        self.assertEqual(STEERING_WINDOW_S, 20.0)
        self.assertEqual(STEERING_MAX_PENDING_AGE_S, 120.0)

    def test_nonpreferred_refused_by_name_inside_window(self):
        refusal = steering_refusal(
            OFFER, self.rec, "node-b", CENSUS, TELEM, SEEN, NOW + 5)
        self.assertEqual(refusal, "STEERED-TO-node-a")

    def test_preferred_node_not_refused(self):
        self.assertIsNone(steering_refusal(
            OFFER, self.rec, "node-a", CENSUS, TELEM, SEEN, NOW + 5))

    def test_accepted_after_window(self):
        self.assertIsNone(steering_refusal(
            OFFER, self.rec, "node-b", CENSUS, TELEM, SEEN,
            NOW + STEERING_WINDOW_S + 1))

    def test_preferred_dying_mid_window_opens_at_once(self):
        seen = {"node-a": NOW - 1000.0, "node-b": NOW + 5}
        telem2 = {"node-a": telem(load1=0.4), "node-b": telem(load1=6.4)}
        self.assertIsNone(steering_refusal(
            OFFER, self.rec, "node-b", CENSUS, telem2, seen, NOW + 5))

    def test_preferred_hot_mid_window_opens_at_once(self):
        telem2 = {"node-a": telem(load1=0.4, temp_c=90.0),
                 "node-b": telem(load1=6.4)}
        self.assertIsNone(steering_refusal(
            OFFER, self.rec, "node-b", CENSUS, telem2, SEEN, NOW + 5))

    def test_preferred_draining_mid_window_opens_at_once(self):
        telem2 = {"node-a": telem(load1=0.4, draining=True),
                 "node-b": telem(load1=6.4)}
        self.assertIsNone(steering_refusal(
            OFFER, self.rec, "node-b", CENSUS, telem2, SEEN, NOW + 5))

    def test_aging_escape_at_120s(self):
        # A job submitted 130 s ago whose window would still be
        # computed from a late routing pass: steering never applies
        # past the aging bound, even inside a nominal window.
        old_offer = dict(OFFER, submitted_at=NOW - 130.0)
        rec = compute_routing(old_offer, CENSUS, TELEM, SEEN, NOW)
        self.assertIsNone(steering_refusal(
            old_offer, rec, "node-b", CENSUS, TELEM, SEEN, NOW + 1))
        # And a fresh-window refusal never survives past age 120:
        self.assertIsNone(steering_refusal(
            OFFER, self.rec, "node-b", CENSUS, TELEM, SEEN, NOW + 121))

    def test_addressed_job_never_steered(self):
        addressed = dict(OFFER, node="node-b")
        self.assertIsNone(compute_routing(
            addressed, CENSUS, TELEM, SEEN, NOW))
        self.assertIsNone(steering_refusal(
            addressed, self.rec, "node-a", CENSUS, TELEM, SEEN, NOW + 5))


class DispatcherRoutingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "nodes.json").write_text(json.dumps(CENSUS))
        (self.root / "telemetry.json").write_text(json.dumps(TELEM))
        (self.root / "seen.json").write_text(json.dumps(SEEN))
        self.disp = FleetJobsDispatcher(self.root)
        # Pin the dispatcher's clock-facing files: submit stamps
        # real time, so routing tests below pass explicit `now`
        # derived from the spec's submitted_at.
        self.job_id = self.disp.submit(
            "runx", None, ["/bin/true"],
            placement={"class": "firm",
                       "resources": {"cpu_slots": 1, "mem_mib": 512}})
        spec = json.loads((self.root / "queue" / "pending" / self.job_id
                           / "spec.json").read_text())
        self.submitted = spec["submitted_at"]
        # Rewrite telemetry/seen around the real submit time so the
        # routing pass sees fresh signals on its own clock.
        telem = {n: dict(t, ts=self.submitted) for n, t in TELEM.items()}
        (self.root / "telemetry.json").write_text(json.dumps(telem))
        seen = {n: self.submitted for n in SEEN}
        (self.root / "seen.json").write_text(json.dumps(seen))

    def tearDown(self):
        self.tmp.cleanup()

    def test_routing_pass_writes_record(self):
        records = self.disp.routing_pass(now=self.submitted + 1)
        self.assertIn(self.job_id, records)
        path = self.root / "routing" / f"{self.job_id}.json"
        rec = json.loads(path.read_text())
        self.assertEqual(rec["preferred"], "node-a")
        self.assertEqual(rec["runner_up"], "node-b")
        self.assertEqual(self.disp.load_routing(self.job_id), rec)

    def test_offers_carry_steered_until_for_nonpreferred_only(self):
        self.disp.routing_pass(now=self.submitted + 1)
        offers_b = self.disp.pending_offers("node-b")
        self.assertEqual(len(offers_b), 1)
        self.assertEqual(offers_b[0]["steered_until"],
                         self.submitted + STEERING_WINDOW_S)
        self.assertEqual(offers_b[0]["preferred"], "node-a")
        offers_a = self.disp.pending_offers("node-a")
        self.assertEqual(len(offers_a), 1)
        self.assertNotIn("steered_until", offers_a[0])

    def test_dispatcher_refusal_by_name(self):
        self.disp.routing_pass(now=self.submitted + 1)
        refusal = self.disp.steering_refusal_for(
            self.job_id, "node-b", now=self.submitted + 5)
        self.assertEqual(refusal, "STEERED-TO-node-a")
        self.assertIsNone(self.disp.steering_refusal_for(
            self.job_id, "node-b", now=self.submitted + 25))

    def test_job_state_surfaces_routing(self):
        self.disp.routing_pass(now=self.submitted + 1)
        job = {"run_id": "runx", "node": None, "job_id": self.job_id}
        state, detail = self.disp.job_state(job)
        self.assertEqual(state, "pending")
        self.assertEqual(detail["routing"]["preferred"], "node-a")
        self.assertEqual(detail["preferred"], "node-a")

    def test_addressed_job_gets_no_routing(self):
        jid = self.disp.submit(
            "runy", "node-b", ["/bin/true"],
            placement={"class": "firm",
                       "resources": {"cpu_slots": 1, "mem_mib": 512}})
        records = self.disp.routing_pass(now=self.submitted + 1)
        self.assertNotIn(jid, records)
        self.assertFalse((self.root / "routing" / f"{jid}.json").exists())
        offers = self.disp.pending_offers("node-b")
        addressed = [o for o in offers if o["job_id"] == jid]
        self.assertEqual(len(addressed), 1)
        self.assertNotIn("steered_until", addressed[0])


if __name__ == "__main__":
    unittest.main()
