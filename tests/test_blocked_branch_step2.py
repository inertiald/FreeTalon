"""BACKLOG #167 step 2: run_state.json persistence.

The loop rewrites run_state.json at every decision point, park, and
finish, carrying the judge's counters, the loop's bookkeeping, and
one record per branch with a structured cause for every parked or
failed branch. These tests pin: (a) a gate-parked branch's cause
record matches the design's schema while a finished sibling branch
stands separately, (b) killing the loop mid-run leaves the last
persisted state readable and complete up to the last completed
boundary, (c) a run where nothing parks behaves exactly as before
and still leaves a finished state file.
"""

import json
import os
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

from freetalon.orchestrator.gates import GateStore, compute_packet_hash
from freetalon.orchestrator.judge import Judge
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


class TestRunStoreRunState(unittest.TestCase):
    def test_write_read_round_trip_and_atomic_replace(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = RunStore(Path(tmp) / "runs")
            self.assertIsNone(store.read_run_state("run-x"))
            store.write_run_state("run-x", {"schema": 1, "version": 1})
            self.assertEqual(
                store.read_run_state("run-x"), {"schema": 1, "version": 1}
            )
            store.write_run_state("run-x", {"schema": 1, "version": 2})
            self.assertEqual(
                store.read_run_state("run-x"), {"schema": 1, "version": 2}
            )
            run_dir = store.run_dir("run-x")
            self.assertTrue((run_dir / "run_state.json").exists())
            # The atomic write leaves no temp file behind.
            self.assertFalse((run_dir / "run_state.json.tmp").exists())


class TestJudgeSnapshot(unittest.TestCase):
    def test_snapshot_is_plain_json_and_carries_the_counters(self):
        judge = Judge(RunBudget(max_replans=3))
        failed = PlanNode(
            id="node-1",
            objective="exit zero",
            assigned_claw="bash",
            inputs={"command": "exit 1"},
            criteria=[{"type": "exit_code", "equals": 0}],
            hypothesis="the command exits zero",
            status=PlanStatus.FAILED,
            error="exit code 1",
        )
        plan = _plan("plan-snap", [failed])
        judge.charge_replan(plan)
        snapshot = judge.snapshot_state()
        # Plain json.dumps — the snapshot must be natively JSON-safe.
        json.dumps(snapshot)
        self.assertEqual(snapshot["replans_by_branch"], {"node-1": 1})
        self.assertEqual(snapshot["replans_used"], 1)
        self.assertEqual(snapshot["budget"]["max_replans"], 3)
        self.assertIn("elapsed_s", snapshot)
        self.assertEqual(snapshot["progress"]["passed_signatures"], [])
        self.assertEqual(snapshot["check_history"], {})


class TestLoopRunStateParkedBranch(unittest.TestCase):
    def test_gate_park_leaves_structured_cause_and_sibling_stands(self):
        with tempfile.TemporaryDirectory() as tmp:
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
                    SuccessMeasure(
                        name="flashed", metric="flashed", op=">=", value=1
                    )
                ],
                budget=RunBudget(max_replans=1),
            )
            result = runner.run_plan(plan, contract, replan_fn=_no_replanner)
            self.assertEqual(calls, [])
            self.assertIn("awaiting approval", result.escalation or "")

            state = run_store.read_run_state(result.run_id)
            self.assertIsNotNone(state)
            self.assertEqual(state["schema"], 1)
            self.assertTrue(state["finished"])
            self.assertEqual(state["judge"]["replans_by_branch"], {})
            branches = {b["branch_id"]: b for b in state["branches"]}
            self.assertEqual(set(branches), {"solo", "prep2"})

            solo = branches["solo"]
            self.assertEqual(solo["state"], "completed")
            self.assertEqual(solo["cause"], "")
            self.assertEqual(solo["parks"], [])
            self.assertEqual(solo["members"], [[1, "solo"]])

            parked = branches["prep2"]
            self.assertEqual(parked["state"], "awaiting_approval")
            self.assertEqual(parked["cause"], "awaiting_approval")
            self.assertEqual(
                parked["members"], [[1, "prep2"], [1, "flash"], [1, "after"]]
            )
            self.assertEqual(parked["replans_used"], 0)
            self.assertEqual(
                parked["nodes_by_status"].get("waiting"), ["after"]
            )
            self.assertEqual(len(parked["parks"]), 1)
            park = parked["parks"][0]
            self.assertEqual(park["node_id"], "flash")
            self.assertEqual(park["state"], "awaiting_approval")
            self.assertEqual(park["cause"], "awaiting_approval")
            self.assertEqual(park["needed_from"], "operator")
            self.assertEqual(park["plan_version"], 1)
            packets = gates.list_for_run(result.run_id)
            self.assertEqual(park["resume_ref"], packets[-1].packet_id)
            self.assertIn(packets[-1].packet_id, park["needed_what"])
            self.assertEqual(
                park["inputs_hash"],
                compute_packet_hash("flash_ecu", "flash", dict(flash_inputs)),
            )
            self.assertTrue(park["parked_at"])


class TestLoopRunStateFailedBranch(unittest.TestCase):
    def test_failed_branch_carries_the_judges_failure_class(self):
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
            self.assertIsNotNone(state)
            self.assertTrue(state["finished"])
            history = state["loop"]["decision_history"]
            last = history[-1]
            self.assertEqual(last["decision"], "escalate")
            self.assertEqual(last["branch_id"], "node-1")
            self.assertEqual(last["branch_ids"], ["node-1"])
            self.assertNotEqual(last["failure_class"], "")
            branches = {b["branch_id"]: b for b in state["branches"]}
            branch = branches["node-1"]
            self.assertEqual(branch["state"], "failed")
            self.assertEqual(branch["cause"], last["failure_class"])
            self.assertEqual(branch["detail"], last["reason"])
            self.assertEqual(branch["members"], [[1, "node-1"]])


