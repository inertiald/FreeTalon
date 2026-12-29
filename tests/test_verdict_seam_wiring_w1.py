"""QUEUE W slice W1: verdict_seam_resolution reachability wiring.

Before W1, the calibrated pass at
freetalon/screening/failure_visibility.py:548
(verdict_seam_resolution, routed from completion_verdict_for_record
at :387) had NO production caller: the held-out driver
(tools/heldout/_heldout_common.write_run_record) populated only
failure_record_fragment + label_flag_for_record, and the loop's
production verdict path (LoopRunner._finish_run -> _evaluate_goal
-> PlanStatus reconciliation) never called it. A process-terminal
run like run 224 (escalation timeout_retries_exhausted, no clause
failed, clauses unverified because their verifier node timed out)
therefore ended INCONCLUSIVE even when a scoped contract-probe pass
over the shipped tree stood green.

W1 wires _finish_run: on a process-terminal INCONCLUSIVE verdict
with contract clauses and a shipped-tree root
(plan.metadata["repo_root"]), the seam resolution runs -- its
default verification pass is the terminal scoped contract probes
over the shipped tree (contract_clauses.run_contract_probes, no
model call) -- and a verified PASS/FAIL/PARTIAL becomes the run's
criteria verdict. No tree root, no clauses, or a gate-unresolved
finish leaves the verdict exactly as before.
"""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path

from freetalon.orchestrator.loop import LoopRunner
from freetalon.orchestrator.models import (
    ExecutionPlan,
    GoalContract,
    PlanNode,
    PlanStatus,
    TaskIntent,
)
from freetalon.orchestrator.run_store import RunStore
from freetalon.orchestrator.state_store import ExecutionPlanStateStore
from freetalon.orchestrator.tool_registry import ToolRegistry, register_default_claws

CLAUSES = [
    {"id": "W1C1", "heading": "artifact present",
     "declared_files": ["artifact.txt"]},
]

ESCALATION = (
    "timed-out nodes exhausted their retries "
    "(timeout_retries_exhausted)"
)


def _make_runner(tmpdir):
    store = ExecutionPlanStateStore(db_path=Path(tmpdir) / "state.db")
    registry = ToolRegistry(strict=True)
    register_default_claws(registry)
    run_store = RunStore(Path(tmpdir) / "runs")
    return LoopRunner(store, registry, run_store=run_store), store


def _plan(tree: Path | None) -> ExecutionPlan:
    metadata: dict = {"contract_clauses": CLAUSES}
    if tree is not None:
        metadata["repo_root"] = str(tree)
    return ExecutionPlan(
        plan_id="plan-w1",
        intent=TaskIntent(goal="w1 seam demo"),
        nodes=[
            PlanNode(
                id="impl-W1C1", objective="implement",
                assigned_claw="scaffold",
                inputs={"clauses": {"implements": ["W1C1"],
                                    "verifies": []}},
                status=PlanStatus.COMPLETED,
                criteria=[{"type": "file_exists"}],
            ),
        ],
        metadata=metadata,
    )


def _finish(runner, store, plan, run_id="run-w1"):
    contract = GoalContract(objective="w1 seam demo")
    runner._run_store.run_dir(run_id).mkdir(parents=True, exist_ok=True)
    store.save(plan)
    return runner._finish_run(
        run_id, plan, contract,
        version=1, attempts=[], decision_history=[],
        escalation=ESCALATION,
        started=time.monotonic(),
        started_at="2026-12-29T00:00:00-08:00",
    )


class VerdictSeamWiringW1Tests(unittest.TestCase):
    def test_terminal_inconclusive_with_green_tree_completes(self):
        # Run-224 shape: process-terminal escalation, no clause
        # failed, clause unverified (its verifier never ran), but
        # the shipped tree's scoped contract probes stand green.
        # The seam must be reached and its PASS must complete.
        with tempfile.TemporaryDirectory() as tmp:
            tree = Path(tmp) / "tree"
            tree.mkdir()
            (tree / "artifact.txt").write_text("ok\n")
            runner, store = _make_runner(tmp)
            result = _finish(runner, store, _plan(tree))
            self.assertEqual(result.goal_verdict, "PASS")
            self.assertEqual(result.plan.status, PlanStatus.COMPLETED)
            self.assertIn("verdict seam", result.goal_detail)

    def test_terminal_inconclusive_with_failing_tree_fails(self):
        # A verification FAIL over the shipped tree is a real
        # not-PASS: failed-clause evidence, not an inconclusive cap.
        with tempfile.TemporaryDirectory() as tmp:
            tree = Path(tmp) / "tree"
            tree.mkdir()  # artifact.txt deliberately absent
            runner, store = _make_runner(tmp)
            result = _finish(runner, store, _plan(tree))
            self.assertEqual(result.goal_verdict, "FAIL")
            self.assertEqual(result.plan.status, PlanStatus.FAILED)

    def test_terminal_inconclusive_without_tree_is_unchanged(self):
        # No shipped-tree root: the seam cannot run and the
        # standing INCONCLUSIVE verdict is untouched (pinning).
        with tempfile.TemporaryDirectory() as tmp:
            runner, store = _make_runner(tmp)
            result = _finish(runner, store, _plan(None))
            self.assertEqual(result.goal_verdict, "INCONCLUSIVE")
            self.assertEqual(
                result.plan.status, PlanStatus.INCONCLUSIVE)


if __name__ == "__main__":
    unittest.main()
