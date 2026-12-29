"""QUEUE V Slice A slice 6: claim lease + fencing + retryable requeue.

Brief section 5, slice 6 / section 3.5: claimed.json gains attempt
and lease_expires_at; a heartbeat extends the lease; result posts
are fenced by attempt (a superseded attempt's late result is
rejected BY NAME); the dispatcher/CLI sweeper in job_state/wait
returns an expired retryable job to pending (attempt+1, cap 3) and
marks an expired non-retryable job lost AT EXPIRY -- not at the old
timeout+600 silence rule, which stranded claims forever (slice-3
live test: a claim the server had processed stranded in claimed/).

The standalone server, runner, and operator CLI implement these
rules inline (they cannot import this package); the functions here
are the contract the tests pin, the spare_yield_due / admission /
memwrap precedent.
"""
from __future__ import annotations

import json
import time
import unittest
import unittest.mock
from pathlib import Path
from tempfile import TemporaryDirectory

from freetalon.orchestrator.fleet_jobs import (
    LEASE_DURATION_S,
    MAX_ATTEMPTS,
    FleetJobsDispatcher,
    attempt_accepted,
    claim_record,
    heartbeat_extension,
    lease_deadline,
    lease_expired,
    spec_retryable,
    stale_attempt_error,
    sweep_decision,
)

NOW = 1_700_000_000.0


def spec(retryable=None):
    s = {"job_id": "r--n--0", "node": "n", "argv": ["/bin/true"]}
    if retryable is not None:
        s["placement"] = {"retryable": retryable}
    return s


def claimed(attempt=1, age=0.0, lease_s=LEASE_DURATION_S):
    return claim_record("n", NOW - age, attempt=attempt, lease_s=lease_s)


class ClaimRecordTests(unittest.TestCase):
    def test_shape(self):
        rec = claim_record("node-a", NOW)
        self.assertEqual(rec, {"node": "node-a", "claimed_at": NOW,
                               "attempt": 1,
                               "lease_expires_at": NOW + 180.0})
        self.assertEqual(LEASE_DURATION_S, 180.0)

    def test_attempt_and_lease_parameters(self):
        rec = claim_record("n", NOW, attempt=2, lease_s=60.0)
        self.assertEqual(rec["attempt"], 2)
        self.assertEqual(rec["lease_expires_at"], NOW + 60.0)

    def test_bad_attempt_reads_as_first(self):
        for bad in (0, -1, "2", 2.0, True, None):
            self.assertEqual(
                claim_record("n", NOW, attempt=bad)["attempt"], 1)


class LeaseDeadlineTests(unittest.TestCase):
    def test_stamped_deadline_wins(self):
        info = {"claimed_at": NOW, "lease_expires_at": NOW + 42.0}
        self.assertEqual(lease_deadline(info), NOW + 42.0)

    def test_legacy_record_falls_back_to_claimed_at_plus_lease(self):
        self.assertEqual(lease_deadline({"claimed_at": NOW}),
                         NOW + LEASE_DURATION_S)

    def test_no_timestamps_no_deadline(self):
        self.assertIsNone(lease_deadline({}))
        self.assertIsNone(lease_deadline(None))
        self.assertIsNone(lease_deadline({"claimed_at": "soon"}))

    def test_expired_only_after_deadline(self):
        info = claimed()
        self.assertFalse(lease_expired(info, NOW + 179.0))
        self.assertTrue(lease_expired(info, NOW + 181.0))
        self.assertFalse(lease_expired({}, NOW + 10 ** 9))


class HeartbeatTests(unittest.TestCase):
    def test_extension_preserves_identity(self):
        info = claimed(attempt=2)
        out = heartbeat_extension(info, NOW + 100.0)
        self.assertEqual(out["lease_expires_at"], NOW + 100.0 + 180.0)
        self.assertEqual(out["node"], info["node"])
        self.assertEqual(out["claimed_at"], info["claimed_at"])
        self.assertEqual(out["attempt"], 2)
        # The input record is not mutated.
        self.assertEqual(info["lease_expires_at"], NOW + 180.0)

    def test_non_record_has_no_extension(self):
        self.assertIsNone(heartbeat_extension(None, NOW))
        self.assertIsNone(heartbeat_extension("x", NOW))