class TestLoopRunStateCompletedRun(unittest.TestCase):
    def test_nothing_parked_behaves_as_before_and_state_is_finished(self):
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

            run_dir = run_store.run_dir(result.run_id)
            self.assertTrue((run_dir / "summary.md").exists())
            state = run_store.read_run_state(result.run_id)
            self.assertIsNotNone(state)
            self.assertTrue(state["finished"])
            self.assertEqual(state["version"], 1)
            branches = {b["branch_id"]: b for b in state["branches"]}
            self.assertEqual(branches["node-1"]["state"], "completed")
            self.assertEqual(branches["node-1"]["cause"], "")
            history = state["loop"]["decision_history"]
            self.assertEqual(history[-1]["decision"], "continue")
            self.assertEqual(history[-1]["failure_class"], "")
            self.assertEqual(history[-1]["branch_ids"], [])
            self.assertIsNone(history[-1]["branch_id"])


_KILL_DRIVER = '''
import sys
from pathlib import Path

from freetalon.orchestrator.loop import LoopRunner
from freetalon.orchestrator.memory import ExperimentStore
from freetalon.orchestrator.models import (
    ExecutionPlan,
    GoalContract,
    PlanNode,
    RunBudget,
    TaskIntent,
)
from freetalon.orchestrator.run_store import RunStore
from freetalon.orchestrator.state_store import ExecutionPlanStateStore
from freetalon.orchestrator.tool_registry import (
    ToolRegistry,
    register_default_claws,
)

root = Path(sys.argv[1])
store = ExecutionPlanStateStore(root / "state.db")
registry = ToolRegistry(strict=True)
register_default_claws(registry)
runner = LoopRunner(
    store,
    registry,
    run_store=RunStore(root / "runs"),
    memory_store=ExperimentStore(root / "memory.db"),
)
plan = ExecutionPlan(
    plan_id="plan-kill",
    intent=TaskIntent(goal="test goal"),
    nodes=[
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
    objective="test goal", budget=RunBudget(max_replans=3)
)


def replan_fn(brief):
    return [
        PlanNode(
            id="node-1-fix",
            objective="sleep instead",
            assigned_claw="bash",
            inputs={"command": "sleep 30"},
            criteria=[{"type": "exit_code", "equals": 0}],
            hypothesis="sleep exits zero",
            responds_to="node-1",
        )
    ]


runner.run_plan(plan, contract, run_id="run-state-kill", replan_fn=replan_fn)
'''


class TestLoopRunStateKillMidRun(unittest.TestCase):
    def test_killed_loop_leaves_last_boundary_state(self):
        repo_root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            driver = Path(tmp) / "kill_driver.py"
            driver.write_text(textwrap.dedent(_KILL_DRIVER), encoding="utf-8")
            env = dict(os.environ)
            env["PYTHONPATH"] = str(repo_root)
            proc = subprocess.Popen(
                [sys.executable, str(driver), tmp],
                env=env,
                cwd=str(repo_root),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            state_path = (
                Path(tmp) / "runs" / "run-state-kill" / "run_state.json"
            )
            try:
                # Belt-and-braces (2026-12-30): wait for the charged
                # boundary (replans_used == 1), not merely the replan
                # decision entry, before killing -- the production fix
                # publishes both in one write, and this poll must not
                # be satisfiable by a pre-charge snapshot.
                deadline = time.time() + 60
                seen_replan = False
                while time.time() < deadline:
                    if proc.poll() is not None:
                        break
                    if state_path.exists():
                        try:
                            snapshot = json.loads(
                                state_path.read_text(encoding="utf-8")
                            )
                        except json.JSONDecodeError:
                            snapshot = None
                        if (
                            snapshot
                            and snapshot["judge"]["replans_used"] == 1
                            and any(
                                entry.get("decision") == "replan"
                                for entry in snapshot["loop"][
                                    "decision_history"
                                ]
                            )
                        ):
                            seen_replan = True
                            break
                    time.sleep(0.25)
                self.assertTrue(
                    seen_replan,
                    "driver never persisted a replan decision",
                )
            finally:
                if proc.poll() is None:
                    os.killpg(proc.pid, signal.SIGKILL)
                proc.wait(timeout=30)

            # The file left behind parses whole: complete up to the
            # replan boundary, marked unfinished, no temp litter.
            state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertFalse(state["finished"])
            self.assertEqual(state["loop"]["version"], 1)
            last = state["loop"]["decision_history"][-1]
            self.assertEqual(last["decision"], "replan")
            self.assertEqual(last["branch_ids"], ["node-1"])
            self.assertEqual(state["judge"]["replans_used"], 1)
            self.assertEqual(
                state["judge"]["replans_by_branch"], {"node-1": 1}
            )
            branches = {b["branch_id"]: b for b in state["branches"]}
            branch = branches["node-1"]
            self.assertEqual(branch["state"], "failed")
            self.assertEqual(branch["replans_used"], 1)
            self.assertEqual(branch["members"], [[1, "node-1"]])
            self.assertNotEqual(branch["detail"], "")
            self.assertFalse(
                (state_path.parent / "run_state.json.tmp").exists()
            )


if __name__ == "__main__":
    unittest.main()
