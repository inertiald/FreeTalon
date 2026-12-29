"""QUEUE W slice W2 (2026-12-29): the run-wide replan cap.

Grounding: verdict-layer-fix-2026-12-27.md (the c9ae8b7 landing
record) named, as a follow-up not absorbed by that slice:

    "Run-wide replan budget cap across branches (per-branch cap
    still multiplies by branch count for in-scope failures)."

and agy's named gap in the same record: "run-wide replan cap
across branches". The shipped #167 reading makes max_replans a
PER-BRANCH budget: three timed-out branches burned 9 re-plans
against a per-branch cap of 3 (h3-t1 draw 1, verdict-layer-fix
section 2). These tests pin the run-wide reading on top:

- one shared, non-resetting run-wide budget bounds the TOTAL
  re-plans a run may spend across all branches;
- by default the run-wide cap reads as max_replans (the field's
  own documented meaning, "Max re-plans per run"); an explicit
  max_replans_run_wide overrides it;
- exhaustion is the existing named deterministic outcome —
  ESCALATE with failure_class "replan_budget_spent" — decided by
  the judge with no model call at the boundary;
- the per-branch cap and the c9ae8b7 verdict semantics are
  unchanged where the run-wide budget still holds units.
"""

import tempfile
import unittest
from pathlib import Path

from freetalon.orchestrator.judge import Decision, Judge
from freetalon.orchestrator.loop import LoopRunner
from freetalon.orchestrator.memory import ExperimentStore
from freetalon.orchestrator.models import (
    ExecutionPlan,
    PlanNode,
    PlanStatus,
    RunBudget,
    TaskIntent,
)
from freetalon.orchestrator.run_store import RunStore
from freetalon.orchestrator.state_store import ExecutionPlanStateStore
from freetalon.orchestrator.tool_registry import ToolRegistry, register_default_claws


def _plan(plan_id, nodes):
    return ExecutionPlan(
        plan_id=plan_id,
        intent=TaskIntent(goal="test goal"),
        nodes=nodes,
        metadata={},
    )


def _bash_node(node_id, command):
    return PlanNode(
        id=node_id,
        objective=f"run {command}",
        assigned_claw="bash",
        inputs={"command": command},
        criteria=[{"type": "exit_code", "equals": 0}],
        hypothesis="the command exits zero",
    )


def _failed(node_id):
    node = _bash_node(node_id, "exit 1")
    node.status = PlanStatus.FAILED
    node.error = "boom"
    return node


def _by_branch(outcome):
    return {b.branch_id: b.decision for b in outcome.branches}


class TestRunWideCapReading(unittest.TestCase):
    def test_default_cap_reads_as_max_replans(self):
        judge = Judge(RunBudget(max_replans=3))
        self.assertEqual(judge.run_wide_replan_cap, 3)
        self.assertEqual(judge.run_wide_remaining(), 3)

    def test_explicit_cap_overrides(self):
        judge = Judge(RunBudget(max_replans=3, max_replans_run_wide=5))
        self.assertEqual(judge.run_wide_replan_cap, 5)
        judge = Judge(RunBudget(max_replans=3, max_replans_run_wide=1))
        self.assertEqual(judge.run_wide_replan_cap, 1)


