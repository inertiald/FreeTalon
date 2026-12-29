"""QUEUE V Slice B B2: node-down declaration + incident record.

Fail-before: node_down_nodes / incident helpers do not exist at
8e8c9c5 and sweep_expired writes no incident record.
Design: queue-v-slice-b-design-2026-12-28.md B2 (G4/G7).
"""
from __future__ import annotations
import json, unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from freetalon.orchestrator.fleet_jobs import (
    HEALTHY_NODE_WINDOW_S, FleetJobsDispatcher, claim_record,
    incident_record, node_down_nodes, sweep_rollup)

NOW = 1_700_000_000.0
DEAD = "freetalon-dead"
LIVE = "freetalon-live"

def spec(job_id, node=DEAD, retryable=True):
    s = {"job_id": job_id, "run_id": "r", "node": node,
         "argv": ["/bin/true"], "timeout_s": 3600.0, "submitted_at": NOW}
    if retryable is not None:
        s["placement"] = {"retryable": retryable}
    return s

class NodeDownTests(unittest.TestCase):
    def test_stale_node_is_down_with_age(self):
        down = node_down_nodes({DEAD: NOW-9999.0, LIVE: NOW}, NOW)
        self.assertEqual(down, {DEAD: 9999.0})
    def test_at_window_boundary_not_down(self):
        self.assertEqual(node_down_nodes({DEAD: NOW-120.0}, NOW), {})
    def test_custom_window(self):
        self.assertEqual(node_down_nodes({DEAD: NOW-10.0}, NOW, window_s=5.0), {DEAD: 10.0})
    def test_invalid_ts_is_down_age_none(self):
        down = node_down_nodes({DEAD: "bogus"}, NOW)
        self.assertIn(DEAD, down); self.assertIsNone(down[DEAD])
    def test_non_dict_seen_empty(self):
        self.assertEqual(node_down_nodes(None, NOW), {})
        self.assertEqual(node_down_nodes([], NOW), {})
    def test_window_default_matches_healthy(self):
        self.assertEqual(HEALTHY_NODE_WINDOW_S, 120.0)

class IncidentRecordTests(unittest.TestCase):
    def test_record_shape(self):
        jobs = [{"job_id": "a", "action": "requeue", "attempt": 1}]
        rec = incident_record(DEAD, NOW, 9999.0, jobs)
        self.assertEqual(rec["node"], DEAD)
        self.assertEqual(rec["declared_at"], NOW)
        self.assertEqual(rec["evidence"]["seen_age_s"], 9999.0)
        self.assertEqual(rec["jobs"], jobs)
    def test_rollup_groups_by_down_node_only(self):
        actions = [
            {"job_id": "a", "action": "requeue", "attempt": 1, "node": DEAD, "rerouted_from": DEAD},
            {"job_id": "b", "action": "lost", "attempt": 1, "node": DEAD},
            {"job_id": "c", "action": "requeue", "attempt": 1, "node": LIVE},
        ]
        roll = sweep_rollup(actions, {DEAD: 9999.0})
        self.assertEqual(sorted(roll), [DEAD])
        self.assertEqual([j["job_id"] for j in roll[DEAD]], ["a", "b"])

class DispatcherIncidentTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)/"fleet-jobs"
        for sub in ("queue/pending","queue/claimed","queue/done","results","runs"):
            (self.root/sub).mkdir(parents=True)
        (self.root/"nodes.json").write_text(json.dumps({
            DEAD: {"node_policy":"firm"}, LIVE: {"node_policy":"firm"}}))
        (self.root/"seen.json").write_text(json.dumps({DEAD: NOW-9999.0, LIVE: NOW}))
        self.d = FleetJobsDispatcher(self.root)
    def _claim(self, job_id, node=DEAD, retryable=True, claimed_node=None):
        pending = self.root/"queue"/"pending"/job_id; pending.mkdir(parents=True)
        s = spec(job_id, node=node, retryable=retryable)
        (pending/"spec.json").write_text(json.dumps(s))
        cd = self.root/"queue"/"claimed"/job_id; pending.rename(cd)
        (cd/"claimed.json").write_text(json.dumps(
            claim_record(claimed_node or node or DEAD, NOW-181.0, attempt=1)))
    def _incidents(self):
        d = self.root/"incidents"
        if not d.is_dir(): return []
        return sorted(d.glob("*.json"))
    def test_two_dead_jobs_one_live_exactly_one_incident(self):
        self._claim("r--dead1--0", node=DEAD, retryable=True)
        self._claim("r--dead2--0", node=DEAD, retryable=False)
        self._claim("r--live1--0", node=LIVE, retryable=True, claimed_node=LIVE)
        actions = self.d.sweep_expired(now=NOW)
        self.assertEqual(len(actions), 3)
        inc = self._incidents()
        self.assertEqual(len(inc), 1, [p.name for p in inc])
        self.assertTrue(inc[0].name.startswith(DEAD+"-"))
        rec = json.loads(inc[0].read_text())
        self.assertEqual(rec["node"], DEAD)
        self.assertEqual(rec["evidence"]["seen_age_s"], 9999.0)
        by_id = {j["job_id"]: j for j in rec["jobs"]}
        self.assertEqual(sorted(by_id), ["r--dead1--0", "r--dead2--0"])
        self.assertEqual(by_id["r--dead1--0"]["action"], "requeue")
        self.assertEqual(by_id["r--dead2--0"]["action"], "lost")
        # live node's job requeued addressed, untouched by incident
        pending_live = self.root/"queue"/"pending"/"r--live1--0"/"spec.json"
        self.assertEqual(json.loads(pending_live.read_text())["node"], LIVE)
    def test_pool_job_on_dead_node_counts_toward_incident(self):
        self._claim("r--pooldead--0", node=None, retryable=True, claimed_node=DEAD)
        self.d.sweep_expired(now=NOW)
        inc = self._incidents(); self.assertEqual(len(inc), 1)
        rec = json.loads(inc[0].read_text())
        self.assertEqual([j["job_id"] for j in rec["jobs"]], ["r--pooldead--0"])
    def test_live_node_sweep_writes_no_incident(self):
        self._claim("r--liveonly--0", node=LIVE, retryable=True, claimed_node=LIVE)
        self.d.sweep_expired(now=NOW)
        self.assertEqual(self._incidents(), [])
    def test_returning_node_does_not_resurrect_claims(self):
        self._claim("r--dead1--0", node=DEAD, retryable=True)
        self.d.sweep_expired(now=NOW)
        self.assertEqual(len(self._incidents()), 1)
        # node returns: fresh seen; its old job must stay pending, not claimed
        (self.root/"seen.json").write_text(json.dumps({DEAD: NOW+10.0, LIVE: NOW+10.0}))
        actions2 = self.d.sweep_expired(now=NOW+10.0)
        self.assertEqual(actions2, [])
        self.assertFalse((self.root/"queue"/"claimed"/"r--dead1--0").exists())
        self.assertTrue((self.root/"queue"/"pending"/"r--dead1--0").is_dir())
        self.assertEqual(len(self._incidents()), 1)

if __name__ == "__main__":
    unittest.main()
