"""Verdict layer (2026-12-27): deterministic evidence decides.

Measured shapes from the H3 holdout + Task B at 90b7b34 — trees
the deterministic scorer passed in full (17/17, 22/22) stamped
PlanStatus FAILED by three process mechanisms:

1. escalation over a foreign probe: a clause-id slug suffix
   engaged the notes behavioural probe on a parcel-locker tree;
   the probe failed by construction, marked the clause failed,
   and repair chased a file outside the task for 11 versions.
2. auxiliary timeout: full-suite verification nodes timed out
   at 900s; each timed-out branch burned its own re-plan budget
   (aggregate 9 vs cap 3) and the re-planner died inventing
   test modules, over a 22/22 tree with probes 4/4 green.
3. repair stall / blocked: run-scoped blocked ledger closed
   branches whose work nodes passed; verdict FAIL at 17/17
   with probes 13/13.

The law these tests pin: FAIL/PARTIAL require failed-clause
(deterministic) evidence; process endings cap at INCONCLUSIVE;
INCONCLUSIVE is its own terminal status, never FAILED; a
timeout is no evidence; evidence is keyed to task identity.
Completions, checks, and verdict stay three separate numbers.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from freetalon.orchestrator.contract_clauses import (
    _notes_clause_key,
    clause_states,
)
from freetalon.orchestrator.loop import LoopRunner, _STATUS_FOR_VERDICT
from freetalon.orchestrator.measure import measurement_timed_out_only
from freetalon.orchestrator.models import (
    ExecutionPlan,
    GoalContract,
    PlanNode,
    PlanStatus,
    TaskIntent,
)
from freetalon.orchestrator.run_store import RunStore
from freetalon.orchestrator.state_store import ExecutionPlanStateStore
from freetalon.orchestrator.tool_registry import ToolRegistry, register_default_claws
from freetalon.screening.failure_visibility import (
    PROCESS_TERMINAL_CLASSIFICATIONS,
    label_flag_for_record,
)


def _make_runner(tmpdir: str):
    store = ExecutionPlanStateStore(db_path=Path(tmpdir) / "state.db")
    registry = ToolRegistry(strict=True)
    register_default_claws(registry)
    run_store = RunStore(Path(tmpdir) / "runs")
    return LoopRunner(store, registry, run_store=run_store)


def _plan(nodes, clauses):
    return ExecutionPlan(
        plan_id="plan-verdict",
        intent=TaskIntent(goal="test"),
        nodes=nodes,
        metadata={"contract_clauses": clauses},
    )


CLAUSES = [
    {"id": "C01-alpha", "heading": "Alpha"},
    {"id": "C02-beta", "heading": "Beta"},
]

TIMEOUT_MEASUREMENT = {
    "verdict": "FAIL",
    "results": [
        {
            "criterion": {"type": "exit_code"},
            "passed": True,
            "measured": True,
            "detail": "exit_code == 0",
        },
        {
            "criterion": {"type": "tests_pass"},
            "passed": False,
            "measured": True,
            "detail": "test suite timed out after 900.0s",
            "timed_out": True,
        },
    ],
}

REAL_FAILURE_MEASUREMENT = {
    "verdict": "FAIL",
    "results": [
        {
            "criterion": {"type": "tests_pass"},
            "passed": False,
            "measured": True,
            "detail": "suite failed: FAILED (failures=1)",
        }
    ],
}


class EvidenceIdentityTests(unittest.TestCase):
    def test_slug_suffix_alone_never_engages_notes_probe(self):
        foreign = {
            "id": "C01-1-tags-on-notes",
            "spec": "freetalon/parcellocker/SPEC.md",
        }
        self.assertIsNone(_notes_clause_key(foreign))

    def test_slug_without_identity_never_engages(self):
        self.assertIsNone(_notes_clause_key({"id": "C01-1-tags-on-notes"}))

    def test_notes_spec_engages(self):
        clause = {
            "id": "C01-1-tags-on-notes",
            "spec": "freetalon/notes/CHANGE_REQUEST.md",
        }
        self.assertEqual(_notes_clause_key(clause), "tags")

    def test_declared_notes_files_engage(self):
        clause = {
            "id": "C03-3-bulk-create",
            "declared_files": ["freetalon/notes/store.py"],
        }
        self.assertEqual(_notes_clause_key(clause), "bulk")


class TimeoutIsNoEvidenceTests(unittest.TestCase):
    def _states(self, measurement):
        verify = PlanNode(
            id="node-verify",
            objective="run suite",
            assigned_claw="bash",
            inputs={
                "command": "python -m unittest tests.test_alpha",
                "clauses": {"implements": [], "verifies": ["C01-alpha"]},
            },
            criteria=[{"type": "tests_pass"}],
        )
        verify.status = PlanStatus.FAILED
        verify.measurement = measurement
        probes = [
            {"clause_id": "C01-alpha", "probe": "declared_files", "ok": True}
        ]
        return clause_states(CLAUSES[:1], [verify], probes)

    def test_timed_out_verifier_leaves_clause_unverified_not_failed(self):
        # QUEUE W W2 (2026-12-29) supersedes the state half of
        # this pin: with green probes present, the scoped
        # verification fallback now settles the clause (see
        # tests/test_scoped_verification_fallback_w2.py). The
        # not-failed law is unchanged and is pinned there for the
        # no-probes shape, which still stays unverified.
        states = self._states(TIMEOUT_MEASUREMENT)
        self.assertEqual(states["C01-alpha"]["state"], "verified")
        self.assertNotEqual(states["C01-alpha"]["state"], "failed")

    def test_real_verifier_failure_still_fails_clause(self):
        states = self._states(REAL_FAILURE_MEASUREMENT)
        self.assertEqual(states["C01-alpha"]["state"], "failed")

    def test_measurement_timed_out_only(self):
        self.assertTrue(measurement_timed_out_only(TIMEOUT_MEASUREMENT))
        self.assertFalse(measurement_timed_out_only(REAL_FAILURE_MEASUREMENT))
        self.assertFalse(measurement_timed_out_only(None))
        self.assertFalse(measurement_timed_out_only({"results": []}))


class ProcessEndingVerdictTests(unittest.TestCase):
    def _evaluate(self, plan, escalation):
        with tempfile.TemporaryDirectory() as tmp:
            runner = _make_runner(tmp)
            return runner._evaluate_goal(
                GoalContract(objective="demo"), plan, [], 1.0, escalation
            )

    def test_escalation_no_failed_clause_is_inconclusive_not_fail(self):
        # Shape 2/3: work done, verification never completed,
        # escalation terminal. No clause failed.
        node = PlanNode(
            id="node-1", objective="work", assigned_claw="bash",
            inputs={"command": "true"},
        )
        plan = _plan([node], CLAUSES)
        plan.status = PlanStatus.FAILED
        verdict, _ = self._evaluate(
            plan, "blocked: re-planner failed (repair loop stalled)"
        )
        self.assertEqual(verdict, "INCONCLUSIVE")

    def test_some_verified_rest_unverified_is_inconclusive_not_partial(self):
        # The old ladder returned PARTIAL (hence FAILED) here.
        node = PlanNode(
            id="node-1", objective="work", assigned_claw="bash",
            inputs={"command": "true"},
        )
        plan = _plan([node], CLAUSES)
        plan.status = PlanStatus.FAILED
        with tempfile.TemporaryDirectory() as tmp:
            runner = _make_runner(tmp)
            verdict, _ = runner._evaluate_goal(
                GoalContract(objective="demo"),
                plan,
                [],
                1.0,
                "timed-out nodes exhausted their retries",
                prior_verified_clause_ids={"C01-alpha"},
            )
        self.assertEqual(verdict, "INCONCLUSIVE")

    def test_inconclusive_maps_to_its_own_status_never_failed(self):
        self.assertEqual(
            _STATUS_FOR_VERDICT["INCONCLUSIVE"], PlanStatus.INCONCLUSIVE
        )
        self.assertNotEqual(
            _STATUS_FOR_VERDICT["INCONCLUSIVE"], PlanStatus.FAILED
        )


class SeamAndFlagTests(unittest.TestCase):
    def test_blocked_is_process_terminal(self):
        self.assertIn("blocked", PROCESS_TERMINAL_CLASSIFICATIONS)

    def test_failed_at_full_score_is_mislabelled(self):
        flag = label_flag_for_record(
            "PlanStatus.FAILED", {"passed": 17, "total": 17}
        )
        self.assertEqual(flag, "MISLABELLED")

    def test_inconclusive_at_full_score_is_not_mislabelled(self):
        flag = label_flag_for_record(
            "PlanStatus.INCONCLUSIVE", {"passed": 22, "total": 22}
        )
        self.assertIsNone(flag)

    def test_completed_below_full_still_mislabelled(self):
        flag = label_flag_for_record(
            "PlanStatus.COMPLETED", {"passed": 16, "total": 17}
        )
        self.assertEqual(flag, "MISLABELLED")

    def test_failed_below_full_is_honest(self):
        flag = label_flag_for_record(
            "PlanStatus.FAILED", {"passed": 16, "total": 17}
        )
        self.assertIsNone(flag)


if __name__ == "__main__":
    unittest.main()


class ReviewPinTests(unittest.TestCase):
    """Pins from agy's independent review of 32f3b9b."""

    def test_explicit_timed_out_false_beats_detail_text(self):
        measurement = {
            "results": [
                {
                    "passed": False,
                    "measured": True,
                    "detail": "AssertionError: request timed out",
                    "timed_out": False,
                }
            ]
        }
        self.assertFalse(measurement_timed_out_only(measurement))

    def test_bool_counts_are_not_full_score(self):
        self.assertIsNone(
            label_flag_for_record(
                "PlanStatus.FAILED", {"passed": True, "total": True}
            )
        )

    def test_derive_plan_status_never_completed_over_inconclusive(self):
        from freetalon.orchestrator.executor import _derive_plan_status

        node = PlanNode(
            id="node-1", objective="work", assigned_claw="bash",
            inputs={"command": "true"},
        )
        node.status = PlanStatus.INCONCLUSIVE
        plan = _plan([node], CLAUSES)
        self.assertEqual(
            _derive_plan_status(plan), PlanStatus.INCONCLUSIVE
        )

    def test_blocked_seam_invokes_verification_pass(self):
        from freetalon.screening.failure_visibility import (
            verdict_seam_resolution,
        )

        with tempfile.TemporaryDirectory() as tmp:
            result = verdict_seam_resolution(
                {"passed": 17, "total": 17},
                criteria_verdict="FAIL",
                failure_classification="blocked",
                plan_status="PlanStatus.FAILED",
                shipped_tree_root=tmp,
                verification_pass=lambda root: "PASS",
            )
        self.assertTrue(result["verification_invoked"])
        self.assertEqual(result["verdict"], "COMPLETED")
