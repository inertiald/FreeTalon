"""BACKLOG #167 (per-branch decide + SKIPPED sweep): the decision
half of the blocked-branch design that steps 1–5 left landed-in-part.

Step 2 made the re-plan CHARGE per-branch, but Judge.decide stayed
one whole-plan decision: the run-wide counter's ESCALATE killed the
run for every branch, and a branch's un-run dependents stranded in
DRAFT. The §6 replay of the 39 historical budget-spent runs showed
all 39 still dying identically under that code, 15 of them early —
their failing branches never spent their own 3 re-plans (charges
pooled across branches as the planner's redraws alternated the
failing node between chain and merge shapes). These tests pin:

(a) a two-branch run where one branch burns its own budget: it
    closes FAILED with cause replan_budget_spent scoped to itself,
    the sibling completes untouched, and the run ends PARTIAL;
(b) charge attribution under delta redraws that alternate the
    failing node's branch shape (merge <-> chain) with no
    responds_to anywhere: every charge lands on the one branch the
    versions were produced for, via version provenance;
(c) dependents of a closed branch are SKIPPED with the closing
    ancestor and cause recorded — in the plan and in the branch
    records — and no record is left "running";
(d) a single-branch run behaves exactly as before: three re-plans,
    then the whole-run escalation with the historical string;
(e) judge-level: decide_branches scopes its ladder per branch
    (budget, environment, timeout-retry), and the per-branch stall
    counter is isolated per branch.
"""

import tempfile
import unittest
from pathlib import Path

from freetalon.orchestrator.branches import apply_skipped, branch_verdicts
from freetalon.orchestrator.contract_clauses import CLAUSES_METADATA_KEY
from freetalon.orchestrator.judge import Decision, Judge, ProgressTracker
from freetalon.orchestrator.loop import LoopRunner
from freetalon.orchestrator.memory import ExperimentStore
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

_CLAUSE_A = {
    "id": "CA-branch-a",
    "heading": "Branch A work",
    "text": "## Branch A work\nThe A work lands.",
    "declared_files": [],
    "method_surface": False,
}
_CLAUSE_B = {
    "id": "CB-branch-b",
    "heading": "Branch B work",
    "text": "## Branch B work\nThe B work lands.",
    "declared_files": [],
    "method_surface": False,
}


def _make_runner(tmp):
    root = Path(tmp)
    store = ExecutionPlanStateStore(root / "state.db")
    registry = ToolRegistry(strict=True)
    register_default_claws(registry)
    run_store = RunStore(root / "runs")
    memory = ExperimentStore(root / "memory.db")
    runner = LoopRunner(
        store, registry, run_store=run_store, memory_store=memory
    )
    return runner, store, run_store


def _plan(plan_id, nodes, metadata=None):
    return ExecutionPlan(
        plan_id=plan_id,
        intent=TaskIntent(goal="test goal"),
        nodes=nodes,
        metadata=metadata or {},
    )


def _bash_node(node_id, command, **kwargs):
    inputs = dict(kwargs.pop("inputs", None) or {"command": command})
    return PlanNode(
        id=node_id,
        objective=f"run {command}",
        assigned_claw="bash",
        inputs=inputs,
        criteria=[{"type": "exit_code", "equals": 0}],
        hypothesis="the command exits zero",
        **kwargs,
    )


def _branch(state, branch_id):
    for record in state["branches"]:
        if record["branch_id"] == branch_id:
            return record
    raise AssertionError(f"no branch record for {branch_id!r}")


