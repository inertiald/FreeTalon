"""BACKLOG #167 step 5: the operator message from the branch record.

When a run escalates, the message the operator receives is rendered
from run_state.json — the persisted branch record — never narrated
from the loop's memory. These tests pin: (a) a run that parks a
branch names the branch, its recorded cause, needed_from /
needed_what, and the completed sibling branches, and a failed
branch renders with the judge's recorded cause; (b) the rendering
is deterministic — same state in, same message out, including
across a JSON round-trip; (c) the message renders from the state
file alone, in a fresh process with no live run objects, including
for a run that never recorded a finish; (d) a completed run yields
no escalation — no message on the result, none in the summary, no
operator_message.md; (e) a state file carrying substitution
records renders them, with their functional limits, and an active
stand-in forces a message even when every branch completed.
"""

import json
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

from freetalon.orchestrator.escalation import (
    operator_message_from_state_file,
    render_operator_message,
)
from freetalon.orchestrator.gates import GateStore
from freetalon.orchestrator.loop import LoopRunner
from freetalon.orchestrator.memory import ExperimentStore
from freetalon.orchestrator.models import (
    ExecutionPlan,
    GoalContract,
    PlanNode,
    PlanStatus,
    RunBudget,
    SuccessMeasure,
    TaskIntent,
)
from freetalon.orchestrator.run_store import RunStore
from freetalon.orchestrator.state_store import ExecutionPlanStateStore
from freetalon.orchestrator.tool_registry import ToolRegistry, register_default_claws


def _no_replanner(brief):
    raise RuntimeError("re-planner disabled in this test")


def _make_runner(tmp, with_gates=False):
    root = Path(tmp)
    store = ExecutionPlanStateStore(root / "state.db")
    registry = ToolRegistry(strict=True)
    register_default_claws(registry)
    run_store = RunStore(root / "runs")
    memory = ExperimentStore(root / "memory.db")
    kwargs = {"run_store": run_store, "memory_store": memory}
    gates = None
    if with_gates:
        gates = GateStore(root / "state.db")
        kwargs["gate_store"] = gates
    runner = LoopRunner(store, registry, **kwargs)
    return runner, store, registry, run_store, gates


def _plan(plan_id, nodes):
    return ExecutionPlan(
        plan_id=plan_id, intent=TaskIntent(goal="test goal"), nodes=nodes
    )


def _bash_node(node_id, command, **kwargs):
    return PlanNode(
        id=node_id,
        objective=f"run {command}",
        assigned_claw="bash",
        inputs={"command": command},
        criteria=[{"type": "exit_code", "equals": 0}],
        hypothesis="the command exits zero",
        **kwargs,
    )


def _gate_park_run(tmp):
    """The step-2 gate-park scenario: solo completes; the prep2
    branch parks at the flash gate with `after` waiting behind it."""
    runner, store, registry, run_store, gates = _make_runner(
        tmp, with_gates=True
    )
    calls: list[str] = []

    async def flash_handler(inputs):
        calls.append("flash")
        return {"status": "success", "metrics": {"flashed": 1}}

    registry.register("flash_ecu", flash_handler)
    flash_inputs = {
        "action": "flash_ecu",
        "file": f"{tmp}/tune.bin",
        "risk": "brick",
    }
    plan = _plan(
        "plan-park",
        [
            _bash_node("solo", "true"),
            _bash_node("prep2", "true"),
            PlanNode(
                id="flash",
                objective="flash the ECU with the tune file",
                assigned_claw="flash_ecu",
                inputs=flash_inputs,
                depends_on=["prep2"],
                reversible=False,
                criteria=[
                    {
                        "type": "metric",
                        "name": "flashed",
                        "op": ">=",
                        "value": 1,
                    }
                ],
            ),
            _bash_node("after", "true", depends_on=["flash"]),
        ],
    )
    store.save(plan)
    contract = GoalContract(
        objective="test goal",
        success_measures=[
            SuccessMeasure(name="flashed", metric="flashed", op=">=", value=1)
        ],
        budget=RunBudget(max_replans=1),
    )
    result = runner.run_plan(plan, contract, replan_fn=_no_replanner)
    return result, run_store, gates


