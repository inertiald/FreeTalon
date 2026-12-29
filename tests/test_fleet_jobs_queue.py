"""QUEUE V Slice C slice C3: queueing + refusal semantics.

Pinned rules (design section Slice C3 + 5.2):
  * placement gains ONE optional field, queue_timeout_s (positive
    number; absent = DEFAULT_QUEUE_TIMEOUT_S = 3600). A
    non-positive value is rejected BY NAME at submit.
  * C5(c): when a census is supplied and the job's class is
    allowed by NO node's policy, submit refuses BY NAME
    ("no node policy admits class ...").
  * A job pending past its queue_timeout_s moves to done/ with
    queue_expired.json {job_id, submitted_at, expired_at,
    queue_timeout_s, last_routing}; a job claimed before its
    bound never expires.
  * The queue summary reports {pending_count,
    oldest_pending_age_s}.
  * Claw: FleetPlacementError splits by cause -- never-fits /
    policy-empty fail immediately BY NAME; transiently
    unplaceable (feasible set non-empty, all busy/hot) SUBMITS
    as a pool job and reports status queued with age in lineage.
"""
import json
import sys
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from freetalon.orchestrator.claws.fleet import FleetClaw
from freetalon.orchestrator.fleet_jobs import (
    DEFAULT_QUEUE_TIMEOUT_S,
    FleetJobsDispatcher,
    FleetJobsError,
    queue_timeout_for,
)

NODE = "node-a"
OTHER = "node-b"
CENSUS = {
    NODE: {"cores": 16, "ram_mib": 31677, "slots": 8,
           "reserved_mem_mib": 3168, "temp_ceiling_c": 85,
           "node_policy": "firm"},
    OTHER: {"cores": 8, "ram_mib": 15962, "slots": 4,
            "reserved_mem_mib": 1597, "temp_ceiling_c": 85,
            "node_policy": "firm"},
}
NONE_CENSUS = {
    NODE: dict(CENSUS[NODE], node_policy="none"),
    OTHER: dict(CENSUS[OTHER], node_policy="none"),
}


def make_dispatcher(root, census=CENSUS):
    root.mkdir(parents=True, exist_ok=True)
    if census is not None:
        (root / "nodes.json").write_text(json.dumps(census))
    return FleetJobsDispatcher(root)


def spec_of(root, job_id, where="pending"):
    return json.loads(
        (root / "queue" / where / job_id / "spec.json").read_text())


