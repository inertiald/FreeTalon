"""QUEUE V Slice B B3: the shed verb + runner triggers.

Fail-before: SHED_REASONS / shed helpers / FleetJobsDispatcher
.shed_job do not exist at 7031b47 and _validate_placement accepts
shed-without-retryable. Design: queue-v-slice-b-design-2026-12-28.md
section 3 Direction (3) / Slice B3 and section 5.3 (G3/G5/G6).
"""
from __future__ import annotations
import json, unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from freetalon.orchestrator.fleet_jobs import (
    SHED_GRACE_S, SHED_REASONS, FleetJobsDispatcher, FleetJobsError,
    normalize_placement, pressure_shed_due, shed_declared,
    shed_rejection, thermal_shed_due)

NOW = 1_700_000_000.0
NODE = "freetalon-firm1"
OTHER = "freetalon-firm2"


def spec(job_id, node=NODE, retryable=True, shed_on=("thermal", "pressure")):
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
    def test_reasons_closed_enum(self):
        self.assertEqual(SHED_REASONS, frozenset(
            {"thermal", "pressure", "spare-yield", "operator",
             "operator-deadline"}))  # operator-deadline added by B4

    def test_shed_without_retryable_rejected_by_name(self):
        with self.assertRaises(FleetJobsError) as ctx:
            normalize_placement(
                {"retryable": False, "shed": {"on": ["thermal"]}}, {})
        self.assertIn("placement.shed", str(ctx.exception))
        self.assertIn("retryable", str(ctx.exception))

    def test_shed_missing_retryable_rejected_by_name(self):
        with self.assertRaises(FleetJobsError) as ctx:
            normalize_placement({"shed": {"on": ["pressure"]}}, {})
        self.assertIn("retryable", str(ctx.exception))

    def test_shed_unknown_trigger_rejected_by_name(self):
        with self.assertRaises(FleetJobsError) as ctx:
            normalize_placement(
                {"retryable": True, "shed": {"on": ["bogus"]}}, {})
        self.assertIn("placement.shed.on", str(ctx.exception))
        self.assertIn("bogus", str(ctx.exception))

    def test_shed_malformed_rejected_by_name(self):
        with self.assertRaises(FleetJobsError) as ctx:
            normalize_placement(
                {"retryable": True, "shed": ["thermal"]}, {})
        self.assertIn("placement.shed must be a dict", str(ctx.exception))

    def test_valid_shed_declaration_stored_verbatim(self):
        stored = normalize_placement(
            {"retryable": True, "shed": {"on": ["thermal"]}}, {})
        self.assertEqual(stored["shed"], {"on": ["thermal"]})

    def test_undeclared_placement_unchanged(self):
        stored = normalize_placement({"retryable": True}, {})
        self.assertNotIn("shed", stored)
        self.assertEqual(shed_declared(spec("j", shed_on=None)), [])


class TriggerTests(unittest.TestCase):
    def test_thermal_requires_sustained_pause_and_grace(self):
        self.assertEqual(SHED_GRACE_S, 60.0)
        # Single spike: tracker not paused -> no shed, however old.
        self.assertFalse(thermal_shed_due(False, NOW, NOW + 3600.0))
        # Paused but inside the grace -> no shed.
        self.assertFalse(thermal_shed_due(True, NOW, NOW + 59.0))
        # Paused and past the grace -> shed.
        self.assertTrue(thermal_shed_due(True, NOW, NOW + 60.0))
        self.assertTrue(thermal_shed_due(True, NOW, NOW + 600.0))
        # Unknown start -> no shed.
        self.assertFalse(thermal_shed_due(True, None, NOW + 600.0))

    def test_pressure_requires_two_consecutive_low_samples(self):
        floor = 1024
        self.assertFalse(pressure_shed_due([], floor))
        self.assertFalse(pressure_shed_due([512], floor))
        self.assertFalse(pressure_shed_due([512, 4096], floor))
        self.assertFalse(pressure_shed_due([4096, 512], floor))
        self.assertTrue(pressure_shed_due([512, 256], floor))
        self.assertTrue(pressure_shed_due([4096, 512, 256], floor))
        # At the floor is not below the floor.
        self.assertFalse(pressure_shed_due([1024, 1024], floor))
        self.assertFalse(pressure_shed_due([512, 512], None))


