"""BACKLOG #167 step 3: generalized resume with reconciliation.

The resume re-enters a run from its persisted run_state.json alone:
the judge and the loop's bookkeeping are restored (no version
reset, no fresh budget), the record is reconciled against what is
actually on disk (gate packets, plan version files, the workspace
tree), and each parked branch's resume condition is checked.
These tests pin: (a) a gate-parked run whose packet is approved on
disk resumes, the branch proceeds, the run completes, and
run_state.json is refreshed at the end; (b) disk contradicting the
record in both directions — a completed node's file deleted, an
un-run node's file planted — is corrected from disk evidence;
(c) resuming a fully completed run is a no-op that changes
nothing; (d) the denial finish refreshes run_state.json too (the
step-2 known limit this step closes); (e) an external-input park
un-parks only on a recorded decision, never on silence.
"""

import tempfile
import unittest
from pathlib import Path

from freetalon.orchestrator.gates import GateStore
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


def _flash_plan(tmp, plan_id="plan-resume"):
    """solo + prep2 complete; flash parks at its gate; after waits."""
    flash_inputs = {
        "action": "flash_ecu",
        "file": f"{tmp}/tune.bin",
        "risk": "brick",
    }
    return _plan(
        plan_id,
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


def _flash_contract():
    return GoalContract(
        objective="test goal",
        success_measures=[
            SuccessMeasure(name="flashed", metric="flashed", op=">=", value=1)
        ],
        budget=RunBudget(max_replans=1),
    )


def _register_flash(registry, calls):
    async def flash_handler(inputs):
        calls.append("flash")
        return {"status": "success", "metrics": {"flashed": 1}}

    registry.register("flash_ecu", flash_handler)


def _resume_entries(state):
    return [
        entry
        for entry in state["loop"]["decision_history"]
        if entry.get("decision") == "resume"
    ]


class TestResumeApprovedGate(unittest.TestCase):
    def test_approved_park_resumes_branch_and_refreshes_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner, store, registry, run_store, gates = _make_runner(
                tmp, with_gates=True
            )
            calls: list[str] = []
            _register_flash(registry, calls)
            plan = _flash_plan(tmp)
            store.save(plan)
            contract = _flash_contract()
            result = runner.run_plan(plan, contract, replan_fn=_no_replanner)
            self.assertEqual(calls, [])
            self.assertIn("awaiting approval", result.escalation or "")
            state_before = run_store.read_run_state(result.run_id)
            self.assertEqual(state_before["version"], 1)

            packet = gates.list_for_run(result.run_id)[-1]
            gates.decide(packet.packet_id, "approve", "pat")

            resumed = runner.resume_run(
                result.run_id, plan.plan_id, contract, replan_fn=_no_replanner
            )
            # The branch proceeded: the gated node ran, its waiting
            # dependent ran, and the run completed — as a
            # continuation version, not a restart.
            self.assertEqual(calls, ["flash"])
            self.assertEqual(resumed.goal_verdict, "PASS")
            self.assertEqual(resumed.plan_versions, 2)
            final_plan = store.load(plan.plan_id)
            by_id = final_plan.node_map()
            self.assertEqual(by_id["flash"].status, PlanStatus.COMPLETED)
            self.assertEqual(by_id["after"].status, PlanStatus.COMPLETED)
            # Completed branches were not re-executed: solo's
            # measurement still belongs to version 1, flash's to 2.
            self.assertEqual(by_id["solo"].measurement["plan_version"], 1)
            self.assertEqual(by_id["flash"].measurement["plan_version"], 2)

            # run_state.json refreshed at the resume's finish.
            state = run_store.read_run_state(result.run_id)
            self.assertTrue(state["finished"])
            self.assertEqual(state["version"], 2)
            branches = {b["branch_id"]: b for b in state["branches"]}
            self.assertEqual(branches["prep2"]["state"], "completed")
            self.assertEqual(branches["prep2"]["cause"], "")
            entries = _resume_entries(state)
            self.assertEqual(len(entries), 1)
            self.assertEqual(entries[0]["version"], 2)
            self.assertIn("flash", entries[0]["reason"])


class TestResumeReconcilesDisk(unittest.TestCase):
    def test_disk_contradictions_are_corrected_from_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner, store, registry, run_store, gates = _make_runner(
                tmp, with_gates=True
            )
            calls: list[str] = []
            _register_flash(registry, calls)
            made = Path(tmp) / "made.txt"
            keep = Path(tmp) / "keep.txt"
            late = Path(tmp) / "late.txt"
            plan = _plan(
                "plan-reconcile",
                [
                    PlanNode(
                        id="gen",
                        objective="write made.txt",
                        assigned_claw="bash",
                        inputs={"command": f"printf v1 > {made}"},
                        criteria=[{"type": "file_exists", "path": str(made)}],
                    ),
                    PlanNode(
                        id="keep",
                        objective="write keep.txt",
                        assigned_claw="bash",
                        inputs={"command": f"printf keep > {keep}"},
                        criteria=[{"type": "file_exists", "path": str(keep)}],
                    ),
                    _bash_node("prep2", "true"),
                    PlanNode(
                        id="flash",
                        objective="flash the ECU with the tune file",
                        assigned_claw="flash_ecu",
                        inputs={
                            "action": "flash_ecu",
                            "file": f"{tmp}/tune.bin",
                            "risk": "brick",
                        },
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
                    PlanNode(
                        id="late",
                        objective="write late.txt",
                        assigned_claw="scaffold",
                        inputs={
                            "file_path": str(late),
                            "content": "late = True\n",
                        },
                        criteria=[{"type": "file_exists"}],
                        depends_on=["flash"],
                    ),
                ],
            )
            store.save(plan)
            contract = _flash_contract()
            result = runner.run_plan(plan, contract, replan_fn=_no_replanner)
            self.assertIn("awaiting approval", result.escalation or "")
            self.assertTrue(made.exists())
            self.assertTrue(keep.exists())
            self.assertFalse(late.exists())

            # While the run sits parked, the disk changes both ways:
            # a completed node's product vanishes, and a file the
            # record says was never produced appears.
            made.unlink()
            late.write_text("planted by hand\n", encoding="utf-8")

            packet = gates.list_for_run(result.run_id)[-1]
            gates.decide(packet.packet_id, "approve", "pat")
            resumed = runner.resume_run(
                result.run_id, plan.plan_id, contract, replan_fn=_no_replanner
            )
            self.assertEqual(resumed.goal_verdict, "PASS")

            # The vanished product was re-made by re-running its
            # node; the untouched sibling was not re-run.
            self.assertTrue(made.exists())
            final_plan = store.load(plan.plan_id)
            by_id = final_plan.node_map()
            self.assertEqual(by_id["gen"].measurement["plan_version"], 2)
            self.assertEqual(by_id["keep"].measurement["plan_version"], 1)
            # The planted file was recorded, not trusted: late
            # still ran, and its content is the node's own now.
            self.assertEqual(by_id["late"].status, PlanStatus.COMPLETED)
            self.assertEqual(late.read_text(encoding="utf-8"), "late = True\n")

            state = run_store.read_run_state(result.run_id)
            entries = _resume_entries(state)
            self.assertEqual(len(entries), 1)
            notes = entries[0].get("reconciliation") or []
            self.assertTrue(
                any("gen" in note and "missing" in note for note in notes),
                notes,
            )
            self.assertTrue(
                any(
                    "late" in note and "present on disk anyway" in note
                    for note in notes
                ),
                notes,
            )


class TestResumeCompletedRunIsNoOp(unittest.TestCase):
    def test_finished_run_refuses_and_changes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner, store, _, run_store, _ = _make_runner(tmp)
            plan = _plan("plan-done", [_bash_node("node-1", "true")])
            store.save(plan)
            contract = GoalContract(
                objective="test goal", budget=RunBudget(max_replans=1)
            )
            result = runner.run_plan(plan, contract, replan_fn=_no_replanner)
            self.assertEqual(result.goal_verdict, "PASS")

            run_dir = run_store.run_dir(result.run_id)
            state_path = run_dir / "run_state.json"
            bytes_before = state_path.read_bytes()
            files_before = sorted(p.name for p in run_dir.iterdir())

            with self.assertRaises(ValueError) as caught:
                runner.resume_run(
                    result.run_id,
                    plan.plan_id,
                    contract,
                    replan_fn=_no_replanner,
                )
            self.assertIn("already finished", str(caught.exception))
            self.assertEqual(state_path.read_bytes(), bytes_before)
            self.assertEqual(
                sorted(p.name for p in run_dir.iterdir()), files_before
            )


class TestResumeDeniedGateRefreshesState(unittest.TestCase):
    def test_denial_finish_rewrites_run_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner, store, registry, run_store, gates = _make_runner(
                tmp, with_gates=True
            )
            calls: list[str] = []
            _register_flash(registry, calls)
            plan = _flash_plan(tmp)
            store.save(plan)
            contract = _flash_contract()
            result = runner.run_plan(plan, contract, replan_fn=_no_replanner)
            self.assertIn("awaiting approval", result.escalation or "")
            history_before = len(
                run_store.read_run_state(result.run_id)["loop"][
                    "decision_history"
                ]
            )

            packet = gates.list_for_run(result.run_id)[-1]
            gates.decide(packet.packet_id, "deny", "pat")
            resumed = runner.resume_run(
                result.run_id, plan.plan_id, contract, replan_fn=_no_replanner
            )
            self.assertEqual(calls, [])
            self.assertIn("gate denied by pat", resumed.escalation or "")
            final_plan = store.load(plan.plan_id)
            self.assertEqual(
                final_plan.node_map()["flash"].status, PlanStatus.FAILED
            )

            state = run_store.read_run_state(result.run_id)
            self.assertTrue(state["finished"])
            history = state["loop"]["decision_history"]
            self.assertEqual(len(history), history_before + 2)
            self.assertEqual(history[-1]["decision"], "escalate")
            self.assertEqual(history[-1]["failure_class"], "gate_denied")
            branches = {b["branch_id"]: b for b in state["branches"]}
            self.assertEqual(branches["prep2"]["cause"], "gate_denied")


class TestResumeExternalInputPark(unittest.TestCase):
    def _parked_input_run(self, tmp):
        """A run_state written the way step 2 leaves an input park:
        built directly, so the resume is exercised from the record
        alone."""
        runner, store, _, run_store, _ = _make_runner(tmp)
        solo = _bash_node("solo", "true")
        solo.status = PlanStatus.COMPLETED
        solo.measurement = {
            "node_id": "solo",
            "verdict": "pass",
            "detail": "ok",
            "plan_version": 1,
        }
        waiter = _bash_node("waiter", "true")
        waiter.status = PlanStatus.PARKED
        waiter.park_reason = "waiting on the operator-supplied API token"
        useit = _bash_node("useit", "true", depends_on=["waiter"])
        useit.status = PlanStatus.WAITING
        useit.park_reason = "waiting on the operator-supplied API token"
        plan = _plan("plan-input", [solo, waiter, useit])
        plan.status = PlanStatus.PARKED
        store.save(plan)
        run_id = "run-input-park"
        judge = Judge(RunBudget(max_replans=1))
        run_store.write_run_state(
            run_id,
            {
                "schema": 1,
                "run_id": run_id,
                "plan_id": plan.plan_id,
                "written_at": "2026-12-12T00:00:00+00:00",
                "started_at": "2026-12-12T00:00:00+00:00",
                "finished": True,
                "version": 1,
                "judge": judge.snapshot_state(),
                "loop": {
                    "version": 1,
                    "repair_candidate_versions": [],
                    "attempts": [],
                    "decision_history": [
                        {
                            "version": 1,
                            "decision": "escalate",
                            "reason": (
                                "branch parked on external input: waiter"
                            ),
                            "failure_class": "external_input",
                            "branch_id": "waiter",
                            "branch_ids": ["waiter"],
                        }
                    ],
                    "version_outcomes": {},
                    "version_probe_results": {},
                    "declared_targets_all": [],
                },
                "branches": [
                    {
                        "branch_id": "solo",
                        "root_node_id": "solo",
                        "members": [[1, "solo"]],
                        "state": "completed",
                        "cause": "",
                        "detail": "",
                        "replans_used": 0,
                        "nodes_by_status": {"completed": ["solo"]},
                        "parks": [],
                    },
                    {
                        "branch_id": "waiter",
                        "root_node_id": "waiter",
                        "members": [[1, "waiter"], [1, "useit"]],
                        "state": "parked",
                        "cause": "external_input",
                        "detail": "branch parked on external input: waiter",
                        "replans_used": 0,
                        "nodes_by_status": {
                            "parked": ["waiter"],
                            "waiting": ["useit"],
                        },
                        "parks": [
                            {
                                "node_id": "waiter",
                                "state": "parked",
                                "cause": "external_input",
                                "first_seen_at": "2026-12-12T00:00:00+00:00",
                                "parked_at": "2026-12-12T00:00:00+00:00",
                                "plan_version": 1,
                                "needed_from": "operator",
                                "needed_what": (
                                    "the operator-supplied API token"
                                ),
                                "resume_ref": None,
                                "inputs_hash": None,
                            }
                        ],
                    },
                ],
            },
        )
        contract = GoalContract(
            objective="test goal", budget=RunBudget(max_replans=1)
        )
        return runner, store, run_store, plan, contract, run_id

    def test_input_park_needs_a_recorded_decision(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner, store, run_store, plan, contract, run_id = (
                self._parked_input_run(tmp)
            )
            # Silence is not an input: no decision, no resume.
            with self.assertRaises(ValueError) as caught:
                runner.resume_run(
                    run_id, plan.plan_id, contract, replan_fn=_no_replanner
                )
            self.assertIn("cannot resume yet", str(caught.exception))
            parked_plan = store.load(plan.plan_id)
            self.assertEqual(
                parked_plan.node_map()["waiter"].status, PlanStatus.PARKED
            )

            resumed = runner.resume_run(
                run_id,
                plan.plan_id,
                contract,
                replan_fn=_no_replanner,
                input_decisions={
                    "waiter": {
                        "decided_by": "pat",
                        "note": "token supplied out of band",
                    }
                },
            )
            self.assertEqual(resumed.goal_verdict, "PASS")
            final_plan = store.load(plan.plan_id)
            by_id = final_plan.node_map()
            self.assertEqual(by_id["waiter"].status, PlanStatus.COMPLETED)
            self.assertEqual(by_id["useit"].status, PlanStatus.COMPLETED)
            # The completed sibling was not re-executed.
            self.assertEqual(by_id["solo"].measurement["plan_version"], 1)

            state = run_store.read_run_state(run_id)
            self.assertTrue(state["finished"])
            self.assertEqual(state["version"], 2)
            entries = _resume_entries(state)
            self.assertEqual(len(entries), 1)
            recorded = entries[0]["input_decisions"]["waiter"]
            self.assertEqual(recorded["decided_by"], "pat")
            self.assertEqual(recorded["note"], "token supplied out of band")


if __name__ == "__main__":
    unittest.main()