class QueueVocabularyTests(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.d = make_dispatcher(self.root)

    def tearDown(self):
        self._tmp.cleanup()

    def test_default_bound_is_3600_and_applies_undeclared(self):
        self.assertEqual(DEFAULT_QUEUE_TIMEOUT_S, 3600)
        job = self.d.submit("run1", NODE, ["/bin/true"],
                            placement={"class": "firm"})
        self.assertEqual(
            queue_timeout_for(spec_of(self.root, job)), 3600)

    def test_declared_bound_is_carried(self):
        job = self.d.submit("run1", NODE, ["/bin/true"], placement={
            "class": "firm", "queue_timeout_s": 150})
        self.assertEqual(spec_of(self.root, job)["placement"]
                         ["queue_timeout_s"], 150)
        self.assertEqual(
            queue_timeout_for(spec_of(self.root, job)), 150)

    def test_non_positive_bound_rejected_by_name(self):
        for bad in (0, -5, "150", True, None):
            with self.assertRaises(FleetJobsError) as cm:
                self.d.submit("run1", NODE, ["/bin/true"], placement={
                    "class": "firm", "queue_timeout_s": bad})
            self.assertIn("queue_timeout_s", str(cm.exception))

    def test_policy_empty_refused_at_submit_by_name(self):
        d = make_dispatcher(self.root / "none", census=NONE_CENSUS)
        with self.assertRaises(FleetJobsError) as cm:
            d.submit("run1", None, ["/bin/true"],
                     placement={"class": "firm"})
        self.assertIn("no node policy admits class", str(cm.exception))
        self.assertIn("firm", str(cm.exception))

    def test_policy_empty_spare_only_refuses_firm_not_spare(self):
        census = {n: dict(e, node_policy="spare-only")
                  for n, e in CENSUS.items()}
        d = make_dispatcher(self.root / "spare", census=census)
        with self.assertRaises(FleetJobsError) as cm:
            d.submit("run1", None, ["/bin/true"],
                     placement={"class": "firm"})
        self.assertIn("no node policy admits class", str(cm.exception))
        job = d.submit("run1", None, ["/bin/true"],
                       placement={"class": "spare"})
        self.assertTrue(job)


class QueueExpiryTests(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.d = make_dispatcher(self.root)

    def tearDown(self):
        self._tmp.cleanup()

    def _submit_aged(self, run, bound, age, node=None):
        job = self.d.submit(run, node, ["/bin/true"], placement={
            "class": "firm", "queue_timeout_s": bound,
            "resources": {"cpu_slots": 1, "mem_mib": 512}})
        p = self.root / "queue" / "pending" / job / "spec.json"
        spec = json.loads(p.read_text())
        spec["submitted_at"] = time.time() - age
        p.write_text(json.dumps(spec, indent=2, sort_keys=True))
        return job, spec["submitted_at"]

    def test_expiry_at_bound_with_exact_record(self):
        job, submitted = self._submit_aged("runx", 10, age=100)
        (self.root / "routing").mkdir(parents=True, exist_ok=True)
        (self.root / "routing" / f"{job}.json").write_text(json.dumps(
            {"preferred": NODE, "score": [0, 7, 0.1, -90.0, NODE],
             "runner_up": OTHER, "computed_at": submitted + 1,
             "components": {}}))
        now = submitted + 100
        actions = self.d.queue_sweep(now=now)
        self.assertEqual([a["job_id"] for a in actions], [job])
        rec = json.loads((self.root / "queue" / "done" / job
                          / "queue_expired.json").read_text())
        self.assertEqual(rec["job_id"], job)
        self.assertEqual(rec["submitted_at"], submitted)
        self.assertEqual(rec["expired_at"], now)
        self.assertEqual(rec["queue_timeout_s"], 10)
        self.assertEqual(rec["last_routing"]["preferred"], NODE)
        self.assertEqual(rec["last_routing"]["score"],
                         [0, 7, 0.1, -90.0, NODE])
        self.assertFalse((self.root / "queue" / "pending" / job).exists())
        state, detail = self.d.job_state(
            {"run_id": "runx", "node": None, "job_id": job})
        self.assertEqual(state, "queue-expired")
        self.assertEqual(detail["queue_timeout_s"], 10)

    def test_expiry_without_routing_names_reason(self):
        job, submitted = self._submit_aged("runx", 10, age=100)
        self.d.queue_sweep(now=submitted + 100)
        rec = json.loads((self.root / "queue" / "done" / job
                          / "queue_expired.json").read_text())
        self.assertIn("reason", rec["last_routing"])

    def test_job_claimed_before_bound_never_expires(self):
        job, submitted = self._submit_aged("runx", 10, age=5)
        import os
        (self.root / "queue" / "claimed").mkdir(parents=True,
                                                exist_ok=True)
        os.rename(self.root / "queue" / "pending" / job,
                  self.root / "queue" / "claimed" / job)
        (self.root / "queue" / "claimed" / job
         / "claimed.json").write_text(json.dumps(
             {"claimed_at": submitted + 5, "node": NODE, "attempt": 1}))
        actions = self.d.queue_sweep(now=submitted + 10000)
        self.assertEqual(actions, [])
        self.assertTrue((self.root / "queue" / "claimed" / job).is_dir())

    def test_job_inside_bound_not_expired_and_summary(self):
        job, submitted = self._submit_aged("runx", 1000, age=10)
        self.assertEqual(self.d.queue_sweep(now=submitted + 10), [])
        summary = self.d.queue_summary(now=submitted + 10)
        self.assertEqual(summary["pending_count"], 1)
        self.assertAlmostEqual(summary["oldest_pending_age_s"], 10,
                               places=6)
        state, detail = self.d.job_state(
            {"run_id": "runx", "node": None, "job_id": job})
        self.assertEqual(state, "pending")
        self.assertTrue(detail["queued"])
        self.assertEqual(detail["queue_timeout_s"], 1000)
        self.assertAlmostEqual(detail["queue_age_s"], 10, delta=1.0)


class ClawQueueTests(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        base = Path(self._tmp.name)
        self.root = base / "fleet-jobs"
        self.workdir = base / "workdir"
        self.workdir.mkdir(parents=True)
        self.root.mkdir(parents=True)
        self.addCleanup(self._tmp.cleanup)

    def _claw(self, census, telemetry=None):
        (self.root / "nodes.json").write_text(json.dumps(census))
        (self.root / "seen.json").write_text(
            json.dumps({n: time.time() for n in census}))
        if telemetry is not None:
            (self.root / "telemetry.json").write_text(
                json.dumps(telemetry))
        return FleetClaw(FleetJobsDispatcher(self.root),
                         wait_poll_s=0.05)

    def test_claw_transient_queues_as_pool(self):
        # One firm node, budget 4 slots, all 4 used by fresh
        # telemetry: feasible in principle, busy right now.
        census = {NODE: {"cores": 8, "ram_mib": 16384, "slots": 4,
                         "reserved_mem_mib": 1639,
                         "temp_ceiling_c": 85, "node_policy": "firm",
                         "metrics": {"cpu_load": 0.4}}}
        telemetry = {NODE: {"load1": 0.4, "temp_c": 40.0,
                            "slots_used": 4, "ts": time.time()}}
        claw = self._claw(census, telemetry)
        record = claw.handler({
            "argv": [sys.executable, "-c", "pass"],
            "workdir": str(self.workdir), "timeout_s": 30,
            "run_id": "claw-transient", "cpu_slots": 1,
            "queue_timeout_s": 0.6})
        self.assertEqual(record["status"], "queued", record)
        fleet = record["fleet"]
        self.assertTrue(fleet["queued"])
        self.assertIn("job_id", fleet)
        self.assertIn("--pool--", fleet["job_id"])
        self.assertGreaterEqual(fleet["queue_age_s"], 0.5)
        self.assertEqual(fleet["queue_timeout_s"], 0.6)

    def test_claw_permanent_fails_immediately(self):
        # Policy-empty: no node admits firm -- permanent, by name,
        # and nothing is submitted.
        census = {NODE: {"cores": 8, "ram_mib": 16384, "slots": 4,
                         "node_policy": "none",
                         "metrics": {"cpu_load": 0.4}}}
        claw = self._claw(census)
        record = claw.handler({
            "argv": [sys.executable, "-c", "pass"],
            "workdir": str(self.workdir), "timeout_s": 30,
            "run_id": "claw-permanent"})
        self.assertEqual(record["status"], "failed", record)
        self.assertIn("no eligible node", record["error"])
        pending = self.root / "queue" / "pending"
        self.assertFalse(pending.is_dir() and list(pending.iterdir()))


if __name__ == "__main__":
    unittest.main()