class TestTwoBranchBudgetBurn(unittest.TestCase):
    """(a) One branch burns its own budget; the sibling is untouched."""

    def test_branch_closes_scoped_sibling_completes_run_partial(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner, store, run_store = _make_runner(tmp)
            plan = _plan(
                "plan-two-branch",
                [
                    _bash_node(
                        "a-work",
                        "exit 1",
                        inputs={
                            "command": "exit 1",
                            "clauses": {
                                "implements": ["CA-branch-a"],
                                "verifies": ["CA-branch-a"],
                            },
                        },
                    ),
                    _bash_node(
                        "b-work",
                        "true",
                        inputs={
                            "command": "true",
                            "clauses": {
                                "implements": ["CB-branch-b"],
                                "verifies": ["CB-branch-b"],
                            },
                        },
                    ),
                ],
                metadata={
                    CLAUSES_METADATA_KEY: [dict(_CLAUSE_A), dict(_CLAUSE_B)]
                },
            )
            store.save(plan)
            briefs = []

            def replan(brief):
                briefs.append(brief)
                # A fresh command each time: the delta validator
                # rejects a byte-identical repeat of the failed
                # approach (the M2 repeat rule), as it should. The
                # node carries a second criterion that passes with a
                # fresh signature per version — the branch keeps
                # making progress, so the budget, not the stall
                # rule, is what ends it.
                code = len(briefs) + 1
                # The command writes an implementation file before
                # failing: a delta declaring "implements" must write
                # a non-test file (#155's declared-implements rule).
                command = f"printf impl > a_impl_{code}.py; exit {code}"
                node = _bash_node(
                    "a-again",
                    command,
                    inputs={
                        "command": command,
                        "clauses": {
                            "implements": ["CA-branch-a"],
                            "verifies": ["CA-branch-a"],
                        },
                    },
                )
                node.criteria = [
                    {"type": "exit_code", "equals": 0},
                    {"type": "exit_code", "equals": code},
                ]
                return [node]

            contract = GoalContract(
                objective="test goal", budget=RunBudget(max_replans=3)
            )
            result = runner.run_plan(plan, contract, replan_fn=replan)

            # The run ends PARTIAL, not INCONCLUSIVE-dead: branch B's
            # clause verified, branch A's stands unverified.
            self.assertEqual(result.goal_verdict, "PARTIAL")
            self.assertEqual(
                result.escalation, "re-plan budget spent (3 re-plans)"
            )
            # Exactly three re-plans were produced, all for branch A,
            # each brief stamped with A's branch id and scoped to
            # A's failed node only.
            self.assertEqual(len(briefs), 3)
            for brief in briefs:
                self.assertEqual(brief["branch_id"], "a-work")
                self.assertEqual(
                    [n["id"] for n in brief["failed_nodes"]], ["a-work"]
                    if brief is briefs[0]
                    else ["node-1"],
                )
            state = run_store.read_run_state(result.run_id)
            self.assertIsNotNone(state)
            a_rec = _branch(state, "a-work")
            self.assertEqual(a_rec["state"], "failed")
            self.assertEqual(a_rec["cause"], "replan_budget_spent")
            self.assertEqual(a_rec["replans_used"], 3)
            b_rec = _branch(state, "b-work")
            self.assertEqual(b_rec["state"], "completed")
            self.assertEqual(b_rec["replans_used"], 0)
            self.assertEqual(
                state["judge"]["replans_by_branch"], {"a-work": 3}
            )
            # The operator message separates the two branches.
            message = result.operator_message or ""
            self.assertIn("## Built and verified", message)
            self.assertIn("`b-work`", message)
            self.assertIn("## Failed", message)
            self.assertIn("`a-work`", message)


class TestAttributionUnderRedraws(unittest.TestCase):
    """(b) Alternating delta shapes, no responds_to: provenance keys."""

    def test_charges_follow_the_branch_not_the_redrawn_shape(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner, store, run_store = _make_runner(tmp)
            plan = _plan(
                "plan-redraw",
                [_bash_node("svc", "exit 1")],
            )
            store.save(plan)
            calls = []

            def replan(brief):
                calls.append(brief)
                # Vary the failing command per call (the M2 repeat
                # rule rejects a byte-identical failed approach).
                command = f"exit {len(calls) + 1}"
                if len(calls) % 2 == 1:
                    # Merge shape: two roots — the registry key of a
                    # failure here would be the joined root key.
                    return [
                        _bash_node("m-a", command),
                        _bash_node("m-b", "true"),
                    ]
                # Chain shape: one root, one dependent.
                return [
                    _bash_node("c-a", command),
                    _bash_node("c-b", "true", depends_on=["c-a"]),
                ]

            contract = GoalContract(
                objective="test goal", budget=RunBudget(max_replans=3)
            )
            result = runner.run_plan(plan, contract, replan_fn=replan)

            self.assertEqual(len(calls), 3)
            self.assertEqual(result.goal_verdict, "FAIL")
            self.assertEqual(
                result.escalation, "re-plan budget spent (3 re-plans)"
            )
            state = run_store.read_run_state(result.run_id)
            self.assertIsNotNone(state)
            # Every charge landed on the one branch — none leaked to
            # a redrawn shape's registry key.
            self.assertEqual(state["judge"]["replans_by_branch"], {"svc": 3})
            self.assertEqual(state["judge"]["replans_used"], 3)
            # One branch record spans all four versions.
            self.assertEqual(len(state["branches"]), 1)
            record = state["branches"][0]
            self.assertEqual(record["branch_id"], "svc")
            self.assertEqual(
                {v for v, _ in record["members"]}, {1, 2, 3, 4}
            )
            self.assertEqual(record["state"], "failed")
            self.assertEqual(record["cause"], "replan_budget_spent")


class TestSkippedSweep(unittest.TestCase):
    """(c) A closed branch's dependents are SKIPPED, none stranded."""

    def test_dependents_skipped_with_reason_none_left_running(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner, store, run_store = _make_runner(tmp)
            plan = _plan(
                "plan-sweep",
                [
                    _bash_node("a1", "exit 1"),
                    _bash_node("a2", "true", depends_on=["a1"]),
                    _bash_node("b1", "true"),
                    _bash_node("m", "true", depends_on=["a1", "b1"]),
                ],
            )
            store.save(plan)
            contract = GoalContract(
                objective="test goal", budget=RunBudget(max_replans=0)
            )
            result = runner.run_plan(plan, contract)

            nodes = {n.id: n for n in result.plan.nodes}
            self.assertEqual(nodes["a1"].status, PlanStatus.FAILED)
            self.assertEqual(nodes["b1"].status, PlanStatus.COMPLETED)
            for stranded in ("a2", "m"):
                self.assertEqual(nodes[stranded].status, PlanStatus.SKIPPED)
                self.assertIn("a1", nodes[stranded].error or "")
                self.assertIn(
                    "replan_budget_spent", nodes[stranded].error or ""
                )
            state = run_store.read_run_state(result.run_id)
            self.assertIsNotNone(state)
            states = {r["branch_id"]: r["state"] for r in state["branches"]}
            self.assertNotIn("running", states.values())
            self.assertNotIn("waiting", states.values())
            self.assertEqual(states["a1"], "failed")
            self.assertEqual(states["b1"], "completed")
            # The merge node forms its own branch record (both roots
            # are its ancestors); the sweep verdict reads skipped.
            self.assertEqual(states["a1+b1"], "skipped")
            message = result.operator_message or ""
            self.assertIn("## Closed without running", message)
            self.assertIn("`a1+b1`", message)
            self.assertIn("was skipped", message)

    def test_apply_skipped_is_transitive_and_idempotent(self):
        plan = _plan(
            "plan-unit-sweep",
            [
                _bash_node("a", "exit 1"),
                _bash_node("b", "true", depends_on=["a"]),
                _bash_node("c", "true", depends_on=["b"]),
                _bash_node("d", "true", depends_on=["b"]),
                _bash_node("e", "true"),
            ],
        )
        plan.node_map()["a"].status = PlanStatus.FAILED
        changed = apply_skipped(plan, {"a": "replan_budget_spent: spent"})
        self.assertEqual(sorted(changed), ["b", "c", "d"])
        nodes = plan.node_map()
        for node_id in ("b", "c", "d"):
            self.assertEqual(nodes[node_id].status, PlanStatus.SKIPPED)
            # The reason names the ROOT closing ancestor, not the
            # intermediate skipped node.
            self.assertIn("ancestor a closed", nodes[node_id].error or "")
            self.assertIn("replan_budget_spent", nodes[node_id].error or "")
        self.assertEqual(nodes["e"].status, PlanStatus.DRAFT)
        self.assertEqual(apply_skipped(plan, {"a": "x"}), [])
        verdicts = branch_verdicts(plan)
        self.assertEqual(verdicts["a"]["verdict"], "failed")
        self.assertEqual(verdicts["e"]["verdict"], "running")


class TestSingleBranchUnchanged(unittest.TestCase):
    """(d) The historical shape: one branch, its own budget, same end."""

    def test_single_branch_dies_as_before(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner, store, run_store = _make_runner(tmp)
            plan = _plan("plan-solo", [_bash_node("solo", "exit 1")])
            store.save(plan)
            calls = []

            def replan(brief):
                calls.append(brief)
                # As in the two-branch test: fresh approach per
                # version (M2 repeat rule) and a second criterion
                # passing with a fresh signature, so the stall rule
                # never fires and the budget alone ends the run —
                # the historical budget-spent shape.
                code = len(calls) + 1
                node = _bash_node("solo-again", f"exit {code}")
                node.criteria = [
                    {"type": "exit_code", "equals": 0},
                    {"type": "exit_code", "equals": code},
                ]
                return [node]

            contract = GoalContract(
                objective="test goal", budget=RunBudget(max_replans=3)
            )
            result = runner.run_plan(plan, contract, replan_fn=replan)

            self.assertEqual(len(calls), 3)
            self.assertEqual(result.goal_verdict, "FAIL")
            self.assertEqual(
                result.escalation, "re-plan budget spent (3 re-plans)"
            )
            state = run_store.read_run_state(result.run_id)
            self.assertIsNotNone(state)
            self.assertEqual(state["judge"]["replans_used"], 3)
            self.assertEqual(
                state["judge"]["replans_by_branch"], {"solo": 3}
            )
            history = state["loop"]["decision_history"]
            self.assertEqual(
                [entry["decision"] for entry in history],
                ["replan", "replan", "replan", "escalate"],
            )
            self.assertEqual(
                history[-1]["failure_class"], "replan_budget_spent"
            )
            self.assertEqual(history[-1]["branch_ids"], ["solo"])
            self.assertEqual(history[-1]["branch_id"], "solo")


class TestDecideBranches(unittest.TestCase):
    """(e) The per-branch ladder, scoped."""

    def _failed_node(self, node_id, error="boom", **kwargs):
        node = _bash_node(node_id, kwargs.pop("command", "exit 1"), **kwargs)
        node.status = PlanStatus.FAILED
        node.error = error
        return node

    def test_spent_branch_closes_sibling_replans(self):
        judge = Judge(RunBudget(max_replans=3))
        judge.replans_by_branch["f1"] = 3
        plan = _plan(
            "plan-judge",
            [self._failed_node("f1"), self._failed_node("f2")],
        )
        outcome = judge.decide_branches(plan, [])
        self.assertIsNone(outcome.run_decision)
        by_branch = {b.branch_id: b.decision for b in outcome.branches}
        self.assertEqual(by_branch["f1"].decision, Decision.ESCALATE)
        self.assertEqual(
            by_branch["f1"].failure_class, "replan_budget_spent"
        )
        self.assertEqual(
            by_branch["f1"].reason, "re-plan budget spent (3 re-plans)"
        )
        self.assertEqual(by_branch["f2"].decision, Decision.REPLAN)

    def test_environment_branch_closes_without_a_charge(self):
        judge = Judge(RunBudget(max_replans=3))
        env_node = self._failed_node(
            "env1",
            error="./missing-bin: not found",
            command="./missing-bin run",
            inputs={
                "command": "./missing-bin run",
                "stderr": "./missing-bin: not found",
            },
        )
        env_node.exit_code = 127
        plan = _plan(
            "plan-env", [env_node, self._failed_node("ok-fail")]
        )
        outcome = judge.decide_branches(plan, [])
        by_branch = {b.branch_id: b.decision for b in outcome.branches}
        self.assertEqual(by_branch["env1"].decision, Decision.ESCALATE)
        self.assertEqual(by_branch["env1"].failure_class, "environment")
        self.assertEqual(by_branch["ok-fail"].decision, Decision.REPLAN)
        # An environment closure spends nothing, anywhere.
        self.assertEqual(judge.replans_used, 0)
        self.assertEqual(judge.replans_by_branch, {})

    def test_timeout_branch_retries_within_itself(self):
        judge = Judge(RunBudget(max_replans=3))
        timeout_node = self._failed_node(
            "t1", error="command timed out after 30s", max_retries=2
        )
        plan = _plan(
            "plan-timeout", [timeout_node, self._failed_node("f9")]
        )
        outcome = judge.decide_branches(plan, [])
        by_branch = {b.branch_id: b.decision for b in outcome.branches}
        self.assertEqual(by_branch["t1"].decision, Decision.RETRY)
        self.assertEqual(by_branch["t1"].retry_node_ids, ["t1"])
        self.assertEqual(by_branch["f9"].decision, Decision.REPLAN)

    def test_run_level_outcomes_stay_run_level(self):
        judge = Judge(RunBudget(max_replans=3))
        plan = _plan("plan-tool", [_bash_node("x", "true")])
        plan.node_map()["x"].status = PlanStatus.NEEDS_TOOL
        outcome = judge.decide_branches(plan, [])
        self.assertIsNotNone(outcome.run_decision)
        self.assertEqual(outcome.run_decision.decision, Decision.ESCALATE)
        self.assertEqual(outcome.run_decision.failure_class, "missing_tool")
        self.assertEqual(outcome.branches, [])

    def test_branch_stall_counter_isolated_per_branch(self):
        tracker = ProgressTracker()
        measurement = [
            {
                "node_id": "n1",
                "results": [{"criterion": {"type": "exit_code"}, "passed": True}],
            }
        ]
        self.assertTrue(tracker.observe_branch("busy", measurement))
        tracker.note_branch_replan("busy", True)
        self.assertFalse(tracker.branch_stalled("busy"))
        tracker.note_branch_replan("stuck", False)
        tracker.note_branch_replan("stuck", False)
        self.assertTrue(tracker.branch_stalled("stuck"))
        self.assertFalse(tracker.branch_stalled("busy"))
        self.assertFalse(tracker.stalled())

    def test_judge_snapshot_round_trips_branch_progress(self):
        judge = Judge(RunBudget(max_replans=3))
        judge.charge_branch_replan("svc")
        judge.progress.note_branch_replan("svc", False)
        judge.progress.note_branch_replan("svc", False)
        restored = Judge.from_snapshot(
            RunBudget(max_replans=3), judge.snapshot_state()
        )
        self.assertEqual(restored.replans_by_branch, {"svc": 1})
        self.assertTrue(restored.progress.branch_stalled("svc"))
        self.assertEqual(restored.branch_remaining("svc"), 2)


if __name__ == "__main__":
    unittest.main()