class TestOperatorMessageParkedBranch(unittest.TestCase):
    """(a) parked half: branch, cause, need, and the sibling."""

    def test_message_names_park_cause_need_and_completed_sibling(self):
        with tempfile.TemporaryDirectory() as tmp:
            result, run_store, gates = _gate_park_run(tmp)
            state = run_store.read_run_state(result.run_id)
            message = render_operator_message(state)
            self.assertIsNotNone(message)

            packets = gates.list_for_run(result.run_id)
            packet_id = packets[-1].packet_id

            # The completed sibling stands in its own list.
            self.assertIn("## Built and verified", message)
            self.assertIn("branch `solo`", message)
            # The parked branch: node, cause, need, waiting dependent.
            self.assertIn("## Parked — waiting on a person", message)
            self.assertIn("branch `prep2`", message)
            self.assertIn("node `flash` is parked", message)
            self.assertIn("cause: awaiting_approval", message)
            self.assertIn(
                f"needs from the operator: approval decision for "
                f"gate packet {packet_id}",
                message,
            )
            self.assertIn("completed in this branch so far: `prep2`", message)
            self.assertIn("waiting behind it: `after`", message)
            # The resume path and the one ask name the same packet.
            self.assertIn(f"gate packet {packet_id}", message)
            self.assertIn("The one ask:", message)
            self.assertIn(packet_id, message.split("The one ask:")[1])
            # A parked run is never reported as done.
            self.assertIn("it is not done", message)

            # Wiring: the result, the summary, and the standalone
            # artifact all carry the same rendered text.
            self.assertEqual(result.operator_message, message)
            summary = Path(result.summary_path).read_text(encoding="utf-8")
            self.assertIn("## Operator message", summary)
            self.assertIn("## Parked — waiting on a person", summary)
            artifact = run_store.run_dir(result.run_id) / "operator_message.md"
            self.assertEqual(artifact.read_text(encoding="utf-8"), message)


