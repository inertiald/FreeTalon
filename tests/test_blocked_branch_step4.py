"""BACKLOG #167 step 4: the substitution record.

When a blocked branch is answered by substituting a different node
for the blocked one — not by un-parking or repairing the original —
the substitution is a first-class, durable fact: what was blocked,
what replaced it, why, and which branch it answers. These tests
pin: (a) the record is stamped at delta acceptance into the plan
metadata and mirrored into the answered branch's run_state record,
and survives a kill + resume cycle intact; (b) the judge's branch
accounting credits the substituted work to the branch it answers —
the re-plan charge lands on that branch, the stand-in joins its
members, and no orphan branch appears under the stand-in's own id;
(c) a run with no substitutions behaves exactly as before; and the
design §5 enforcement pair — validate_delta_plan rejects a declared
stand-in without a complete record (naming the missing fields), and
a clause served only by an active non-production stand-in counts
as unverified (the verdict caps at PARTIAL) until the original is
restored, when the record reads ``replaced`` and ordinary
verification resumes.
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

from freetalon.orchestrator.contract_clauses import (
    CLAUSES_METADATA_KEY,
    clause_states,
    clauses_from_metadata,
)
from freetalon.orchestrator.judge import Judge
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
from freetalon.orchestrator.substitutions import (
    SUBSTITUTIONS_METADATA_KEY,
    substitutions_from_metadata,
)
from freetalon.orchestrator.tool_registry import ToolRegistry, register_default_claws

_CLAUSE_ID = "C01-local-service"
_CLAUSE = {
    "id": _CLAUSE_ID,
    "heading": "Local service",
    "text": "## Local service\nThe service answers locally.",
    "declared_files": [],
    "method_surface": False,
}


def _no_replanner(brief):
    raise RuntimeError("re-planner disabled in this test")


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
    return runner, store, registry, run_store


def _plan(plan_id, nodes, metadata=None):
    return ExecutionPlan(
        plan_id=plan_id,
        intent=TaskIntent(goal="test goal"),
        nodes=nodes,
        metadata=metadata or {},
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


def _declaration(**overrides):
    declaration = {
        "blocked_node_id": "svc",
        "original": "the hosted scoring service",
        "substitute": "a local in-process stub of the scoring service",
        "reversible": True,
        "cost": 0.0,
        "data_exposure_change": False,
        "functional_limits": ["no persistence across restarts"],
        "expires_when": {
            "kind": "on_unblock",
            "detail": "when the hosted service is reachable again",
        },
    }
    declaration.update(overrides)
    return declaration


def _standin_node(command="true", declaration=None, **kwargs):
    inputs = {"command": command}
    if declaration is not None:
        inputs["substitution"] = declaration
    return PlanNode(
        id="svc-local",
        objective="run the local stub instead of the hosted service",
        assigned_claw="bash",
        inputs=inputs,
        criteria=[{"type": "exit_code", "equals": 0}],
        hypothesis="the stub exits zero",
        responds_to="svc",
        **kwargs,
    )


def _svc_plan(plan_id="plan-sub", with_clauses=False):
    svc_inputs = {"command": "exit 1"}
    if with_clauses:
        svc_inputs["clauses"] = {"implements": [_CLAUSE_ID], "verifies": []}
    metadata = {CLAUSES_METADATA_KEY: [dict(_CLAUSE)]} if with_clauses else {}
    return _plan(
        plan_id,
        [
            _bash_node("solo", "true"),
            PlanNode(
                id="svc",
                objective="call the hosted scoring service",
                assigned_claw="bash",
                inputs=svc_inputs,
                criteria=[{"type": "exit_code", "equals": 0}],
                hypothesis="the service call exits zero",
            ),
        ],
        metadata=metadata,
    )


class TestSubstitutionDeclarationValidation(unittest.TestCase):
    """Design §5, enforcement point 1: no record, no stand-in."""

    def _brief(self):
        return {
            "failed_nodes": [
                {
                    "id": "svc",
                    "objective": "call the hosted scoring service",
                    "assigned_claw": "bash",
                    "hypothesis": "the service call exits zero",
                    "inputs": {"command": "exit 1"},
                }
            ]
        }

    def test_incomplete_declaration_rejected_naming_missing_fields(self):
        judge = Judge(RunBudget(max_replans=3))
        node = _standin_node(declaration={"blocked_node_id": "svc"})
        error = judge.validate_delta_plan(self._brief(), [node])
        self.assertIsNotNone(error)
        self.assertIn("without a complete substitution record", error)
        for field_name in (
            "original",
            "substitute",
            "reversible",
            "cost",
            "data_exposure_change",
            "functional_limits",
            "expires_when",
        ):
            self.assertIn(field_name, error)

    def test_spending_standin_is_never_a_substitution(self):
        judge = Judge(RunBudget(max_replans=3))
        node = _standin_node(declaration=_declaration(cost=25.0))
        error = judge.validate_delta_plan(self._brief(), [node])
        self.assertIsNotNone(error)
        self.assertIn("spends money", error)
        self.assertIn("parks at its gate", error)

    def test_standin_for_a_node_the_brief_does_not_carry_is_rejected(self):
        judge = Judge(RunBudget(max_replans=3))
        node = _standin_node(
            declaration=_declaration(blocked_node_id="other")
        )
        error = judge.validate_delta_plan(self._brief(), [node])
        self.assertIsNotNone(error)
        self.assertIn("blocked_node_id 'other'", error)

    def test_binding_mismatch_is_rejected(self):
        judge = Judge(RunBudget(max_replans=3))
        node = _standin_node(declaration=_declaration())
        node.responds_to = "different-node"
        error = judge.validate_delta_plan(self._brief(), [node])
        self.assertIsNotNone(error)
        self.assertIn("responds_to", error)

    def test_complete_declaration_and_ordinary_delta_pass(self):
        judge = Judge(RunBudget(max_replans=3))
        node = _standin_node(declaration=_declaration())
        self.assertIsNone(judge.validate_delta_plan(self._brief(), [node]))
        ordinary = _bash_node("svc-fix", "true", responds_to="svc")
        self.assertIsNone(
            judge.validate_delta_plan(self._brief(), [ordinary])
        )


class TestSubstitutionRecordLands(unittest.TestCase):
    """(a) + (b): the record lands, credited to the answered branch."""

    def test_record_stamped_mirrored_and_credited(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner, store, _, run_store = _make_runner(tmp)
            plan = _svc_plan()
            store.save(plan)
            contract = GoalContract(
                objective="test goal", budget=RunBudget(max_replans=3)
            )

            def replan_fn(brief):
                return [_standin_node(declaration=_declaration())]

            result = runner.run_plan(plan, contract, replan_fn=replan_fn)
            self.assertEqual(result.goal_verdict, "PASS")
            self.assertEqual(result.plan.status, PlanStatus.COMPLETED)

            records = substitutions_from_metadata(result.plan.metadata)
            self.assertEqual(len(records), 1)
            record = records[0]
            # build_execution_plan normalizes delta node ids; the
            # record names the id the stand-in runs under.
            self.assertEqual(record["id"], "sub-2-node-1")
            self.assertEqual(record["node_id"], "node-1")
            self.assertEqual(record["blocked_node_id"], "svc")
            self.assertEqual(record["branch_id"], "svc")
            self.assertEqual(record["original"], "the hosted scoring service")
            self.assertEqual(
                record["substitute"],
                "a local in-process stub of the scoring service",
            )
            # No reason was declared: the loop stamped the blocked
            # node's own recorded cause (its failure error).
            self.assertTrue(record["reason"])
            self.assertIn("exit", record["reason"])
            self.assertEqual(record["recorded_by"], "loop")
            self.assertTrue(record["recorded_at"])
            self.assertEqual(record["status"], "active")
            self.assertEqual(record["production_allowed"], False)
            self.assertEqual(record["cost"], 0.0)
            self.assertEqual(record["reversible"], True)
            self.assertEqual(record["data_exposure_change"], False)
            self.assertEqual(
                record["functional_limits"], ["no persistence across restarts"]
            )
            self.assertEqual(
                record["expires_when"],
                {
                    "kind": "on_unblock",
                    "detail": "when the hosted service is reachable again",
                },
            )
            self.assertEqual(record["plan_version"], 2)

            state = run_store.read_run_state(result.run_id)
            self.assertIsNotNone(state)
            self.assertTrue(state["finished"])
            branches = {b["branch_id"]: b for b in state["branches"]}
            # No orphan branch under the stand-in's own id: the
            # substituted work is accounted to the branch it answers.
            self.assertEqual(set(branches), {"solo", "svc"})
            branch = branches["svc"]
            self.assertEqual(branch["state"], "completed")
            self.assertEqual(branch["substitutions"], [record])
            self.assertIn([1, "svc"], branch["members"])
            self.assertIn([2, "node-1"], branch["members"])
            # The re-plan was charged once, to the answered branch —
            # no double count under the stand-in's own key.
            self.assertEqual(branch["replans_used"], 1)
            self.assertEqual(state["judge"]["replans_by_branch"], {"svc": 1})
            self.assertEqual(branches["solo"]["substitutions"], [])

            summary = Path(result.summary_path).read_text(encoding="utf-8")
            self.assertIn("## Substitutions", summary)
            self.assertIn("node-1", summary)
            self.assertIn("stands in for `svc`", summary)
            self.assertIn("no persistence across restarts", summary)


class TestSubstitutionVerdictCap(unittest.TestCase):
    """Design §5, enforcement point 2: a live stand-in caps the verdict."""

    def test_clause_served_only_by_standin_counts_unverified(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner, store, _, run_store = _make_runner(tmp)
            plan = _svc_plan(plan_id="plan-sub-cap", with_clauses=True)
            store.save(plan)
            contract = GoalContract(
                objective="test goal", budget=RunBudget(max_replans=3)
            )

            def replan_fn(brief):
                standin = _standin_node(
                    command="printf stub > svc_impl.py",
                    declaration=_declaration(),
                )
                standin.inputs["clauses"] = {
                    "implements": [_CLAUSE_ID],
                    "verifies": [_CLAUSE_ID],
                }
                return [standin]

            result = runner.run_plan(plan, contract, replan_fn=replan_fn)
            # The stand-in's own work completed and, judged by the
            # ordinary clause machinery alone, the clause stands
            # verified — the stand-in implemented and verified it
            # and its measurement passed.
            self.assertTrue(
                all(
                    node.status == PlanStatus.COMPLETED
                    for node in result.plan.nodes
                )
            )
            clauses = clauses_from_metadata(result.plan.metadata)
            states = clause_states(clauses, result.plan.nodes, [], None)
            self.assertEqual(states[_CLAUSE_ID]["state"], "verified")
            # But the clause is served only by the active stand-in,
            # so at goal evaluation it counts unverified and the
            # run caps at PARTIAL. (The terminal plan status then
            # follows the verdict under the #90 reconciliation —
            # FAILED is PARTIAL's label, not an execution failure.)
            self.assertEqual(result.goal_verdict, "PARTIAL")
            self.assertIn(
                f"unverified: {_CLAUSE_ID}", result.goal_detail
            )
            records = substitutions_from_metadata(result.plan.metadata)
            self.assertEqual(records[0]["status"], "active")
            summary = Path(result.summary_path).read_text(encoding="utf-8")
            self.assertIn("## Substitutions", summary)
            self.assertIn("no persistence across restarts", summary)

    def test_original_restored_marks_replaced_and_verifies(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner, store, _, run_store = _make_runner(tmp)
            plan = _svc_plan(plan_id="plan-sub-replaced", with_clauses=True)
            store.save(plan)
            contract = GoalContract(
                objective="test goal", budget=RunBudget(max_replans=3)
            )

            def replan_fn(brief):
                if brief["plan_version"] == 1:
                    standin = _standin_node(
                        command="printf stub > svc_impl.py",
                        declaration=_declaration(),
                    )
                    standin.inputs["clauses"] = {
                        "implements": [_CLAUSE_ID],
                        "verifies": [_CLAUSE_ID],
                    }
                    # A second, unrelated informative failure in the
                    # same delta keeps the run going to a third
                    # version, where the original is restored.
                    wobble = _bash_node("wobble", "exit 3")
                    return [standin, wobble]
                restored = _bash_node(
                    "svc-real",
                    "printf real > svc_impl.py",
                    responds_to="svc",
                )
                restored.inputs["clauses"] = {
                    "implements": [_CLAUSE_ID],
                    "verifies": [_CLAUSE_ID],
                }
                return [restored]

            result = runner.run_plan(plan, contract, replan_fn=replan_fn)
            self.assertEqual(result.goal_verdict, "PASS")
            records = substitutions_from_metadata(result.plan.metadata)
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0]["status"], "replaced")

            state = run_store.read_run_state(result.run_id)
            branches = {b["branch_id"]: b for b in state["branches"]}
            mirrored = branches["svc"]["substitutions"]
            self.assertEqual(len(mirrored), 1)
            self.assertEqual(mirrored[0]["status"], "replaced")
            self.assertIn([3, "node-1"], branches["svc"]["members"])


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
marker = root / "standin-ran"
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
    plan_id="plan-sub-kill",
    intent=TaskIntent(goal="test goal"),
    nodes=[
        PlanNode(
            id="svc",
            objective="call the hosted scoring service",
            assigned_claw="bash",
            inputs={"command": "exit 1"},
            criteria=[{"type": "exit_code", "equals": 0}],
            hypothesis="the service call exits zero",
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
            id="svc-local",
            objective="run the local stub instead of the hosted service",
            assigned_claw="bash",
            inputs={
                "command": (
                    f"test -f {marker} || "
                    f"(touch {marker}; sleep 30)"
                ),
                "substitution": {
                    "blocked_node_id": "svc",
                    "original": "the hosted scoring service",
                    "substitute": "a local in-process stub",
                    "reversible": True,
                    "cost": 0.0,
                    "data_exposure_change": False,
                    "functional_limits": ["no persistence across restarts"],
                    "expires_when": {
                        "kind": "on_unblock",
                        "detail": "when the hosted service is reachable again",
                    },
                },
            },
            criteria=[{"type": "exit_code", "equals": 0}],
            hypothesis="the stub exits zero",
            responds_to="svc",
        )
    ]


runner.run_plan(plan, contract, run_id="run-sub-kill", replan_fn=replan_fn)
'''


class TestSubstitutionSurvivesKillAndResume(unittest.TestCase):
    """(a): the record is durable across a process kill + resume."""

    def test_record_intact_after_kill_and_resume(self):
        repo_root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            driver = Path(tmp) / "sub_kill_driver.py"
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
            run_dir = Path(tmp) / "runs" / "run-sub-kill"
            v2_path = run_dir / "plan-v002.json"
            state_path = run_dir / "run_state.json"
            try:
                deadline = time.time() + 60
                seen_record = False
                while time.time() < deadline:
                    if proc.poll() is not None:
                        break
                    if v2_path.exists():
                        try:
                            v2 = json.loads(v2_path.read_text(encoding="utf-8"))
                        except json.JSONDecodeError:
                            v2 = None
                        if v2 and (v2.get("metadata") or {}).get(
                            SUBSTITUTIONS_METADATA_KEY
                        ):
                            seen_record = True
                            break
                    time.sleep(0.25)
                self.assertTrue(
                    seen_record,
                    "driver never stamped the substitution into v2",
                )
            finally:
                if proc.poll() is None:
                    os.killpg(proc.pid, signal.SIGKILL)
                proc.wait(timeout=30)

            # Killed mid-v2: the run record is unfinished, and the
            # substitution lives in the persisted v2 plan.
            state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertFalse(state["finished"])

            runner, store, _, run_store = _make_runner(tmp)
            contract = GoalContract(
                objective="test goal", budget=RunBudget(max_replans=3)
            )
            result = runner.resume_run(
                "run-sub-kill",
                "plan-sub-kill",
                contract,
                replan_fn=_no_replanner,
            )
            self.assertEqual(result.goal_verdict, "PASS")

            records = substitutions_from_metadata(result.plan.metadata)
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0]["id"], "sub-2-node-1")
            self.assertEqual(records[0]["blocked_node_id"], "svc")
            self.assertEqual(records[0]["status"], "active")

            state = run_store.read_run_state("run-sub-kill")
            self.assertTrue(state["finished"])
            branches = {b["branch_id"]: b for b in state["branches"]}
            self.assertEqual(set(branches), {"svc"})
            mirrored = branches["svc"]["substitutions"]
            self.assertEqual(len(mirrored), 1)
            self.assertEqual(mirrored[0]["id"], "sub-2-node-1")
            self.assertEqual(mirrored[0]["node_id"], "node-1")
            self.assertEqual(mirrored[0]["blocked_node_id"], "svc")
            self.assertEqual(mirrored[0]["branch_id"], "svc")
            self.assertEqual(mirrored[0]["status"], "active")


class TestNoSubstitutionUnchanged(unittest.TestCase):
    """(c): a run with no substitutions behaves exactly as before."""

    def test_plain_repair_run_leaves_no_substitution_trace(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner, store, _, run_store = _make_runner(tmp)
            plan = _svc_plan(plan_id="plan-nosub")
            store.save(plan)
            contract = GoalContract(
                objective="test goal", budget=RunBudget(max_replans=3)
            )

            def replan_fn(brief):
                return [_bash_node("svc-fix", "true", responds_to="svc")]

            result = runner.run_plan(plan, contract, replan_fn=replan_fn)
            self.assertEqual(result.goal_verdict, "PASS")
            self.assertNotIn(
                SUBSTITUTIONS_METADATA_KEY, result.plan.metadata or {}
            )
            state = run_store.read_run_state(result.run_id)
            for branch in state["branches"]:
                self.assertEqual(branch["substitutions"], [])
            summary = Path(result.summary_path).read_text(encoding="utf-8")
            self.assertNotIn("## Substitutions", summary)


if __name__ == "__main__":
    unittest.main()
