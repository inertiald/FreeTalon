"""Named-shape tests for the verdict-seam verification pass.

Judge calibration by replay (2026-12-20): of 945 records with a
criteria verdict, 234 suite-full trees were withheld solely because
the criteria verdict was not PASS, and 155 of those sat in the
three process-terminal failure classes (timeout_retries_exhausted
68/68, judge-inconclusive 50/50, plan-failed 37/37 suite-full yet
unanimously not-PASS). The fix at the verdict seam: a
process-terminal INCONCLUSIVE/timeout ending with a shipped or
restored tree becomes "no verdict yet" plus a verification pass
over that tree, instead of standing as not-PASS. The deterministic
completion gate (f610ceb) is untouched: COMPLETED still requires
the real suite full-pass AND a criteria PASS.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from freetalon.screening.failure_visibility import (
    completion_gate,
    completion_verdict_for_record,
    verdict_seam_resolution,
)

CLEAN_17 = {
    "total": 17,
    "passed": 17,
    "failed_tests": [],
    "error_tests": [],
}

FAILING_16_OF_17 = {
    "total": 17,
    "passed": 16,
    "failed_tests": [],
    "error_tests": [
        "test_notes.NotesChangeTests.test_bulk_create_rejects_bad_shapes"
    ],
}


class CountingPass:
    """A verification pass that records its invocations."""

    def __init__(self, result):
        self.result = result
        self.calls: list[str] = []

    def __call__(self, tree_root: str):
        self.calls.append(tree_root)
        return self.result


class VerdictSeamVerificationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tree = Path(self._tmp.name) / "shipped"
        self.tree.mkdir()

    def test_inconclusive_terminal_with_tree_invokes_verification(self):
        # INCONCLUSIVE criteria + timeout classification + a shipped
        # tree: the pass runs over the tree, its PASS becomes the
        # criteria verdict, and the gate completes the run on the
        # full suite.
        verification = CountingPass("PASS")
        result = verdict_seam_resolution(
            CLEAN_17,
            criteria_verdict="INCONCLUSIVE",
            failure_classification="timeout_retries_exhausted",
            plan_status="PlanStatus.FAILED",
            shipped_tree_root=self.tree,
            verification_pass=verification,
        )
        self.assertEqual(verification.calls, [str(self.tree)])
        self.assertTrue(result["verification_invoked"])
        self.assertEqual(result["verdict_state"], "verified")
        self.assertEqual(result["criteria_verdict"], "PASS")
        self.assertEqual(result["terminal_criteria_verdict"], "INCONCLUSIVE")
        self.assertEqual(result["verdict"], "COMPLETED")
        self.assertTrue(result["suite_ok"])
        self.assertTrue(result["criteria_ok"])

    def test_each_process_terminal_class_with_tree_invokes(self):
        for classification in (
            "timeout_retries_exhausted",
            "judge-inconclusive",
            "plan-failed",
        ):
            verification = CountingPass("PASS")
            result = verdict_seam_resolution(
                CLEAN_17,
                criteria_verdict="FAIL",
                failure_classification=classification,
                shipped_tree_root=self.tree,
                verification_pass=verification,
            )
            self.assertEqual(len(verification.calls), 1, classification)
            self.assertEqual(result["verdict"], "COMPLETED", classification)

    def test_inconclusive_without_tree_is_unchanged(self):
        # No shipped tree: no pass is invoked and the outcome is
        # exactly the standing gate outcome for INCONCLUSIVE.
        verification = CountingPass("PASS")
        result = verdict_seam_resolution(
            CLEAN_17,
            criteria_verdict="INCONCLUSIVE",
            failure_classification="judge-inconclusive",
            plan_status="PlanStatus.FAILED",
            verification_pass=verification,
        )
        self.assertEqual(verification.calls, [])
        self.assertFalse(result["verification_invoked"])
        self.assertEqual(result["verdict_state"], "standing")
        gate = completion_gate(CLEAN_17, criteria_verdict="INCONCLUSIVE")
        self.assertEqual(result["verdict"], gate["verdict"])
        self.assertEqual(result["reasons"], gate["reasons"])
        self.assertEqual(result["verdict"], "NOT_COMPLETED")

    def test_missing_tree_path_is_unchanged(self):
        verification = CountingPass("PASS")
        result = verdict_seam_resolution(
            CLEAN_17,
            criteria_verdict="INCONCLUSIVE",
            shipped_tree_root=Path(self._tmp.name) / "does-not-exist",
            verification_pass=verification,
        )
        self.assertEqual(verification.calls, [])
        self.assertFalse(result["verification_invoked"])
        self.assertEqual(result["verdict"], "NOT_COMPLETED")

    def test_non_terminal_ending_with_tree_is_unchanged(self):
        # A standing FAIL criteria verdict is a real verdict: the
        # seam does not re-open it even when a tree exists.
        verification = CountingPass("PASS")
        result = verdict_seam_resolution(
            CLEAN_17,
            criteria_verdict="FAIL",
            failure_classification="test-failure",
            shipped_tree_root=self.tree,
            verification_pass=verification,
        )
        self.assertEqual(verification.calls, [])
        self.assertEqual(result["verdict_state"], "standing")
        self.assertEqual(result["verdict"], "NOT_COMPLETED")

    def test_failing_tree_is_still_not_pass(self):
        # Verification PASS over the tree cannot promote a tree
        # whose suite is not full: the gate's suite prong stands.
        verification = CountingPass("PASS")
        result = verdict_seam_resolution(
            FAILING_16_OF_17,
            criteria_verdict="INCONCLUSIVE",
            failure_classification="timeout_retries_exhausted",
            shipped_tree_root=self.tree,
            verification_pass=verification,
        )
        self.assertEqual(len(verification.calls), 1)
        self.assertEqual(result["criteria_verdict"], "PASS")
        self.assertFalse(result["suite_ok"])
        self.assertEqual(result["verdict"], "NOT_COMPLETED")
        self.assertTrue(any("16/17" in r for r in result["reasons"]))

    def test_verification_fail_is_a_real_not_pass(self):
        verification = CountingPass("FAIL")
        result = verdict_seam_resolution(
            CLEAN_17,
            criteria_verdict="INCONCLUSIVE",
            failure_classification="plan-failed",
            shipped_tree_root=self.tree,
            verification_pass=verification,
        )
        self.assertEqual(result["verdict_state"], "verified")
        self.assertEqual(result["criteria_verdict"], "FAIL")
        self.assertFalse(result["criteria_ok"])
        self.assertEqual(result["verdict"], "NOT_COMPLETED")

    def test_verification_inconclusive_is_no_verdict_yet(self):
        # The pass ran but produced no verdict: the outcome is
        # "no verdict yet", NOT_COMPLETED, and carries no standing
        # criteria verdict -- not the inherited terminal not-PASS.
        verification = CountingPass("INCONCLUSIVE")
        result = verdict_seam_resolution(
            CLEAN_17,
            criteria_verdict="INCONCLUSIVE",
            failure_classification="timeout_retries_exhausted",
            shipped_tree_root=self.tree,
            verification_pass=verification,
        )
        self.assertTrue(result["verification_invoked"])
        self.assertEqual(result["verdict_state"], "no_verdict_yet")
        self.assertIsNone(result["criteria_verdict"])
        self.assertEqual(result["verdict"], "NOT_COMPLETED")
        self.assertTrue(
            any("no verdict yet" in r for r in result["reasons"])
        )

    def test_default_pass_without_clauses_is_no_verdict_yet(self):
        # The default clause-probe pass with no clauses to probe
        # produces no evidence, hence no verdict -- never a PASS.
        result = verdict_seam_resolution(
            CLEAN_17,
            criteria_verdict="INCONCLUSIVE",
            failure_classification="judge-inconclusive",
            shipped_tree_root=self.tree,
        )
        self.assertTrue(result["verification_invoked"])
        self.assertEqual(result["verdict_state"], "no_verdict_yet")
        self.assertEqual(result["verdict"], "NOT_COMPLETED")

    def test_record_shape_routes_through_the_seam(self):
        verification = CountingPass("PASS")
        record = {
            "plan_status": "PlanStatus.FAILED",
            "goal_verdict": "INCONCLUSIVE",
            "failure_classification": "timeout_retries_exhausted",
            "shipped_tree_root": str(self.tree),
            "score": CLEAN_17,
        }
        result = completion_verdict_for_record(
            record, verification_pass=verification
        )
        self.assertEqual(verification.calls, [str(self.tree)])
        self.assertEqual(result["verdict"], "COMPLETED")

    def test_record_shape_without_tree_is_the_plain_gate(self):
        record = {
            "plan_status": "PlanStatus.COMPLETED",
            "goal_verdict": "PASS",
            "score": CLEAN_17,
        }
        result = completion_verdict_for_record(record)
        self.assertEqual(result["verdict"], "COMPLETED")
        self.assertNotIn("verification_invoked", result)


if __name__ == "__main__":
    unittest.main()
