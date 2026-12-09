"""BACKLOG #154: guard-rejection recovery (thread 2 of the #153 diagnosis).

Thread 3 (declared-vs-actual diff check) was built, gated, and
STOPPED under its own brief rule: the fleet gate at a516e5e
surfaced suite-pinned legitimate shapes the plan-level rule
breaks -- no waiver was added and the check is NOT in this
commit.

Threads 2+3 of the #153 diagnosis (Task C batch at f4b8b61,
COMPLETED 0/4 despite the #149 family landing):

- thread 2 (a): the system rejected its own synthesized nodes --
  _derived_impact_command built bare ``python3`` impact-check
  commands AFTER interpreter normalization, so
  _delta_verify_command_errors rejected the companion on every
  attempt and the payload-blind stuck signature convicted the
  model of repeating a node it cannot author, edit, or remove
  (run 3, died at 6/22);
- thread 2 (b): the mechanical guard codes (verify_command,
  test_write_in_delta, clause_coverage) spent repair budget, so a
  guard-rejected re-plan got exactly 3 attempts per call;
- thread 2 (c): one failed re-planner call escalated and broke
  the loop while judge re-plan budget remained (run 2: 22/22,
  replans_used=1 of max_replans=3, judge-inconclusive);
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from freetalon.orchestrator import planner as planner_module
from freetalon.orchestrator.judge import Judge
from freetalon.orchestrator.loop import LoopRunner
from freetalon.orchestrator.models import (
    ExecutionPlan,
    GoalContract,
    PlanNode,
    RunBudget,
    TaskIntent,
)
from freetalon.orchestrator.run_store import RunStore
from freetalon.orchestrator.state_store import ExecutionPlanStateStore
from freetalon.orchestrator.tool_registry import ToolRegistry, register_default_claws

CLAUSES = [{"id": "C01-x", "heading": "X"}]


def _scaffold(node_id, target, clauses, content="x = 1\n"):
    return PlanNode(
        id=node_id, objective=f"write {target}",
        assigned_claw="scaffold",
        inputs={"file_path": target, "content": content,
                "clauses": clauses},
        criteria=[{"type": "file_exists", "path": target}],
    )


def _bash(node_id, command, clauses):
    return PlanNode(
        id=node_id, objective="verify", assigned_claw="bash",
        inputs={"command": command, "clauses": clauses},
        criteria=[{"type": "exit_code", "equals": 0}],
    )


# --- (a) the generator emits the worktree form -----------------------


class TestDerivedImpactCommand154(unittest.TestCase):
    def test_test_module_form_is_venv(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tests").mkdir()
            (root / "tests" / "test_server.py").write_text(
                "import unittest\n", encoding="utf-8")
            self.assertEqual(
                planner_module._derived_impact_command(
                    "pkg/server.py", [], root),
                "./.venv/bin/python tests/test_server.py",
            )

    def test_import_form_is_venv(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(
                planner_module._derived_impact_command(
                    "pkg/mod.py", [], Path(tmp)),
                './.venv/bin/python -c "import pkg.mod"',
            )

    def test_synthesized_companion_passes_delta_verify(self):
        # Run 3's shape in substance: a justified whole-file
        # rewrite whose companion parse synthesizes. The companion
        # must carry the venv form, and the delta verify validator
        # must not reject the system's own node.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "pkg").mkdir()
            (root / "pkg" / "__init__.py").write_text(
                "", encoding="utf-8")
            payload = json.dumps({"nodes": [{
                "id": "step_3",
                "objective": "Write pkg/__init__.py",
                "depends_on": [],
                "assigned_claw": "scaffold",
                "inputs": {
                    "file_path": "pkg/__init__.py",
                    "content_intent": "whole_file",
                    "overwrite_justification": (
                        "The existing __init__.py is empty; the "
                        "contract requires it to re-export the "
                        "package's public names."),
                },
                "criteria": [
                    {"type": "file_exists", "path": "pkg/__init__.py"}],
            }], "metadata": {}})
            nodes, _metadata = planner_module.parse_planner_response(
                payload, repo_root=root, skeleton=True)
            companions = [
                n for n in nodes
                if (n.inputs or {}).get("impact_check_for")
            ]
            self.assertEqual(len(companions), 1)
            self.assertEqual(
                companions[0].inputs.get("command"),
                './.venv/bin/python -c "import pkg"',
            )
            self.assertEqual(
                planner_module._delta_verify_command_errors(nodes), [])


class TestStuckSignature154(unittest.TestCase):
    def test_companion_only_rejection_has_empty_signature(self):
        record = planner_module.PlanError(
            code="verify_command", message="m",
            node_id="step_1__impact_check")
        self.assertEqual(
            planner_module._rejection_signature("{}", [record]),
            frozenset(),
        )

    def test_companion_record_does_not_pollute_mixed_signature(self):
        companion = planner_module.PlanError(
            code="verify_command", message="m",
            node_id="step_1__impact_check")
        own = planner_module.PlanError(
            code="command", message="m", node_id="step_2")
        signature = planner_module._rejection_signature(
            "{}", [companion, own])
        self.assertTrue(signature)
        self.assertTrue(
            all(node_id != "step_1__impact_check"
                for _code, node_id, _payload in signature))


# --- (b) mechanical guard codes are cheap-class ----------------------


class TestCheapGuardClasses154(unittest.TestCase):
    def _collect(self, nodes, tmp, **kwargs):
        return planner_module._collect_plan_error_records(
            nodes, Path(tmp), clauses=CLAUSES, clause_mode="delta",
            clause_required=[], **kwargs)

    def test_verify_command_only_rejection_is_cheap(self):
        with tempfile.TemporaryDirectory() as tmp:
            node = _bash(
                "v1", "./.venv/bin/python -m pytest tests/test_x.py",
                {"implements": [], "verifies": ["C01-x"]})
            records, cheap = self._collect([node], tmp)
            self.assertEqual(
                [r.code for r in records], ["verify_command"])
            self.assertTrue(cheap)

    def test_test_write_only_rejection_is_cheap(self):
        with tempfile.TemporaryDirectory() as tmp:
            nodes = [
                _scaffold("w2", "tests/test_new.py",
                          {"implements": [], "verifies": ["C01-x"]}),
                _scaffold("w3", "pkg/other.py",
                          {"implements": [], "verifies": ["C01-x"]}),
            ]
            records, cheap = self._collect(nodes, tmp)
            self.assertEqual(
                [r.code for r in records], ["test_write_in_delta"])
            self.assertTrue(cheap)

    def test_clause_coverage_only_rejection_is_cheap(self):
        with tempfile.TemporaryDirectory() as tmp:
            node = _scaffold(
                "w1", "pkg/mod.py",
                {"implements": [], "verifies": []})
            records, cheap = planner_module._collect_plan_error_records(
                [node], Path(tmp), clauses=CLAUSES,
                clause_mode="delta", clause_required=["C01-x"])
            self.assertTrue(records)
            self.assertEqual(
                {r.code for r in records}, {"clause_coverage"})
            self.assertTrue(cheap)


# --- (c) loop-level re-brief ------------------------------------------


def _make_runner(tmpdir):
    store = ExecutionPlanStateStore(db_path=Path(tmpdir) / "state.db")
    registry = ToolRegistry(strict=True)
    register_default_claws(registry)
    run_store = RunStore(Path(tmpdir) / "runs")
    return LoopRunner(store, registry, run_store=run_store), store


def _failing_plan(plan_id):
    v1 = PlanNode(
        id="node-1", objective="exit zero", assigned_claw="bash",
        inputs={"command": "exit 1"},
        criteria=[{"type": "exit_code", "equals": 0}],
        hypothesis="the command exits zero",
    )
    return ExecutionPlan(
        plan_id=plan_id, intent=TaskIntent(goal="test"), nodes=[v1])


class TestLoopRebrief154(unittest.TestCase):
    def test_replanner_failure_with_budget_remaining_recovers(self):
        # Run 2's shape: the first re-planner call raises (a guard
        # rejection inside replan_from_brief) while judge budget
        # remains. The loop must re-brief and retry, not escalate.
        with tempfile.TemporaryDirectory() as tmp:
            runner, store = _make_runner(tmp)
            plan = _failing_plan("plan-rebrief")
            store.save(plan)
            calls = {"n": 0}
            briefs = []

            def flaky_replanner(brief):
                calls["n"] += 1
                briefs.append(dict(brief))
                if calls["n"] == 1:
                    raise RuntimeError(
                        "rejected: test_write_in_delta on step_1")
                return [PlanNode(
                    id="fix", objective="write a marker file",
                    assigned_claw="bash",
                    inputs={"command": "echo fixed > fixed.txt"},
                    criteria=[{"type": "file_exists",
                               "path": "fixed.txt"}],
                    hypothesis="a marker file proves the step ran",
                    responds_to="node-1",
                    differs_by="writes an artifact instead of "
                               "relying on exit code",
                )]

            contract = GoalContract(
                objective="re-brief demo",
                budget=RunBudget(max_replans=3))
            result = runner.run_plan(
                plan, contract, replan_fn=flaky_replanner)
            self.assertEqual(calls["n"], 2)
            self.assertIn(
                "replan_failure_feedback", briefs[1])
            self.assertIn(
                "test_write_in_delta",
                briefs[1]["replan_failure_feedback"])
            self.assertEqual(result.goal_verdict, "PASS")
            self.assertEqual(result.plan_versions, 2)

    def test_replanner_failure_budget_exhausted_stays_terminal(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner, store = _make_runner(tmp)
            plan = _failing_plan("plan-rebrief-terminal")
            store.save(plan)
            calls = {"n": 0}

            def always_raises(brief):
                calls["n"] += 1
                raise RuntimeError("rejected: verify_command")

            contract = GoalContract(
                objective="re-brief terminal demo",
                budget=RunBudget(max_replans=2))
            result = runner.run_plan(
                plan, contract, replan_fn=always_raises)
            # Decision consumed unit 1; the re-brief consumed
            # unit 2; the second failure is terminal, exactly the
            # pre-#154 escalation semantics.
            self.assertEqual(calls["n"], 2)
            self.assertEqual(result.goal_verdict, "FAIL")
            self.assertIsNotNone(result.escalation)
            self.assertIn("re-planner failed", result.escalation)
            self.assertEqual(result.plan_versions, 1)


if __name__ == "__main__":
    unittest.main()
