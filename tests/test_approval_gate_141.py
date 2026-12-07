"""BACKLOG #141: approval-gate planner-flag fix (bundle 1+3 of #140).

1. Planner normalization: a planner-emitted ``reversible: false``
   is not trusted. Parse forces ``reversible=True`` unless the
   node's action is named in the goal contract's
   ``irreversible_actions`` -- so the #140 shape (the skeleton
   emitting ``reversible: false`` for read-only test-run bash
   nodes) can never pause a run at the approval gate.
2. Honest terminal label: a gate pause that finishes a
   ``run_plan`` call without being resumed is recorded under the
   distinct terminal label ``gate_unresolved`` with the
   judge-inconclusive verdict -- never under the non-terminal
   AWAITING_APPROVAL label -- while the stored plan keeps its
   AWAITING_APPROVAL state so ``resume_run`` still works.
"""

import json
import tempfile
import unittest
from pathlib import Path

from freetalon.orchestrator import planner as planner_module
from freetalon.orchestrator.gates import GateStore
from freetalon.orchestrator.loop import LoopRunner
from freetalon.orchestrator.models import (
    ExecutionPlan,
    GoalContract,
    PlanNode,
    PlanStatus,
    RunBudget,
    TaskIntent,
)
from freetalon.orchestrator.planner import (
    build_execution_plan,
    parse_planner_response,
)
from freetalon.orchestrator.run_store import RunStore
from freetalon.orchestrator.state_store import ExecutionPlanStateStore
from freetalon.orchestrator.tool_registry import ToolRegistry, register_default_claws


def _no_replanner(brief):
    raise RuntimeError("re-planner disabled in this test")


def _bash_node(node_id, command, **overrides):
    node = {
        "id": node_id,
        "objective": f"Run: {command}",
        "depends_on": [],
        "assigned_claw": "bash",
        "inputs": {"command": command},
        "outputs": ["result"],
        "criteria": [{"type": "exit_code", "equals": 0}],
    }
    node.update(overrides)
    return node


def _dag(nodes):
    return json.dumps({"nodes": nodes, "metadata": {}})


class TestPlannerReversibleNormalization(unittest.TestCase):
    def test_envelope_schema_no_longer_asks_for_reversible(self):
        schema = planner_module.plan_envelope_schema()
        properties = schema["properties"]["nodes"]["items"]["properties"]
        self.assertNotIn("reversible", properties)
        self.assertIn("reversible", PlanNode.model_fields)

    def test_skeleton_reversible_false_on_read_only_node_is_forced_true(self):
        # The #140 shape: a skeleton whose test-run nodes carry
        # reversible:false under a read_only contract (no
        # irreversible_actions declared).
        nodes, _ = parse_planner_response(
            _dag(
                [
                    _bash_node(
                        "run-new-tests",
                        "python -m unittest tests.test_example -v",
                        reversible=False,
                    ),
                    _bash_node(
                        "run-full-suite",
                        "python -m unittest discover -s tests -v",
                        reversible=False,
                    ),
                ]
            ),
            skeleton=True,
        )
        self.assertEqual([n.reversible for n in nodes], [True, True])

    def test_full_parse_reversible_false_is_forced_true(self):
        nodes, _ = parse_planner_response(
            _dag([_bash_node("run", "ls", reversible=False)])
        )
        self.assertTrue(nodes[0].reversible)

    def test_declared_irreversible_action_keeps_the_gate(self):
        node = _bash_node(
            "flash",
            "echo flash",
            reversible=False,
        )
        node["inputs"] = {"command": "echo flash", "action": "flash_ecu"}
        nodes, _ = parse_planner_response(
            _dag([node]), irreversible_actions=["flash_ecu"]
        )
        self.assertFalse(nodes[0].reversible)
        # The same emission without the contract declaration gates nothing.
        nodes, _ = parse_planner_response(_dag([node]))
        self.assertTrue(nodes[0].reversible)


