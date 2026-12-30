"""QUEUE W W2 second sub-slice (2026-12-29): blocked-ledger blast radius.

Verdict-layer follow-up (verdict-layer-fix-2026-12-27.md, mechanism
3 / stall shape): the run-scoped localized-recovery blocked ledger
closed the branch containing three PASS work nodes; clause
accounting 0/4, probes 13/13, score 17/17. The c9ae8b7 verdict
layer stopped that closure from stamping FAIL, but the closure
itself still happened -- the follow-up names the remaining work:
"prevent closure of passed branches, not only verdict-side
handling after closure."

The shape: a sibling branch's recovery route blocks; the
run-scoped ledger (planner RunStagnationBudget.recovery_blocked)
then raises LocalizedRecoveryBlockedError at the head of EVERY
later planning call in the run, whatever branch it serves. When
that call is the re-plan for a branch whose work nodes all
COMPLETED -- e.g. the contract-probe re-plan, charged to the
branch serving a failing clause while its nodes stand green --
the loop closed THAT branch with failure_class "blocked": a
branch with no blocked node of its own was closed by a block
that belonged to another scope.

Law pinned here: a blocked closure applies only to the
actually-blocked scope. A branch whose work nodes all stand
COMPLETED is not closed by the blocked ledger; a branch carrying
a genuinely failed (blocked) node still closes, exactly as
before. Verdict law is untouched: FAIL/PARTIAL still require
failed-clause evidence (the probe-failing run below still reads
FAIL on its clause evidence, never on the blocked closure).
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import freetalon.orchestrator.loop as loop_module
from freetalon.orchestrator.localized_recovery import (
    LocalizedRecoveryBlockedError,
)
from freetalon.orchestrator.loop import LoopRunner
from freetalon.orchestrator.models import (
    ExecutionPlan,
    GoalContract,
    PlanNode,
    PlanStatus,
    RunBudget,
    TaskIntent,
)
from freetalon.orchestrator.run_store import RunStore
from freetalon.orchestrator.state_store import ExecutionPlanStateStore
from freetalon.orchestrator.tool_registry import ToolRegistry, register_default_claws


def _make_runner(tmpdir: str):
    store = ExecutionPlanStateStore(db_path=Path(tmpdir) / "state.db")
    registry = ToolRegistry(strict=True)
    register_default_claws(registry)
    run_store = RunStore(Path(tmpdir) / "runs")
    return LoopRunner(store, registry, run_store=run_store), store


def _passing_node(node_id: str, depends_on=None, clauses=None):
    inputs = {"command": "true"}
    if clauses:
        inputs["clauses"] = clauses
    return PlanNode(
        id=node_id,
        objective=f"work {node_id}",
        assigned_claw="bash",
        inputs=inputs,
        criteria=[{"type": "exit_code", "equals": 0}],
        hypothesis=f"{node_id} exits zero",
        depends_on=depends_on or [],
    )


def _run_state(runner, result):
    run_dir = runner._run_store.run_dir(result.run_id)
    return json.loads((run_dir / "run_state.json").read_text())


class BlockedClosureScopeUnitTests(unittest.TestCase):
    """The scope predicate itself, over hand-built plans."""

    def _plan(self, nodes):
        return ExecutionPlan(
            plan_id="plan-scope",
            intent=TaskIntent(goal="test"),
            nodes=nodes,
        )

    def test_all_completed_branch_is_outside_blocked_scope(self):
        nodes = [_passing_node("w1"), _passing_node("w2", ["w1"]),
                 _passing_node("w3", ["w2"])]
        for node in nodes:
            node.status = PlanStatus.COMPLETED
        plan = self._plan(nodes)
        self.assertFalse(
            loop_module._blocked_closure_applies(plan, "w1")
        )

    def test_branch_with_failed_node_is_inside_blocked_scope(self):
        nodes = [_passing_node("w1"), _passing_node("w2", ["w1"])]
        nodes[0].status = PlanStatus.COMPLETED
        nodes[1].status = PlanStatus.FAILED
        plan = self._plan(nodes)
        self.assertTrue(
            loop_module._blocked_closure_applies(plan, "w1")
        )

    def test_sibling_block_does_not_extend_to_passed_branch(self):
        passed = _passing_node("p1")
        passed.status = PlanStatus.COMPLETED
        blocked = _passing_node("b1")
        blocked.status = PlanStatus.FAILED
        plan = self._plan([passed, blocked])
        self.assertFalse(
            loop_module._blocked_closure_applies(plan, "p1")
        )
        self.assertTrue(
            loop_module._blocked_closure_applies(plan, "b1")
        )

    def test_unknown_or_unfinished_branch_still_closes(self):
        node = _passing_node("w1")
        node.status = PlanStatus.READY
        plan = self._plan([node])
        self.assertTrue(
            loop_module._blocked_closure_applies(plan, "w1")
        )
        self.assertTrue(
            loop_module._blocked_closure_applies(plan, "no-such-branch")
        )


class BlockedClosureLoopTests(unittest.TestCase):
    """Full-loop shapes: the stall shape, and its counter-shape."""

    def test_blocked_from_elsewhere_does_not_close_passed_branch(self):
        # Stall shape (mechanism 3): three work nodes PASS; one
        # contract clause's declared-files probe fails, so a
        # re-plan is charged to the passed branch; the re-planner
        # raises the run-scoped blocked error (a sibling route's
        # ledger block reaching this branch's planning call).
        # The branch must NOT close as blocked.
        with tempfile.TemporaryDirectory() as tmp:
            runner, store = _make_runner(tmp)
            clauses = [
                {
                    "id": "C01-alpha",
                    "heading": "Alpha",
                    "declared_files": ["missing-artifact.txt"],
                }
            ]
            nodes = [
                _passing_node(
                    "w1", clauses={"implements": ["C01-alpha"]}
                ),
                _passing_node("w2", ["w1"]),
                _passing_node("w3", ["w2"]),
            ]
            plan = ExecutionPlan(
                plan_id="plan-passed-branch",
                intent=TaskIntent(goal="test"),
                nodes=nodes,
                metadata={
                    "contract_clauses": clauses,
                    "repo_root": tmp,
                },
            )
            store.save(plan)

            def replan_fn(brief):
                raise LocalizedRecoveryBlockedError(
                    "Localized recovery blocked: this run already "
                    "reached a blocked decision for the oscillating "
                    "rejection route (run-scoped ledger)"
                )

            contract = GoalContract(
                objective="passed branch demo",
                budget=RunBudget(max_replans=3),
            )
            result = runner.run_plan(plan, contract, replan_fn=replan_fn)

            # Every work node passed and stays passed.
            self.assertEqual(
                [n.status for n in result.plan.nodes],
                [PlanStatus.COMPLETED] * 3,
            )
            # The run's terminal escalation is the clause-probe
            # failure that actually belongs to this branch, NOT
            # the blocked closure of it.
            self.assertIsNotNone(result.escalation)
            self.assertFalse(
                result.escalation.startswith("blocked:"),
                f"passed branch closed by blocked ledger: {result.escalation}",
            )
            self.assertIn("contract probes failing", result.escalation)
            # The branch record stands completed, with no blocked
            # cause stamped on it.
            state = _run_state(runner, result)
            self.assertEqual(len(state["branches"]), 1)
            branch = state["branches"][0]
            self.assertEqual(branch["state"], "completed")
            self.assertNotEqual(branch["cause"], "blocked")
            # Verdict law untouched: the failed clause is real
            # deterministic evidence, so the verdict still reads
            # FAIL -- on the clause, not on the blocked closure.
            self.assertEqual(result.goal_verdict, "FAIL")

    def test_genuinely_blocked_branch_still_closes(self):
        # Counter-shape: the branch's own node FAILED and its
        # re-plan is the blocked one. Closure applies, with the
        # blocked classification, exactly as before this slice.
        with tempfile.TemporaryDirectory() as tmp:
            runner, store = _make_runner(tmp)
            node = PlanNode(
                id="node-1",
                objective="exit zero",
                assigned_claw="bash",
                inputs={"command": "exit 1"},
                criteria=[{"type": "exit_code", "equals": 0}],
                hypothesis="the command exits zero",
            )
            plan = ExecutionPlan(
                plan_id="plan-blocked-branch",
                intent=TaskIntent(goal="test"),
                nodes=[node],
            )
            store.save(plan)

            def replan_fn(brief):
                raise LocalizedRecoveryBlockedError(
                    "Localized recovery blocked: the rejection "
                    "signature returned after its policy switch"
                )

            contract = GoalContract(
                objective="blocked branch demo",
                budget=RunBudget(max_replans=3),
            )
            result = runner.run_plan(plan, contract, replan_fn=replan_fn)

            self.assertIsNotNone(result.escalation)
            self.assertTrue(
                result.escalation.startswith("blocked:"),
                f"genuinely blocked branch did not close: {result.escalation}",
            )
            state = _run_state(runner, result)
            self.assertEqual(len(state["branches"]), 1)
            branch = state["branches"][0]
            self.assertEqual(branch["state"], "failed")
            self.assertEqual(branch["cause"], "blocked")


if __name__ == "__main__":
    unittest.main()
