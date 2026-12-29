"""QUEUE V Slice B B4: whole-node drain + force-reroute.

Fail-before: drain_record / node_draining / drain helpers /
FleetJobsDispatcher.force_reroute do not exist at 15874d8 and
SHED_REASONS has no "operator-deadline". Design:
queue-v-slice-b-design-2026-12-28.md Slice B4 and section 5.3 B4.
"""
from __future__ import annotations
import json, unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from freetalon.orchestrator.fleet_jobs import (
    SHED_REASONS, FleetJobsDispatcher, FleetJobsError,
    attempt_accepted, drain_action_for_job, drain_record,
    node_draining, shed_rejection)

NOW = 1_700_000_000.0
NODE = "freetalon-firm1"
OTHER = "freetalon-firm2"


def spec(job_id, node=NODE, retryable=True, shed_on=("thermal",)):
    s = {"job_id": job_id, "run_id": "r", "node": node,
         "argv": ["/bin/true"], "timeout_s": 3600.0, "submitted_at": NOW}
    placement = {}
    if retryable is not None:
        placement["retryable"] = retryable
    if shed_on is not None:
        placement["shed"] = {"on": list(shed_on)}
    if placement:
        s["placement"] = placement
    return s


class VocabularyTests(unittest.TestCase):
    def test_operator_deadline_in_closed_enum(self):
        self.assertIn("operator-deadline", SHED_REASONS)
        self.assertEqual(SHED_REASONS, frozenset(
            {"thermal", "pressure", "spare-yield", "operator",
             "operator-deadline"}))

    def test_deadline_shed_bypasses_declaration_but_not_retryable(self):
        # The deadline is the operator's explicit override: a
        # retryable job sheds at the deadline even undeclared.
        self.assertIsNone(shed_rejection(
            spec("j", shed_on=None), "operator-deadline"))
        self.assertIsNone(shed_rejection(spec("j"), "operator-deadline"))
        msg = shed_rejection(
            spec("j", retryable=False, shed_on=None), "operator-deadline")
        self.assertIn("SHED-REJECTED", msg)
        self.assertIn("not retryable", msg)

    def test_drain_record_shape(self):
        rec = drain_record(NODE, NOW, 120.0)
        self.assertEqual(rec["node"], NODE)
        self.assertEqual(rec["started_at"], NOW)
        self.assertEqual(rec["deadline_s"], 120.0)
        self.assertEqual(rec["deadline_at"], NOW + 120.0)
        self.assertEqual(rec["status"], "draining")
        self.assertIsNone(rec["left_behind"])

    def test_node_draining_predicate(self):
        self.assertTrue(node_draining(drain_record(NODE, NOW, 120.0)))
        closed = drain_record(NODE, NOW, 120.0)
        closed["status"] = "closed"
        self.assertFalse(node_draining(closed))
        self.assertFalse(node_draining(None))
        self.assertFalse(node_draining({}))

    def test_drain_action_phases(self):
        declared = spec("a")
        undeclared = spec("b", shed_on=None)
        nonretry = spec("c", retryable=False, shed_on=None)
        # Immediate phase: declared sheds as operator, rest finish.
        self.assertEqual(drain_action_for_job(declared, "immediate"),
                         "shed-operator")
        self.assertEqual(drain_action_for_job(undeclared, "immediate"),
                         "finish")
        self.assertEqual(drain_action_for_job(nonretry, "immediate"),
                         "finish")
        # Deadline phase: retryable sheds regardless, non-retryable
        # is left behind (reported, never silently killed).
        self.assertEqual(drain_action_for_job(declared, "deadline"),
                         "shed-operator-deadline")
        self.assertEqual(drain_action_for_job(undeclared, "deadline"),
                         "shed-operator-deadline")
        self.assertEqual(drain_action_for_job(nonretry, "deadline"),
                         "left-behind")


class DispatcherDrainTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "fleet-jobs"
        for sub in ("queue/pending", "queue/claimed", "queue/done",
                    "results", "runs"):
            (self.root / sub).mkdir(parents=True)
        (self.root / "nodes.json").write_text(json.dumps({
            NODE: {"node_policy": "firm"}, OTHER: {"node_policy": "firm"}}))
        (self.root / "seen.json").write_text(json.dumps({NODE: NOW}))
        self.d = FleetJobsDispatcher(self.root)

    def pend(self, job_id, **kw):
        s = spec(job_id, **kw)
        pdir = self.root / "queue" / "pending" / job_id
        pdir.mkdir(parents=True)
        (pdir / "spec.json").write_text(json.dumps(s))
        return s

    def claim(self, job_id, attempt=1, **kw):
        s = spec(job_id, **kw)
        cdir = self.root / "queue" / "claimed" / job_id
        cdir.mkdir(parents=True)
        (cdir / "spec.json").write_text(json.dumps(s))
        (cdir / "claimed.json").write_text(json.dumps({
            "node": NODE, "claimed_at": NOW, "attempt": attempt,
            "lease_expires_at": NOW + 180.0}))
        return s

    def test_drain_stops_offers(self):
        self.pend("job-a")
        self.pend("job-b", node=None)
        self.assertEqual(len(self.d.pending_offers(NODE)), 2)
        rec = self.d.start_drain(NODE, 120.0, now=NOW)
        self.assertEqual(rec["status"], "draining")
        self.assertEqual(self.d.pending_offers(NODE), [])
        self.assertTrue(node_draining(self.d.load_drain(NODE)))
        # Another node is unaffected.
        self.assertEqual(len(self.d.pending_offers(OTHER)), 1)

    def test_drain_record_persisted_and_closes_left_behind(self):
        self.d.start_drain(NODE, 120.0, now=NOW)
        path = self.root / "drains" / (NODE + ".json")
        self.assertTrue(path.is_file())
        closed = self.d.close_drain(NODE, ["job-x"], now=NOW + 121)
        self.assertEqual(closed["status"], "closed")
        self.assertEqual(closed["left_behind"], ["job-x"])
        self.assertFalse(node_draining(self.d.load_drain(NODE)))
        self.pend("job-a")
        self.assertEqual(len(self.d.pending_offers(NODE)), 1)

    def test_deadline_shed_of_undeclared_retryable(self):
        self.claim("job-u", shed_on=None)
        out = self.d.shed_job("job-u", NODE, 1, "operator-deadline",
                              now=NOW + 10)
        self.assertEqual(out["action"], "shed")
        self.assertEqual(out["next_attempt"], 2)
        lease = json.loads((self.root / "queue" / "pending" / "job-u"
                            / "lease.json").read_text())
        self.assertEqual(lease["reason"], "operator-deadline")
        self.assertEqual(lease["shed"], True)

    def test_force_reroute_before_expiry_with_evidence(self):
        self.claim("job-f")
        out = self.d.force_reroute(
            "job-f", "PDU cycled outlet 4, node dark 2 probes", now=NOW + 5)
        self.assertEqual(out["action"], "force-reroute")
        self.assertEqual(out["next_attempt"], 2)
        pdir = self.root / "queue" / "pending" / "job-f"
        self.assertTrue(pdir.is_dir())
        lease = json.loads((pdir / "lease.json").read_text())
        self.assertEqual(lease["evidence"],
                         "PDU cycled outlet 4, node dark 2 probes")
        self.assertEqual(lease["force_rerouted"], True)
        self.assertEqual(lease["rerouted_from"], NODE)
        new_spec = json.loads((pdir / "spec.json").read_text())
        self.assertIsNone(new_spec["node"])
        # Fencing: attempt 1 is superseded by the reroute.
        self.assertFalse(attempt_accepted(2, 1)[0])

    def test_force_reroute_requires_evidence(self):
        self.claim("job-g")
        for bad in ("", "   ", None):
            with self.assertRaises(FleetJobsError) as ctx:
                self.d.force_reroute("job-g", bad, now=NOW)
            self.assertIn("evidence", str(ctx.exception))
        self.assertTrue((self.root / "queue" / "claimed" / "job-g").is_dir())

    def test_force_reroute_non_retryable_rejected_by_name(self):
        self.claim("job-h", retryable=False, shed_on=None)
        with self.assertRaises(FleetJobsError) as ctx:
            self.d.force_reroute("job-h", "node dark", now=NOW)
        self.assertIn("FORCE-REROUTE-REJECTED", str(ctx.exception))
        self.assertIn("not retryable", str(ctx.exception))

    def test_force_reroute_not_claimed_rejected(self):
        with self.assertRaises(FleetJobsError) as ctx:
            self.d.force_reroute("job-gone", "node dark", now=NOW)
        self.assertIn("not claimed", str(ctx.exception))

    def test_force_reroute_attempts_exhausted_rejected(self):
        self.claim("job-i", attempt=3)
        with self.assertRaises(FleetJobsError) as ctx:
            self.d.force_reroute("job-i", "node dark", now=NOW)
        self.assertIn("attempts exhausted", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