class TestRunWideCapDecideBranches(unittest.TestCase):
    def test_spent_run_wide_budget_closes_a_fresh_branch(self):
        # Three re-plans already spent run-wide (by a sibling);
        # this branch has spent none of its own — the per-branch
        # reading alone would grant it three more.
        judge = Judge(RunBudget(max_replans=3))
        for _ in range(3):
            judge.charge_branch_replan("sibling")
        self.assertEqual(judge.replans_by_branch.get("fresh", 0), 0)
        plan = _plan("plan-rw-spent", [_failed("fresh")])
        outcome = judge.decide_branches(plan, [])
        self.assertIsNone(outcome.run_decision)
        decision = _by_branch(outcome)["fresh"]
        self.assertEqual(decision.decision, Decision.ESCALATE)
        self.assertEqual(decision.failure_class, "replan_budget_spent")
        self.assertIn("run-wide", decision.reason)

    def test_branches_in_one_pass_share_the_cap(self):
        # One run-wide unit remains; three branches fail in the
        # same pass. Exactly one REPLAN may be granted — the cap
        # is checked against grants already made in this pass,
        # not only against charges from earlier passes.
        judge = Judge(RunBudget(max_replans=2))
        judge.charge_branch_replan("earlier")
        plan = _plan(
            "plan-rw-pass",
            [_failed("b1"), _failed("b2"), _failed("b3")],
        )
        outcome = judge.decide_branches(plan, [])
        decisions = _by_branch(outcome)
        replans = [
            key for key, d in decisions.items() if d.decision == Decision.REPLAN
        ]
        escalates = [
            key
            for key, d in decisions.items()
            if d.decision == Decision.ESCALATE
        ]
        self.assertEqual(replans, ["b1"])
        self.assertEqual(sorted(escalates), ["b2", "b3"])
        for key in escalates:
            self.assertEqual(
                decisions[key].failure_class, "replan_budget_spent"
            )
            self.assertIn("run-wide", decisions[key].reason)

    def test_per_branch_cap_still_binds_with_its_own_reason(self):
        # The per-branch reading is untouched where it binds
        # first: the historical reason string stands.
        judge = Judge(RunBudget(max_replans=3))
        judge.replans_by_branch["f1"] = 3
        plan = _plan("plan-rw-branch-first", [_failed("f1"), _failed("f2")])
        outcome = judge.decide_branches(plan, [])
        decisions = _by_branch(outcome)
        self.assertEqual(decisions["f1"].decision, Decision.ESCALATE)
        self.assertEqual(
            decisions["f1"].reason, "re-plan budget spent (3 re-plans)"
        )
        self.assertEqual(decisions["f2"].decision, Decision.REPLAN)

    def test_branch_remaining_is_the_min_of_both_budgets(self):
        judge = Judge(RunBudget(max_replans=3))
        judge.charge_branch_replan("svc")
        judge.charge_branch_replan("svc")
        # svc: per-branch remaining 1, run-wide remaining 1.
        self.assertEqual(judge.branch_remaining("svc"), 1)
        # A fresh branch's per-branch remaining is 3, but the
        # run-wide budget holds only 1 — that is what it can spend.
        self.assertEqual(judge.branch_remaining("fresh"), 1)
        self.assertEqual(judge.run_wide_remaining(), 1)

    def test_snapshot_round_trip_keeps_run_wide_accounting(self):
        judge = Judge(RunBudget(max_replans=3))
        judge.charge_branch_replan("svc")
        judge.charge_branch_replan("svc")
        restored = Judge.from_snapshot(
            RunBudget(max_replans=3), judge.snapshot_state()
        )
        self.assertEqual(restored.replans_used, 2)
        self.assertEqual(restored.run_wide_remaining(), 1)
        self.assertEqual(restored.branch_remaining("fresh"), 1)


class TestRunWideCapWholePlanDecide(unittest.TestCase):
    def test_decide_honours_explicit_run_wide_cap(self):
        judge = Judge(RunBudget(max_replans=3, max_replans_run_wide=1))
        judge.replans_used = 1
        plan = _plan("plan-rw-decide", [_failed("solo")])
        decision = judge.decide(plan, [])
        self.assertEqual(decision.decision, Decision.ESCALATE)
        self.assertEqual(decision.failure_class, "replan_budget_spent")


class TestRunWideCapRebrief(unittest.TestCase):
    """The re-brief path (_replan_with_rebrief) spends judge units
    to re-ask a failed re-planner. A branch-stamped brief must stop
    at the run-wide cap too: no further model call once the run's
    total is spent, even while the branch's own ledger holds units."""

    def _runner(self, tmp):
        root = Path(tmp)
        store = ExecutionPlanStateStore(root / "state.db")
        registry = ToolRegistry(strict=True)
        register_default_claws(registry)
        return LoopRunner(
            store,
            registry,
            run_store=RunStore(root / "runs"),
            memory_store=ExperimentStore(root / "memory.db"),
        )

    def test_rebrief_stops_at_run_wide_cap(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = self._runner(tmp)
            judge = Judge(
                RunBudget(max_replans=3, max_replans_run_wide=1)
            )
            judge.charge_branch_replan("sibling")  # run-wide unit spent
            calls = []

            def failing_replan(brief):
                calls.append(brief)
                raise RuntimeError("boom")

            nodes, escalation = runner._replan_with_rebrief(
                failing_replan,
                {"branch_id": "fresh"},
                judge,
                run_id="run-rw",
                plan_id="plan-rw",
                version=1,
                progressed=False,
            )
            self.assertIsNone(nodes)
            self.assertEqual(escalation, "re-planner failed: boom")
            # Exactly the one call that failed: no re-brief re-ask
            # was bought with a sibling-exhausted run-wide budget.
            self.assertEqual(len(calls), 1)
            self.assertEqual(judge.replans_by_branch.get("fresh", 0), 0)


if __name__ == "__main__":
    unittest.main()
