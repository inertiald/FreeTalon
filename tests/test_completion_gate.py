"""Named-shape tests for the deterministic completion gate.

Meeting decision 2026-12-20: a completion verdict requires (a) the
real suite result AND (b) criteria agreement; the plan's own
self-reported COMPLETED status is excluded as evidence. Motivating
case: run 31 at 346a73a -- PlanStatus.COMPLETED, goal verdict PASS,
external score 16/17 with one errored test -- stood labelled a
completion. Under the gate it is NOT_COMPLETED.
"""

from __future__ import annotations

import unittest

from freetalon.screening.failure_visibility import (
    completion_gate,
    completion_verdict_for_record,
)

CLEAN_17 = {
    "total": 17,
    "passed": 17,
    "failed_tests": [],
    "error_tests": [],
}

RUN31_SCORE = {
    "total": 17,
    "passed": 16,
    "failed_tests": [],
    "error_tests": [
        "test_notes.NotesChangeTests.test_bulk_create_rejects_bad_shapes"
    ],
}


class CompletionGateTests(unittest.TestCase):
    def test_passing_tree_labelled_failed_is_completed(self):
        # The plan called itself FAILED; the suite is fully green
        # and the criteria verdict is PASS. The self-report is
        # excluded, so the gate completes the run.
        gate = completion_gate(
            CLEAN_17, criteria_verdict="PASS", plan_status="PlanStatus.FAILED"
        )
        self.assertEqual(gate["verdict"], "COMPLETED")
        self.assertTrue(gate["suite_ok"])
        self.assertTrue(gate["criteria_ok"])
        self.assertEqual(gate["reasons"], [])

    def test_16_of_17_tree_labelled_completed_is_not_completed(self):
        # Run 31's exact shape: label COMPLETED, criteria PASS,
        # suite 16/17 with an errored test.
        gate = completion_gate(
            RUN31_SCORE,
            criteria_verdict="PASS",
            plan_status="PlanStatus.COMPLETED",
        )
        self.assertEqual(gate["verdict"], "NOT_COMPLETED")
        self.assertFalse(gate["suite_ok"])
        self.assertTrue(gate["criteria_ok"])
        self.assertTrue(any("errored" in r for r in gate["reasons"]))
        self.assertTrue(any("16/17" in r for r in gate["reasons"]))

    def test_self_report_only_completion_is_not_completed(self):
        # Nothing but the plan's own COMPLETED label: no suite
        # result, no criteria verdict. Missing evidence is not
        # agreement.
        gate = completion_gate(
            None, criteria_verdict=None, plan_status="PlanStatus.COMPLETED"
        )
        self.assertEqual(gate["verdict"], "NOT_COMPLETED")
        self.assertFalse(gate["suite_ok"])
        self.assertFalse(gate["criteria_ok"])
        self.assertTrue(any("no external suite" in r for r in gate["reasons"]))
        self.assertTrue(any("no criteria verdict" in r for r in gate["reasons"]))

    def test_label_never_changes_the_verdict(self):
        # Same evidence, every label: the verdict is identical.
        for label in ("PlanStatus.COMPLETED", "PlanStatus.FAILED", None):
            gate = completion_gate(
                CLEAN_17, criteria_verdict="PASS", plan_status=label
            )
            self.assertEqual(gate["verdict"], "COMPLETED")
            gate = completion_gate(
                RUN31_SCORE, criteria_verdict="PASS", plan_status=label
            )
            self.assertEqual(gate["verdict"], "NOT_COMPLETED")

    def test_criteria_must_agree(self):
        for verdict in ("FAIL", "PARTIAL", "INCONCLUSIVE", "UNMEASURABLE"):
            gate = completion_gate(
                CLEAN_17,
                criteria_verdict=verdict,
                plan_status="PlanStatus.COMPLETED",
            )
            self.assertEqual(gate["verdict"], "NOT_COMPLETED", verdict)
            self.assertTrue(gate["suite_ok"])
            self.assertFalse(gate["criteria_ok"])

    def test_record_shape_run31(self):
        record = {
            "plan_status": "PlanStatus.COMPLETED",
            "goal_verdict": "PASS",
            "score": RUN31_SCORE,
        }
        gate = completion_verdict_for_record(record)
        self.assertEqual(gate["verdict"], "NOT_COMPLETED")

    def test_record_shape_clean(self):
        record = {
            "plan_status": "PlanStatus.FAILED",
            "criteria_verdict": "PASS",
            "score": CLEAN_17,
        }
        gate = completion_verdict_for_record(record)
        self.assertEqual(gate["verdict"], "COMPLETED")


if __name__ == "__main__":
    unittest.main()