class RejectionTests(unittest.TestCase):
    def test_non_retryable_rejected_by_name(self):
        msg = shed_rejection(spec("j", retryable=False), "thermal")
        self.assertIn("SHED-REJECTED", msg)
        self.assertIn("not retryable", msg)

    def test_undeclared_rejected_by_name(self):
        msg = shed_rejection(spec("j", shed_on=None), "thermal")
        self.assertIn("SHED-REJECTED", msg)
        self.assertIn("placement.shed not declared", msg)

    def test_unknown_reason_rejected_by_name(self):
        msg = shed_rejection(spec("j"), "bogus")
        self.assertIn("SHED-REJECTED", msg)
        self.assertIn("unknown shed reason", msg)

    def test_undeclared_trigger_rejected_by_name(self):
        msg = shed_rejection(spec("j", shed_on=("pressure",)), "thermal")
        self.assertIn("SHED-REJECTED", msg)
        self.assertIn("not declared in placement.shed.on", msg)

    def test_spare_yield_and_operator_bypass_trigger_list(self):
        # spare-yield / operator are reasons, not opt-in triggers:
        # any shed-declared retryable job may shed for them.
        self.assertIsNone(shed_rejection(spec("j"), "spare-yield"))
        self.assertIsNone(shed_rejection(spec("j"), "operator"))
        self.assertIsNone(shed_rejection(spec("j"), "thermal"))


class DispatcherShedTests(unittest.TestCase):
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

    def claim(self, job_id, attempt=1, **kw):
        s = spec(job_id, **kw)
        cdir = self.root / "queue" / "claimed" / job_id
        cdir.mkdir(parents=True)
        (cdir / "spec.json").write_text(json.dumps(s))
        (cdir / "claimed.json").write_text(json.dumps({
            "node": NODE, "claimed_at": NOW, "attempt": attempt,
            "lease_expires_at": NOW + 180.0}))
        return s

    def test_live_claim_shed_requeues_immediately_with_stamps(self):
        self.claim("job-a")
        out = self.d.shed_job("job-a", NODE, 1, "thermal", now=NOW + 10)
        self.assertEqual(out["action"], "shed")
        self.assertEqual(out["next_attempt"], 2)
        self.assertEqual(out["from_node"], NODE)
        pdir = self.root / "queue" / "pending" / "job-a"
        self.assertTrue(pdir.is_dir())
        self.assertFalse((self.root / "queue" / "claimed" / "job-a").exists())
        lease = json.loads((pdir / "lease.json").read_text())
        self.assertEqual(lease["shed"], True)
        self.assertEqual(lease["reason"], "thermal")
        self.assertEqual(lease["from_node"], NODE)
        self.assertEqual(lease["attempt"], 1)
        # Addressed to the shedding node -> requeued to the pool so
        # attempt 2 can complete elsewhere.
        new_spec = json.loads((pdir / "spec.json").read_text())
        self.assertIsNone(new_spec["node"])

    def test_shed_surfaces_in_job_state(self):
        self.claim("job-b")
        self.d.shed_job("job-b", NODE, 1, "pressure", now=NOW + 10)
        state, detail = self.d.job_state(
            {"run_id": "r", "node": NODE, "job_id": "job-b"})
        self.assertEqual(state, "pending")
        self.assertEqual(detail["attempt"], 2)
        self.assertEqual(detail["shed"], True)
        self.assertEqual(detail["shed_reason"], "pressure")
        self.assertEqual(detail["shed_from"], NODE)

    def test_wrong_node_rejected_by_name(self):
        self.claim("job-c")
        with self.assertRaises(FleetJobsError) as ctx:
            self.d.shed_job("job-c", OTHER, 1, "thermal", now=NOW)
        self.assertIn("not your job", str(ctx.exception))
        self.assertTrue((self.root / "queue" / "claimed" / "job-c").is_dir())

    def test_stale_attempt_409_by_name(self):
        self.claim("job-d", attempt=2)
        with self.assertRaises(FleetJobsError) as ctx:
            self.d.shed_job("job-d", NODE, 1, "thermal", now=NOW)
        self.assertIn("STALE-ATTEMPT", str(ctx.exception))
        self.assertIn("job-d", str(ctx.exception))
        self.assertTrue((self.root / "queue" / "claimed" / "job-d").is_dir())

    def test_non_retryable_shed_rejected_by_name(self):
        self.claim("job-e", retryable=False, shed_on=None)
        with self.assertRaises(FleetJobsError) as ctx:
            self.d.shed_job("job-e", NODE, 1, "thermal", now=NOW)
        self.assertIn("SHED-REJECTED", str(ctx.exception))
        self.assertIn("not retryable", str(ctx.exception))

    def test_undeclared_shed_rejected_by_name(self):
        self.claim("job-f", shed_on=None)
        with self.assertRaises(FleetJobsError) as ctx:
            self.d.shed_job("job-f", NODE, 1, "thermal", now=NOW)
        self.assertIn("placement.shed not declared", str(ctx.exception))

    def test_attempts_exhausted_shed_rejected_by_name(self):
        self.claim("job-g", attempt=3)
        with self.assertRaises(FleetJobsError) as ctx:
            self.d.shed_job("job-g", NODE, 3, "thermal", now=NOW)
        self.assertIn("attempts exhausted", str(ctx.exception))

    def test_shed_not_claimed_rejected(self):
        with self.assertRaises(FleetJobsError) as ctx:
            self.d.shed_job("job-gone", NODE, 1, "thermal", now=NOW)
        self.assertIn("not claimed", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
