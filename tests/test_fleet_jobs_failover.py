"""QUEUE V Slice B B1: active sweeper reroute decision + addressed reroute.

Fail-before: reroute_decision / HEALTHY_NODE_WINDOW_S do not exist
at 085fa60 and sweep_one never rewrites an addressed spec to pool.
"""
from __future__ import annotations
import json, unittest, unittest.mock
from pathlib import Path
from tempfile import TemporaryDirectory
from freetalon.orchestrator.fleet_jobs import (
    HEALTHY_NODE_WINDOW_S, LEASE_DURATION_S, FleetJobsDispatcher,
    attempt_accepted, claim_record, reroute_decision, stale_attempt_error)

NOW = 1_700_000_000.0
NODE = "freetalon-dead"
OTHER = "freetalon-live"

def spec(node=NODE, retryable=True):
    s = {"job_id": "r--x--0", "run_id": "r", "node": node, "argv": ["/bin/true"], "timeout_s": 3600.0, "submitted_at": NOW}
    if retryable is not None:
        s["placement"] = {"retryable": retryable}
    return s

def claimed(attempt=1, age=181.0):
    return claim_record(NODE, NOW-age, attempt=attempt)

class RerouteDecisionTests(unittest.TestCase):
    def test_window_is_120(self):
        self.assertEqual(HEALTHY_NODE_WINDOW_S, 120.0)
    def test_addressed_stale_reroutes_to_pool(self):
        d = reroute_decision(spec(), claimed(), 9999.0, NOW)
        self.assertEqual(d["action"], "requeue-pool")
        self.assertEqual(d["rerouted_from"], NODE)
        self.assertIn("rerouted to pool", d["reason"])
        self.assertEqual(d["next_attempt"], 2)
    def test_addressed_never_seen_reroutes_to_pool(self):
        d = reroute_decision(spec(), claimed(), None, NOW)
        self.assertEqual(d["action"], "requeue-pool")
        self.assertEqual(d["rerouted_from"], NODE)
    def test_addressed_alive_requeues_same(self):
        d = reroute_decision(spec(), claimed(), 10.0, NOW)
        self.assertEqual(d["action"], "requeue-same")
        self.assertIsNone(d["rerouted_from"])
    def test_addressed_at_window_boundary_alive(self):
        d = reroute_decision(spec(), claimed(), 120.0, NOW)
        self.assertEqual(d["action"], "requeue-same")
    def test_pool_unchanged(self):
        d = reroute_decision(spec(node=None), claimed(), None, NOW)
        self.assertEqual(d["action"], "requeue-pool")
        self.assertIsNone(d["rerouted_from"])
    def test_live_lease_none(self):
        d = reroute_decision(spec(), claimed(age=10.0), 9999.0, NOW)
        self.assertEqual(d["action"], "none")
    def test_non_retryable_lost_even_if_stale(self):
        d = reroute_decision(spec(retryable=False), claimed(), 9999.0, NOW)
        self.assertEqual(d["action"], "lost")
        self.assertIn("not retryable", d["reason"])
    def test_attempts_cap_across_reroute(self):
        d = reroute_decision(spec(), claimed(attempt=3), 9999.0, NOW)
        self.assertEqual(d["action"], "lost")
        self.assertIn("attempts exhausted", d["reason"])

class DispatcherRerouteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)/"fleet-jobs"
        for sub in ("queue/pending","queue/claimed","queue/done","results","runs"):
            (self.root/sub).mkdir(parents=True)
        (self.root/"nodes.json").write_text(json.dumps({
            NODE: {"node_policy":"firm"}, OTHER: {"node_policy":"firm"}}))
        self.d = FleetJobsDispatcher(self.root)
    def _claim(self, job_id="r--x--0", retryable=True, attempt=1, seen_age=None):
        pending = self.root/"queue"/"pending"/job_id; pending.mkdir(parents=True)
        s = spec(retryable=retryable); s["job_id"]=job_id
        (pending/"spec.json").write_text(json.dumps(s))
        claimed_dir = self.root/"queue"/"claimed"/job_id; pending.rename(claimed_dir)
        (claimed_dir/"claimed.json").write_text(json.dumps(claim_record(NODE, NOW-181.0, attempt=attempt)))
        if seen_age is not None:
            (self.root/"seen.json").write_text(json.dumps({NODE: NOW-seen_age, OTHER: NOW}))
        return {"run_id":"r","node":NODE,"job_id":job_id,"timeout_s":3600.0}
    def test_sweep_reroutes_addressed_stale_to_pool(self):
        job = self._claim(seen_age=9999.0)
        action = self.d.sweep_one(job["job_id"], now=NOW)
        self.assertEqual(action["action"], "requeue")
        self.assertEqual(action["rerouted_from"], NODE)
        pending = self.root/"queue"/"pending"/job["job_id"]
        new_spec = json.loads((pending/"spec.json").read_text())
        self.assertIsNone(new_spec["node"])
        self.assertEqual(new_spec["rerouted_from"], NODE)
        self.assertIn("reroute_reason", new_spec)
        lease = json.loads((pending/"lease.json").read_text())
        self.assertEqual(lease["rerouted_from"], NODE)
        # Another firm node is now offered the job; job_state surfaces it
        offers = self.d.pending_offers(OTHER)
        self.assertEqual([o["job_id"] for o in offers], [job["job_id"]])
        with unittest.mock.patch("time.time", return_value=NOW):
            state, detail = self.d.job_state(job)
        self.assertEqual(state, "pending")
        self.assertEqual(detail["rerouted_from"], NODE)
    def test_sweep_addressed_alive_stays_addressed(self):
        job = self._claim(seen_age=5.0)
        action = self.d.sweep_one(job["job_id"], now=NOW)
        self.assertEqual(action["action"], "requeue")
        self.assertIsNone(action["rerouted_from"])
        pending = self.root/"queue"/"pending"/job["job_id"]
        self.assertEqual(json.loads((pending/"spec.json").read_text())["node"], NODE)
    def test_rerouted_attempt1_fenced_after_attempt2(self):
        job = self._claim(seen_age=9999.0)
        self.d.sweep_one(job["job_id"], now=NOW)
        ok, _ = attempt_accepted(2, 1)
        self.assertFalse(ok)
        self.assertIn("STALE-ATTEMPT", stale_attempt_error(job["job_id"], 2, 1))
        self.assertEqual(attempt_accepted(2, 2), (True, None))
    def test_pool_sweep_unchanged_no_reroute_stamp(self):
        # pool job claimed by NODE, expired
        pending = self.root/"queue"/"pending"/"r--pool--0"; pending.mkdir(parents=True)
        s = spec(node=None); s["job_id"]="r--pool--0"
        (pending/"spec.json").write_text(json.dumps(s))
        cd = self.root/"queue"/"claimed"/"r--pool--0"; pending.rename(cd)
        (cd/"claimed.json").write_text(json.dumps(claim_record(NODE, NOW-181.0)))
        action = self.d.sweep_one("r--pool--0", now=NOW)
        self.assertEqual(action["action"], "requeue")
        self.assertIsNone(action["rerouted_from"])
        new_spec = json.loads((self.root/"queue"/"pending"/"r--pool--0"/"spec.json").read_text())
        self.assertNotIn("rerouted_from", new_spec)

if __name__ == "__main__":
    unittest.main()