class RetryableTests(unittest.TestCase):
    def test_declaration(self):
        self.assertTrue(spec_retryable(spec(True)))
        self.assertFalse(spec_retryable(spec(False)))
        self.assertFalse(spec_retryable(spec()))
        self.assertFalse(spec_retryable(
            {"placement": {"retryable": "yes"}}))
        self.assertFalse(spec_retryable(None))
        self.assertFalse(spec_retryable({}))


class SweepDecisionTests(unittest.TestCase):
    def test_live_lease_is_none(self):
        d = sweep_decision(spec(True), claimed(), NOW + 60.0)
        self.assertEqual(d["action"], "none")

    def test_expired_retryable_requeues_with_next_attempt(self):
        d = sweep_decision(spec(True), claimed(attempt=1),
                           NOW + 181.0)
        self.assertEqual(d["action"], "requeue")
        self.assertEqual(d["attempt"], 1)
        self.assertEqual(d["next_attempt"], 2)
        d = sweep_decision(spec(True), claimed(attempt=2),
                           NOW + 181.0)
        self.assertEqual(d["action"], "requeue")
        self.assertEqual(d["next_attempt"], 3)

    def test_expired_non_retryable_is_lost_at_expiry(self):
        for s in (spec(False), spec()):
            d = sweep_decision(s, claimed(), NOW + 181.0)
            self.assertEqual(d["action"], "lost")
            self.assertIn("not retryable", d["reason"])

    def test_attempts_cap_at_three(self):
        self.assertEqual(MAX_ATTEMPTS, 3)
        d = sweep_decision(spec(True), claimed(attempt=3),
                           NOW + 181.0)
        self.assertEqual(d["action"], "lost")
        self.assertIn("attempts exhausted", d["reason"])
        self.assertIn("3/3", d["reason"])


class FencingTests(unittest.TestCase):
    def test_current_attempt_accepted(self):
        self.assertEqual(attempt_accepted(2, 2), (True, None))
        self.assertEqual(attempt_accepted(1, 1), (True, None))

    def test_superseded_attempt_rejected(self):
        ok, why = attempt_accepted(2, 1)
        self.assertFalse(ok)
        self.assertIn("attempt=1", why)
        self.assertIn("attempt=2", why)

    def test_future_attempt_rejected(self):
        ok, _why = attempt_accepted(1, 2)
        self.assertFalse(ok)

    def test_undeclared_attempt_accepted_for_rollout(self):
        # A pre-slice-6 runner posts no attempt; its result must not
        # be stranded mid-rollout.
        self.assertEqual(attempt_accepted(3, None), (True, None))

    def test_rejection_names_job_and_attempts(self):
        msg = stale_attempt_error("run1--freetalon-8abf--0", 2, 1)
        self.assertEqual(
            msg,
            "STALE-ATTEMPT job=run1--freetalon-8abf--0 attempt=1 "
            "superseded by attempt=2")


class DispatcherSweepTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "fleet-jobs"
        for sub in ("queue/pending", "queue/claimed", "queue/done",
                    "results", "runs"):
            (self.root / sub).mkdir(parents=True)
        self.d = FleetJobsDispatcher(self.root)

    def _claim(self, job_id, retryable, attempt=1, age=0.0):
        """Simulate a server claim of a pending job at NOW-age."""
        pending = self.root / "queue" / "pending" / job_id
        pending.mkdir(parents=True)
        s = {"job_id": job_id, "run_id": "r", "node": "n",
             "argv": ["/bin/true"], "timeout_s": 3600.0,
             "submitted_at": NOW - age}
        if retryable is not None:
            s["placement"] = {"retryable": retryable}
        (pending / "spec.json").write_text(json.dumps(s))
        claimed = self.root / "queue" / "claimed" / job_id
        pending.rename(claimed)
        (claimed / "claimed.json").write_text(json.dumps(
            claim_record("n", NOW - age, attempt=attempt)))
        return {"run_id": "r", "node": "n", "job_id": job_id,
                "timeout_s": 3600.0}

    def test_live_claim_untouched(self):
        job = self._claim("r--n--0", True, age=10.0)
        with unittest.mock.patch("time.time", return_value=NOW):
            state, detail = self.d.job_state(job)
        self.assertEqual(state, "claimed")
        self.assertEqual(detail["attempt"], 1)
        self.assertTrue(
            (self.root / "queue" / "claimed" / "r--n--0").is_dir())

    def test_expired_retryable_returns_to_pending(self):
        job = self._claim("r--n--0", True, age=181.0)
        with unittest.mock.patch("time.time", return_value=NOW):
            state, detail = self.d.job_state(job)
        self.assertEqual(state, "pending")
        self.assertEqual(detail["attempt"], 2)
        self.assertEqual(detail["requeued_from_attempt"], 1)
        pending = self.root / "queue" / "pending" / "r--n--0"
        self.assertTrue(pending.is_dir())
        lease = json.loads((pending / "lease.json").read_text())
        self.assertEqual(lease["attempt"], 1)
        self.assertFalse((pending / "claimed.json").exists())

    def test_expired_non_retryable_is_lost_not_timeout600(self):
        # age 181s << timeout 3600 + 600: the old rule would still
        # call this claimed; the lease calls it lost, by name.
        job = self._claim("r--n--0", False, age=181.0)
        with unittest.mock.patch("time.time", return_value=NOW):
            state, detail = self.d.job_state(job)
        self.assertEqual(state, "lost")
        self.assertIn("not retryable", detail["reason"])
        done = self.root / "queue" / "done" / "r--n--0"
        self.assertTrue(done.is_dir())
        lost = json.loads((done / "lost.json").read_text())
        self.assertEqual(lost["attempt"], 1)

    def test_attempts_cap_across_requeues(self):
        job = self._claim("r--n--0", True, attempt=1, age=181.0)
        with unittest.mock.patch("time.time", return_value=NOW):
            self.assertEqual(self.d.job_state(job)[0], "pending")
        # Reclaim at attempt 2, expire again -> requeue (attempt 3).
        self._reclaim("r--n--0", attempt=2, age=181.0)
        with unittest.mock.patch("time.time", return_value=NOW):
            state, detail = self.d.job_state(job)
        self.assertEqual((state, detail["attempt"]), ("pending", 3))
        # Reclaim at attempt 3, expire again -> lost (cap).
        self._reclaim("r--n--0", attempt=3, age=181.0)
        with unittest.mock.patch("time.time", return_value=NOW):
            state, detail = self.d.job_state(job)
        self.assertEqual(state, "lost")
        self.assertIn("attempts exhausted", detail["reason"])

    def _reclaim(self, job_id, attempt, age):
        pending = self.root / "queue" / "pending" / job_id
        claimed = self.root / "queue" / "claimed" / job_id
        pending.rename(claimed)
        (claimed / "claimed.json").write_text(json.dumps(
            claim_record("n", NOW - age, attempt=attempt)))

    def test_wait_returns_lost_at_lease_expiry(self):
        job = self._claim("r--n--0", False, age=181.0)
        manifest = {"run_id": "r", "submitted_at": NOW,
                    "jobs": [{"job_id": "r--n--0", "node": "n",
                              "argv": ["/bin/true"],
                              "timeout_s": 3600.0}]}
        (self.root / "runs" / "r.json").write_text(json.dumps(manifest))
        started = time.time()
        out = self.d.wait("r", timeout_s=30.0, poll_s=0.05)
        self.assertLess(time.time() - started, 10.0)
        self.assertEqual(out["states"], {"r--n--0": "lost"})
        self.assertEqual(out["lost"], ["r--n--0"])
        self.assertFalse(out["timed_out"])

    def test_sweep_expired_reports_only_acted_jobs(self):
        self._claim("r--n--0", True, age=181.0)
        self._claim("r--n--1", False, age=181.0)
        self._claim("r--n--2", True, age=5.0)
        actions = self.d.sweep_expired(now=NOW)
        self.assertEqual(
            {a["job_id"]: a["action"] for a in actions},
            {"r--n--0": "requeue", "r--n--1": "lost"})


if __name__ == "__main__":
    unittest.main()
