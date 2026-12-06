"""BACKLOG #96: PlanStatus over-promotion fix (r2-03 at a5adc2f).

The diagnosed shape: a plan whose only behavioural verification
node timed out twice and was dropped from the re-plan still
reached COMPLETED via presence-only clause checks (file_exists
probes) + the #90 cumulative promotion; the post-hoc exam score
(1/7) was computed after run_loop returned and never reconciled;
failure_visibility returned None/None for COMPLETED by design.

Fix A (record layer): COMPLETED + failed/errored external score
classifies test-failure with notes naming the evidence.
Fix C (report layer): label_flag_for_record flags that shape
MISLABELLED.
Fix B (minimal): presence-only criteria cannot verify a clause,
static probes alone cannot verify a clause with no verification
node, and a behavioural node that timed out with no later
successful behavioural check caps the goal verdict at
INCONCLUSIVE (which #90 reconciles to FAILED, never COMPLETED).
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from freetalon.orchestrator.contract_clauses import clause_states
from freetalon.orchestrator.loop import LoopRunner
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
    failure_record_fragment,
    label_flag_for_record,
)

R203_SCORE = {
    "total": 7,
    "passed": 1,
    "failed_tests": [],
    "error_tests": [
        "test_store.TinyUrlStoreTests.test_create",
        "test_store.TinyUrlStoreTests.test_resolve",
    ],
}
CLEAN_SCORE = {"total": 7, "passed": 7, "failed_tests": [], "error_tests": []}

CLAUSES = [{"id": "C01-alpha", "heading": "Alpha"}]


def _node(node_id, clauses_inputs, criteria, status=PlanStatus.COMPLETED,
          verdict="PASS", command=None):
    inputs = {"clauses": clauses_inputs}
    if command:
        inputs["command"] = command
    node = PlanNode(
        id=node_id, objective=f"Node {node_id}", assigned_claw="bash",
        inputs=inputs, criteria=criteria,
    )
    node.status = status
    node.measurement = {"verdict": verdict}
    return node


class FixARecordVisibilityTests(unittest.TestCase):
    def test_completed_with_errored_tests_is_test_failure(self):
        fragment = failure_record_fragment(
            "PlanStatus.COMPLETED", goal_verdict="PASS", score=R203_SCORE
        )
        self.assertEqual(fragment["failure_classification"], "test-failure")
        self.assertIn("0 failed, 2 errored", fragment["classification_notes"])
        self.assertIn("test_create", fragment["classification_notes"])

    def test_completed_with_clean_score_keeps_null(self):
        fragment = failure_record_fragment(
            "PlanStatus.COMPLETED", goal_verdict="PASS", score=CLEAN_SCORE
        )
        self.assertIsNone(fragment["failure_classification"])
        self.assertIsNone(fragment["classification_notes"])

    def test_completed_without_score_keeps_null(self):
        fragment = failure_record_fragment("PlanStatus.COMPLETED")
        self.assertIsNone(fragment["failure_classification"])


class FixCLabelFlagTests(unittest.TestCase):
    def test_completed_subfull_is_mislabelled(self):
        self.assertEqual(
            label_flag_for_record("PlanStatus.COMPLETED", R203_SCORE),
            "MISLABELLED",
        )

    def test_completed_subfull_by_counts_is_mislabelled(self):
        score = {"total": 9, "passed": 8, "failed_tests": [], "error_tests": []}
        self.assertEqual(
            label_flag_for_record("PlanStatus.COMPLETED", score), "MISLABELLED"
        )

    def test_completed_full_is_unflagged(self):
        self.assertIsNone(label_flag_for_record("PlanStatus.COMPLETED", CLEAN_SCORE))

    def test_failed_subfull_is_not_a_mislabel(self):
        self.assertIsNone(label_flag_for_record("PlanStatus.FAILED", R203_SCORE))


class FixBClauseStrengthTests(unittest.TestCase):
    def test_presence_only_verify_node_cannot_verify(self):
        nodes = [
            _node("node-1", {"implements": ["C01-alpha"]},
                  [{"type": "exit_code", "equals": 0}]),
            _node("node-6", {"verifies": ["C01-alpha"]},
                  [{"type": "file_exists", "path": "tests/test_store.py"}]),
        ]
        states = clause_states(CLAUSES, nodes, [])
        self.assertEqual(states["C01-alpha"]["state"], "unverified")

    def test_execution_verify_node_verifies(self):
        nodes = [
            _node("node-1", {"implements": ["C01-alpha"]},
                  [{"type": "exit_code", "equals": 0}]),
            _node("node-7", {"verifies": ["C01-alpha"]},
                  [{"type": "exit_code", "equals": 0}],
                  command="./.venv/bin/python -m unittest"),
        ]
        states = clause_states(CLAUSES, nodes, [])
        self.assertEqual(states["C01-alpha"]["state"], "verified")

    def test_declared_files_probe_still_verifies_definitional_clause(self):
        # Boundary of minimal B: a clause whose entire content IS
        # a declared file (the C10-entry family) is verified by
        # the loop's own declared_files probe -- the probe is the
        # clause's definition, not hollow evidence. Classifying
        # definitional vs hollow static probes per clause content
        # is the remaining full-B work (see the #96 report).
        probes = [{"clause_id": "C01-alpha", "probe": "declared_files",
                   "ok": True, "detail": "all declared files present"}]
        states = clause_states(CLAUSES, [], probes)
        self.assertEqual(states["C01-alpha"]["state"], "verified")


class FixBTimeoutGateTests(unittest.TestCase):
    def _runner(self, tmp):
        store = ExecutionPlanStateStore(db_path=Path(tmp) / "state.db")
        registry = ToolRegistry(strict=True)
        register_default_claws(registry)
        return LoopRunner(store, registry, run_store=RunStore(Path(tmp) / "runs"))

    def _plan(self):
        node = PlanNode(
            id="node-1", objective="delta", assigned_claw="bash",
            inputs={"command": "true"},
            criteria=[{"type": "exit_code", "equals": 0}],
        )
        node.status = PlanStatus.COMPLETED
        plan = ExecutionPlan(
            plan_id="plan-96", intent=TaskIntent(goal="test"), nodes=[node]
        )
        plan.status = PlanStatus.COMPLETED
        return plan

    def test_unresolved_behavioural_timeout_blocks_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = self._runner(tmp)
            verdict, detail = runner._evaluate_goal(
                GoalContract(objective="demo"), self._plan(), [], 1.0, None,
                unresolved_behavioural_timeouts=["node-7"],
            )
            self.assertEqual(verdict, "INCONCLUSIVE")
            self.assertIn("node-7", detail)

    def test_no_unresolved_timeout_keeps_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = self._runner(tmp)
            verdict, _detail = runner._evaluate_goal(
                GoalContract(objective="demo"), self._plan(), [], 1.0, None,
                unresolved_behavioural_timeouts=[],
            )
            self.assertEqual(verdict, "PASS")


if __name__ == "__main__":
    unittest.main()
