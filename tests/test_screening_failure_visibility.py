"""Failure-visibility tests: run records must say WHY a plan failed.

Pinned contract (diagnosis: stewbert/planstatus-failed-diagnosis-
2026-12-02.md, batch at 59257df runs 5-6):

* a FAILED run whose external score is 17/17 passing carries the
  timeout classification derived from the judge outcome -- not
  null, and not a test failure;
* a FAILED run with an INCONCLUSIVE goal verdict and no timeout
  evidence is classified judge-inconclusive;
* a FAILED run whose score actually failed/errored tests is
  classified test-failure;
* a COMPLETED run keeps the historical shape: both fields null.
"""
from __future__ import annotations

import json
import unittest

from freetalon.screening.failure_visibility import failure_record_fragment

PASSING_SCORE = {"total": 17, "passed": 17, "failed_tests": [], "error_tests": []}

# The 59257df run-5 outcome, reduced to the fields the driver has:
# judge retry -> escalation_converted (timeout_retries_exhausted)
# -> re-plans fail -> judge escalates "stalled" -> INCONCLUSIVE.
RUN5_DECISION_HISTORY = [
    {"version": 1, "decision": "retry", "reason": "transient timeout; retries remain"},
    {
        "version": 1,
        "decision": "replan",
        "reason": "escalation converted to re-plan: timed-out nodes "
        "exhausted their retries — re-plan budget remains",
        "failure_class": "timeout_retries_exhausted",
    },
    {
        "version": 3,
        "decision": "escalate",
        "reason": "no criterion has newly passed across 2 re-plans; stalled",
    },
]


def run_record(plan_status, score, **outcome):
    """A per-run result JSON in write_run_record's shape, with the
    fragment merged exactly as the driver merges it."""
    record = {
        "task": "b",
        "plan_status": str(plan_status),
        "score": score,
        "failure_classification": None,
        "classification_notes": None,
    }
    record.update(failure_record_fragment(plan_status, score=score, **outcome))
    return record


class FailureVisibilityTests(unittest.TestCase):
    def test_failed_all_tests_passing_carries_timeout_classification(self):
        record = run_record(
            "PlanStatus.FAILED",
            PASSING_SCORE,
            goal_verdict="INCONCLUSIVE",
            goal_detail="escalated: timed-out nodes exhausted their retries",
            decision_history=RUN5_DECISION_HISTORY,
        )
        self.assertEqual(record["score"]["passed"], 17)
        self.assertEqual(record["failure_classification"], "timeout_retries_exhausted")
        self.assertTrue(record["classification_notes"])
        # The record stays plain JSON, classification included.
        self.assertEqual(
            json.loads(json.dumps(record))["failure_classification"],
            "timeout_retries_exhausted",
        )

    def test_failed_inconclusive_without_timeout_is_judge_inconclusive(self):
        fragment = failure_record_fragment(
            "PlanStatus.FAILED",
            goal_verdict="INCONCLUSIVE",
            goal_detail="goal verdict inconclusive: clauses 1/4 verified",
            decision_history=[
                {"version": 4, "decision": "escalate",
                 "reason": "re-plan budget spent (3 re-plans)"}
            ],
            score=PASSING_SCORE,
        )
        self.assertEqual(fragment["failure_classification"], "judge-inconclusive")
        self.assertIn("1/4", fragment["classification_notes"])

    def test_failed_with_failing_tests_is_test_failure(self):
        score = {
            "total": 17, "passed": 12,
            "failed_tests": ["test_notes.NotesChangeTests.test_create"],
            "error_tests": ["test_notes.NotesChangeTests.test_bulk"],
        }
        fragment = failure_record_fragment(
            "PlanStatus.FAILED",
            goal_verdict="FAIL",
            goal_detail="plan failed; failed nodes: ['node-2']",
            score=score,
        )
        self.assertEqual(fragment["failure_classification"], "test-failure")

    def test_failed_with_no_evidence_is_plan_failed_not_null(self):
        fragment = failure_record_fragment("PlanStatus.FAILED", score=PASSING_SCORE)
        self.assertEqual(fragment["failure_classification"], "plan-failed")
        self.assertTrue(fragment["classification_notes"])

    def test_completed_run_keeps_null_fields(self):
        record = run_record(
            "PlanStatus.COMPLETED",
            PASSING_SCORE,
            goal_verdict="PASS",
            goal_detail="all contract clauses verified",
            decision_history=[
                {"version": 1, "decision": "continue", "reason": "all nodes succeeded"}
            ],
        )
        self.assertIsNone(record["failure_classification"])
        self.assertIsNone(record["classification_notes"])

    def test_blocked_beats_timeout_text_in_decision_history(self):
        # Verbatim shape (i) from the 0342cd9 run-scoped batch
        # (diagnosis 2026-12-18, run 1): branches closed blocked,
        # but decision_history still carries the stale timeout
        # escalation-conversion text, and the score is 16/17 with
        # 1 error test. Today: timeout_retries_exhausted.
        score = {
            "total": 17, "passed": 16,
            "failed_tests": [],
            "error_tests": ["test_notes.NotesChangeTests.test_bulk"],
        }
        fragment = failure_record_fragment(
            "PlanStatus.FAILED",
            goal_verdict="FAIL",
            escalation=(
                "escalated: multiple branches failed: node-1 "
                "(blocked: re-planner failed: Localized recovery "
                "blocked: the rejection (clause_coverage, "
                "verify_command) returned after its policy switch "
                "(the A/B oscillation completed again after its "
                "policy switch; the joint repair did not break "
                "the cycle)"
            ),
            decision_history=[
                {
                    "version": 1,
                    "decision": "replan",
                    "reason": "escalation converted to re-plan: "
                    "timed-out nodes exhausted their retries "
                    "\u2014 re-plan budget remains",
                    "failure_class": "",
                }
            ],
            score=score,
        )
        self.assertEqual(fragment["failure_classification"], "blocked")

    def test_blocked_without_timeout_text_is_blocked_not_plan_failed(self):
        # Verbatim shape (ii) from the same batch (run 4):
        # blocked branches, no timeout text, 17/17, verdict FAIL.
        # Today: plan-failed.
        fragment = failure_record_fragment(
            "PlanStatus.FAILED",
            goal_verdict="FAIL",
            escalation=(
                "escalated: multiple branches failed: node-5 "
                "(blocked: re-planner failed: Localized recovery "
                "blocked: the rejection (clause_coverage) "
                "returned after its policy switch); node-6 "
                "(blocked: re-planner failed: Localized recovery "
                "blocked: this run already reached a blocked "
                "decision for the oscillating rejection route "
                "(run-scoped ledger); the same repair is not "
                "asked again in this run.)"
            ),
            decision_history=[
                {
                    "version": 1,
                    "decision": "escalate",
                    "reason": "multiple branches failed",
                }
            ],
            score=PASSING_SCORE,
        )
        self.assertEqual(fragment["failure_classification"], "blocked")

    def test_timeout_beats_later_stall_and_budget_classes(self):
        fragment = failure_record_fragment(
            "PlanStatus.FAILED",
            goal_verdict="INCONCLUSIVE",
            escalation="no criterion has newly passed across 2 re-plans; stalled",
            decision_history=RUN5_DECISION_HISTORY,
            score=PASSING_SCORE,
        )
        self.assertEqual(fragment["failure_classification"], "timeout_retries_exhausted")


if __name__ == "__main__":
    unittest.main()