class TestOperatorMessageFailedBranch(unittest.TestCase):
    """(a) failed half: the judge's recorded cause, branch named."""

    def test_failed_branch_renders_with_its_recorded_cause(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner, store, _, run_store, _ = _make_runner(tmp)
            plan = _plan(
                "plan-fail",
                [
                    PlanNode(
                        id="node-1",
                        objective="exit zero",
                        assigned_claw="bash",
                        inputs={"command": "exit 1"},
                        criteria=[{"type": "exit_code", "equals": 0}],
                        hypothesis="the command exits zero",
                    )
                ],
            )
            store.save(plan)
            contract = GoalContract(
                objective="test goal", budget=RunBudget(max_replans=0)
            )
            result = runner.run_plan(plan, contract, replan_fn=_no_replanner)
            self.assertEqual(result.goal_verdict, "FAIL")

            state = run_store.read_run_state(result.run_id)
            history = state["loop"]["decision_history"]
            failure_class = history[-1]["failure_class"]
            self.assertNotEqual(failure_class, "")

            message = render_operator_message(state)
            self.assertIsNotNone(message)
            self.assertIn("## Failed", message)
            self.assertIn("branch `node-1`", message)
            self.assertIn(f"cause: {failure_class}", message)
            self.assertIn("nodes failed: `node-1`", message)
            self.assertIn("this branch is closed", message)
            # Nothing is parked, so nothing is being waited on.
            self.assertIn("Nothing is being waited on", message)
            self.assertNotIn("## Parked", message)
            self.assertEqual(result.operator_message, message)


def _hand_state(finished=True):
    """A run_state dict in the exact shape step 2 persists: one
    completed branch, one branch parked on two different needs,
    one failed branch carrying an active substitution record."""
    return {
        "schema": 1,
        "run_id": "run-hand-1",
        "plan_id": "plan-hand",
        "written_at": "2026-12-12T12:00:00+00:00",
        "started_at": "2026-12-12T11:00:00+00:00",
        "finished": finished,
        "version": 3,
        "judge": {},
        "loop": {"version": 3, "decision_history": []},
        "branches": [
            {
                "branch_id": "solo",
                "root_node_id": "solo",
                "root_node_ids": ["solo"],
                "members": [[1, "solo"]],
                "state": "completed",
                "cause": "",
                "detail": "",
                "replans_used": 0,
                "nodes_by_status": {"completed": ["solo"]},
                "parks": [],
                "substitutions": [],
            },
            {
                "branch_id": "prep",
                "root_node_id": "prep",
                "root_node_ids": ["prep"],
                "members": [
                    [1, "prep"],
                    [1, "flash"],
                    [1, "sign"],
                    [1, "after"],
                ],
                "state": "parked",
                "cause": "awaiting_approval",
                "detail": "awaiting approval at the gate",
                "replans_used": 0,
                "nodes_by_status": {
                    "completed": ["prep"],
                    "awaiting_approval": ["flash"],
                    "parked": ["sign"],
                    "waiting": ["after"],
                },
                "parks": [
                    {
                        "node_id": "flash",
                        "state": "awaiting_approval",
                        "cause": "awaiting_approval",
                        "detail": "awaiting approval at the gate",
                        "needed_from": "operator",
                        "needed_what": (
                            "approval decision for gate packet pkt-1"
                        ),
                        "parked_at": "2026-12-12T11:20:00+00:00",
                        "plan_version": 1,
                        "resume_ref": "pkt-1",
                        "inputs_hash": "hash-flash",
                    },
                    {
                        "node_id": "sign",
                        "state": "parked",
                        "cause": "external_input",
                        "detail": "waiting on external input",
                        "needed_from": "operator",
                        "needed_what": (
                            "the one-time code from the "
                            "authenticator app"
                        ),
                        "parked_at": "2026-12-12T11:25:00+00:00",
                        "plan_version": 1,
                        "resume_ref": None,
                        "inputs_hash": "hash-sign",
                    },
                ],
                "substitutions": [],
            },
            {
                "branch_id": "svc",
                "root_node_id": "svc",
                "root_node_ids": ["svc"],
                "members": [[1, "svc"], [2, "node-1"]],
                "state": "failed",
                "cause": "replan_budget_spent",
                "detail": "re-plan budget spent",
                "replans_used": 3,
                "nodes_by_status": {"failed": ["svc"]},
                "parks": [],
                "substitutions": [
                    {
                        "id": "sub-2-node-1",
                        "branch_id": "svc",
                        "node_id": "node-1",
                        "blocked_node_id": "svc",
                        "original": "the hosted scoring service",
                        "substitute": (
                            "a local in-process stub of the "
                            "scoring service"
                        ),
                        "reason": "exit code 1",
                        "recorded_at": "2026-12-12T11:40:00+00:00",
                        "recorded_by": "loop",
                        "reversible": True,
                        "cost": 0.0,
                        "data_exposure_change": False,
                        "functional_limits": [
                            "no persistence across restarts"
                        ],
                        "expires_when": {
                            "kind": "on_unblock",
                            "detail": (
                                "when the hosted service is "
                                "reachable again"
                            ),
                        },
                        "status": "active",
                        "production_allowed": False,
                        "plan_version": 2,
                    }
                ],
            },
        ],
    }


class TestOperatorMessageDeterminism(unittest.TestCase):
    """(b) same state in, same message out."""

    def test_rendering_is_deterministic_and_json_stable(self):
        state = _hand_state()
        first = render_operator_message(state)
        second = render_operator_message(state)
        self.assertIsNotNone(first)
        self.assertEqual(first, second)
        # A JSON round-trip (what reading the file back produces)
        # renders identically — no dependence on object identity
        # or non-JSON types.
        round_tripped = json.loads(json.dumps(state))
        self.assertEqual(render_operator_message(round_tripped), first)

    def test_two_needs_are_listed_separately_never_merged(self):
        # Design §7: a branch with two different needs lists both;
        # no single action is implied to clear both.
        message = render_operator_message(_hand_state())
        self.assertIn("No single action clears everything", message)
        self.assertIn(
            "1. approval decision for gate packet pkt-1", message
        )
        self.assertIn(
            "2. the one-time code from the authenticator app", message
        )
        self.assertNotIn("The one ask:", message)


class TestOperatorMessageFromFileAlone(unittest.TestCase):
    """(c) a fresh process, the file only, no live run objects."""

    def test_subprocess_renders_from_the_state_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            # finished=False: the run's process is gone and no
            # finish was ever recorded — the file is all there is.
            state = _hand_state(finished=False)
            path = Path(tmp) / "run_state.json"
            path.write_text(json.dumps(state), encoding="utf-8")
            script = textwrap.dedent(
                """
                import sys
                from freetalon.orchestrator.escalation import (
                    operator_message_from_state_file,
                )
                message = operator_message_from_state_file(sys.argv[1])
                print(message if message is not None else "<none>")
                """
            )
            proc = subprocess.run(
                [sys.executable, "-c", script, str(path)],
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("no finish is recorded", proc.stdout)
            self.assertIn("node `flash` is parked", proc.stdout)
            self.assertIn("branch `svc`", proc.stdout)
            self.assertIn("replan_budget_spent", proc.stdout)
            # And the in-process file entry point agrees.
            self.assertEqual(
                operator_message_from_state_file(path),
                render_operator_message(state),
            )


class TestOperatorMessageCompletedRun(unittest.TestCase):
    """(d) a completed run yields no escalation anywhere."""

    def test_completed_run_produces_no_message(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner, store, _, run_store, _ = _make_runner(tmp)
            plan = _plan("plan-ok", [_bash_node("node-1", "true")])
            store.save(plan)
            contract = GoalContract(
                objective="test goal", budget=RunBudget(max_replans=1)
            )
            result = runner.run_plan(plan, contract, replan_fn=_no_replanner)
            self.assertEqual(result.goal_verdict, "PASS")
            self.assertEqual(result.plan.status, PlanStatus.COMPLETED)

            state = run_store.read_run_state(result.run_id)
            self.assertIsNone(render_operator_message(state))
            self.assertIsNone(result.operator_message)
            summary = Path(result.summary_path).read_text(encoding="utf-8")
            self.assertNotIn("## Operator message", summary)
            self.assertFalse(
                (run_store.run_dir(result.run_id) / "operator_message.md")
                .exists()
            )


class TestOperatorMessageSubstitutions(unittest.TestCase):
    """(e) substitution records render — and an active stand-in
    forces a message even when every branch completed."""

    def test_active_substitution_renders_with_its_limits(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner, store, _, run_store, _ = _make_runner(tmp)
            plan = _plan(
                "plan-sub",
                [
                    _bash_node("solo", "true"),
                    PlanNode(
                        id="svc",
                        objective="call the hosted scoring service",
                        assigned_claw="bash",
                        inputs={"command": "exit 1"},
                        criteria=[{"type": "exit_code", "equals": 0}],
                        hypothesis="the service call exits zero",
                    ),
                ],
            )
            store.save(plan)
            contract = GoalContract(
                objective="test goal", budget=RunBudget(max_replans=3)
            )
            declaration = {
                "blocked_node_id": "svc",
                "original": "the hosted scoring service",
                "substitute": (
                    "a local in-process stub of the scoring service"
                ),
                "reversible": True,
                "cost": 0.0,
                "data_exposure_change": False,
                "functional_limits": ["no persistence across restarts"],
                "expires_when": {
                    "kind": "on_unblock",
                    "detail": "when the hosted service is reachable again",
                },
            }

            def replan_fn(brief):
                return [
                    PlanNode(
                        id="svc-local",
                        objective="run the local stub instead",
                        assigned_claw="bash",
                        inputs={
                            "command": "true",
                            "substitution": declaration,
                        },
                        criteria=[{"type": "exit_code", "equals": 0}],
                        hypothesis="the stub exits zero",
                        responds_to="svc",
                    )
                ]

            result = runner.run_plan(plan, contract, replan_fn=replan_fn)
            self.assertEqual(result.goal_verdict, "PASS")

            state = run_store.read_run_state(result.run_id)
            branches = {b["branch_id"]: b for b in state["branches"]}
            # Every branch completed — the message exists only
            # because the stand-in is still in force.
            self.assertEqual(branches["svc"]["state"], "completed")
            self.assertEqual(
                branches["svc"]["substitutions"][0]["status"], "active"
            )
            message = render_operator_message(state)
            self.assertIsNotNone(message)
            self.assertIn("a stand-in is still in force", message)
            self.assertIn("## Substitutions", message)
            self.assertIn("stands in for `svc`", message)
            self.assertIn("the hosted scoring service", message)
            self.assertIn(
                "a local in-process stub of the scoring service", message
            )
            self.assertIn("no persistence across restarts", message)
            self.assertIn("production use: not allowed", message)
            self.assertIn(
                "spend committed by stand-ins across this run: "
                "0.00 total",
                message,
            )
            self.assertEqual(result.operator_message, message)


if __name__ == "__main__":
    unittest.main()
