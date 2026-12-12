"""BACKLOG #167 step 1: parked branches park, they don't kill the run.

A node waiting on external input (OTP / approval) is PARKED: it
spends no re-plan budget, its dependents are WAITING (not FAILED),
and its independent sibling branches still complete. Verdicts and
budgets are per branch, not whole-plan / run-global, for the
parked case.
"""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path

from freetalon.orchestrator.branches import (
    apply_waiting,
    branch_verdicts,
    build_registry,
    park_node,
)
from freetalon.orchestrator.executor import Executor, _derive_plan_status
from freetalon.orchestrator.judge import Decision, Judge
from freetalon.orchestrator.models import (
    ExecutionPlan,
    PlanNode,
    PlanStatus,
    RunBudget,
    TaskIntent,
)
from freetalon.orchestrator.state_store import ExecutionPlanStateStore
from freetalon.orchestrator.tool_registry import ToolRegistry


def _plan(plan_id: str, nodes: list[PlanNode]) -> ExecutionPlan:
    return ExecutionPlan(
        plan_id=plan_id, intent=TaskIntent(goal="parked branch test"), nodes=nodes
    )


def _two_branch_plan() -> ExecutionPlan:
    """Branch A: a -> a1 (a will park). Branch B: b -> b1 (independent)."""
    return _plan(
        "two-branch",
        [
            PlanNode(id="a", objective="needs OTP", assigned_claw="worker"),
            PlanNode(id="a1", objective="after OTP", depends_on=["a"]),
            PlanNode(id="a2", objective="after a1", depends_on=["a1"]),
            PlanNode(id="b", objective="independent", assigned_claw="worker"),
            PlanNode(id="b1", objective="independent 2", assigned_claw="worker", depends_on=["b"]),
        ],
    )


class TestBranchRegistry(unittest.TestCase):
    def test_registry_draws_the_tree(self) -> None:
        registry = build_registry(_two_branch_plan())
        self.assertEqual(sorted(registry.roots), ["a", "b"])
        self.assertEqual(registry.branch_key("a2"), "a")
        self.assertEqual(registry.branch_key("b1"), "b")
        self.assertEqual(registry.descendants["a"], ["a1", "a2"])
        self.assertEqual(registry.children["b"], ["b1"])

    def test_merge_node_carries_both_roots(self) -> None:
        plan = _plan(
            "merge",
            [
                PlanNode(id="a", objective="x"),
                PlanNode(id="b", objective="y"),
                PlanNode(id="c", objective="merge", depends_on=["a", "b"]),
            ],
        )
        registry = build_registry(plan)
        self.assertEqual(registry.branch_key("c"), "a+b")


class TestParking(unittest.TestCase):
    def test_park_marks_dependents_waiting_not_failed(self) -> None:
        plan = _two_branch_plan()
        changed = park_node(plan, "a", "waiting on OTP from operator")
        by_id = plan.node_map()
        self.assertEqual(by_id["a"].status, PlanStatus.PARKED)
        self.assertEqual(by_id["a1"].status, PlanStatus.WAITING)
        self.assertEqual(by_id["a2"].status, PlanStatus.WAITING)
        for nid in ("a", "a1", "a2"):
            self.assertNotEqual(by_id[nid].status, PlanStatus.FAILED)
            self.assertIsNone(by_id[nid].error)
        self.assertIn("a", changed)
        # Sibling branch untouched.
        self.assertEqual(by_id["b"].status, PlanStatus.DRAFT)
        self.assertEqual(by_id["b1"].status, PlanStatus.DRAFT)
        self.assertIn("OTP", by_id["a1"].park_reason or "")

    def test_apply_waiting_behind_gate_pause(self) -> None:
        plan = _two_branch_plan()
        plan.node_map()["a"].status = PlanStatus.AWAITING_APPROVAL
        changed = apply_waiting(plan)
        self.assertEqual(sorted(changed), ["a1", "a2"])
        self.assertEqual(plan.node_map()["a1"].status, PlanStatus.WAITING)

    def test_branch_verdicts_split_parked_from_completed(self) -> None:
        plan = _two_branch_plan()
        park_node(plan, "a", "waiting on OTP")
        by_id = plan.node_map()
        by_id["b"].status = PlanStatus.COMPLETED
        by_id["b1"].status = PlanStatus.COMPLETED
        verdicts = branch_verdicts(plan)
        self.assertEqual(verdicts["a"]["verdict"], "parked")
        self.assertEqual(verdicts["b"]["verdict"], "completed")
        self.assertEqual(
            verdicts["a"]["by_status"]["waiting"], ["a1", "a2"]
        )


class TestExecutorParkedBranch(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.store = ExecutionPlanStateStore(
            db_path=Path(self.tmpdir.name) / "test.db"
        )

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_siblings_complete_while_branch_parked(self) -> None:
        plan = _two_branch_plan()
        park_node(plan, "a", "waiting on OTP from operator")
        self.store.save(plan)
        registry = ToolRegistry()

        async def worker(inputs: dict) -> dict:
            return {"done": True}

        registry.register("worker", worker)
        result = asyncio.run(
            Executor(store=self.store, registry=registry).run("two-branch")
        )
        by_id = result.node_map()
        # Independent branch ran to completion.
        self.assertEqual(by_id["b"].status, PlanStatus.COMPLETED)
        self.assertEqual(by_id["b1"].status, PlanStatus.COMPLETED)
        # Parked branch: parked + waiting, never failed.
        self.assertEqual(by_id["a"].status, PlanStatus.PARKED)
        self.assertEqual(by_id["a1"].status, PlanStatus.WAITING)
        self.assertEqual(by_id["a2"].status, PlanStatus.WAITING)
        self.assertEqual(result.status, PlanStatus.PARKED)
        self.assertEqual(_derive_plan_status(result), PlanStatus.PARKED)


class TestJudgeParkedCase(unittest.TestCase):
    def test_parked_branch_spends_no_budget_even_when_budget_spent(self) -> None:
        plan = _two_branch_plan()
        park_node(plan, "a", "waiting on OTP from operator")
        by_id = plan.node_map()
        by_id["b"].status = PlanStatus.COMPLETED
        by_id["b1"].status = PlanStatus.COMPLETED
        plan.status = _derive_plan_status(plan)
        judge = Judge(RunBudget(max_replans=1))
        judge.replans_used = 1  # global budget already spent elsewhere
        decision = judge.decide(plan, [])
        # Not an escalation, and the parked case charged nothing.
        self.assertEqual(decision.decision, Decision.CONTINUE)
        self.assertIn("parked", decision.reason)
        self.assertEqual(judge.replans_used, 1)
        self.assertEqual(judge.replans_by_branch, {})

    def test_charge_replan_charges_only_failed_branches(self) -> None:
        plan = _two_branch_plan()
        park_node(plan, "a", "waiting on OTP")
        by_id = plan.node_map()
        by_id["b"].status = PlanStatus.FAILED
        by_id["b"].error = "boom"
        judge = Judge(RunBudget(max_replans=3))
        judge.charge_replan(plan)
        self.assertEqual(judge.replans_used, 1)
        self.assertEqual(judge.replans_by_branch, {"b": 1})
        verdicts = judge.branch_verdicts(plan)
        self.assertEqual(verdicts["a"]["verdict"], "parked")
        self.assertEqual(verdicts["a"]["replans_charged"], 0)
        self.assertEqual(verdicts["b"]["replans_charged"], 1)


if __name__ == "__main__":
    unittest.main()