class TestParsedPlanDoesNotGate(unittest.TestCase):
    def test_140_shape_plan_runs_to_completion_without_a_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            nodes, _ = parse_planner_response(
                _dag(
                    [
                        _bash_node("run-new-tests", "echo new-tests", reversible=False),
                        _bash_node("run-full-suite", "echo full-suite", reversible=False),
                    ]
                ),
                skeleton=True,
            )
            intent = TaskIntent(goal="Run the tests")
            plan = build_execution_plan(intent, nodes, plan_id="taskb-140-shape")
            contract = GoalContract(
                objective="Run the tests",
                budget=RunBudget(max_replans=0),
            )
            # The contract is the read_only default with no
            # irreversible actions declared.
            self.assertEqual(contract.risk_class.value, "read_only")
            self.assertEqual(contract.irreversible_actions, [])
            store = ExecutionPlanStateStore(root / "state.db")
            registry = ToolRegistry(strict=True)
            register_default_claws(registry)
            gates = GateStore(root / "state.db")
            runner = LoopRunner(
                store, registry, run_store=RunStore(root / "runs"), gate_store=gates
            )
            store.save(plan)
            result = runner.run_plan(plan, contract, replan_fn=_no_replanner)
            self.assertIsNone(result.gate_packet_id)
            self.assertEqual(result.plan.status, PlanStatus.COMPLETED)
            self.assertEqual(result.terminal_status, "completed")
            self.assertEqual(result.goal_verdict, "PASS")


class TestGateUnresolvedTerminalLabel(unittest.TestCase):
    def _setup(self, tmp):
        root = Path(tmp)
        store = ExecutionPlanStateStore(root / "state.db")
        registry = ToolRegistry(strict=True)
        register_default_claws(registry)
        gates = GateStore(root / "state.db")
        runner = LoopRunner(
            store, registry, run_store=RunStore(root / "runs"), gate_store=gates
        )
        plan = ExecutionPlan(
            plan_id="gate-141",
            intent=TaskIntent(goal="Flash the ECU"),
            nodes=[
                PlanNode(
                    id="flash",
                    objective="flash the ECU",
                    assigned_claw="bash",
                    inputs={"command": "echo flashed", "action": "flash_ecu"},
                    reversible=False,
                    criteria=[{"type": "exit_code", "equals": 0}],
                )
            ],
        )
        contract = GoalContract(
            objective="Flash the ECU", budget=RunBudget(max_replans=0)
        )
        store.save(plan)
        return store, gates, runner, plan, contract

    def test_unresumed_gate_pause_gets_honest_terminal_label(self):
        with tempfile.TemporaryDirectory() as tmp:
            store, gates, runner, plan, contract = self._setup(tmp)
            result = runner.run_plan(plan, contract, replan_fn=_no_replanner)
            # The finished call's own record is honest and terminal.
            self.assertEqual(result.terminal_status, "gate_unresolved")
            self.assertEqual(result.goal_verdict, "INCONCLUSIVE")
            self.assertIn("gate_unresolved", result.goal_detail)
            summary = Path(result.summary_path).read_text(encoding="utf-8")
            self.assertIn("Terminal status: **gate_unresolved**", summary)
            # The plan itself keeps the non-terminal pause state,
            # in memory and in the store, so resume still works.
            self.assertEqual(result.plan.status, PlanStatus.AWAITING_APPROVAL)
            stored = store.load("gate-141")
            self.assertEqual(stored.status, PlanStatus.AWAITING_APPROVAL)

    def test_resume_after_gate_unresolved_finish_still_works(self):
        with tempfile.TemporaryDirectory() as tmp:
            store, gates, runner, plan, contract = self._setup(tmp)
            result = runner.run_plan(plan, contract, replan_fn=_no_replanner)
            self.assertEqual(result.terminal_status, "gate_unresolved")
            assert result.gate_packet_id is not None
            gates.decide(result.gate_packet_id, "approve", "pat")
            resumed = runner.resume_run(result.run_id, "gate-141", contract)
            self.assertEqual(resumed.plan.status, PlanStatus.COMPLETED)
            self.assertEqual(resumed.terminal_status, "completed")


if __name__ == "__main__":
    unittest.main()
