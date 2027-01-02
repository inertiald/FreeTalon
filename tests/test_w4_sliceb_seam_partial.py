"""W4 Slice B: verdict seam on process-terminal PARTIAL + baseline probes.

Diagnosis (taskb-regression-diagnosis-2026-12-30.md, Slice B):

- Runs 236/240 ended PARTIAL (one clause failed in-loop, the rest
  verified/unverified) over a process-terminal escalation
  (timeout_retries_exhausted). LoopRunner._finish_run's W1 gate
  fired the verdict seam only on VERDICT_INCONCLUSIVE, so the seam
  was never reached: no loop.verdict_seam.* event in either audit
  log, and PARTIAL mapped straight to PlanStatus.FAILED over a
  17/17 external suite.
- Run 238 DID reach the seam (INCONCLUSIVE) and still got
  no_verdict_yet: the seam's probe pass produced no records for
  contract-C01-record-fields, contract-C02-clock-seam and
  contract-C04-persistence. Premise correction against the
  diagnosis text: those are the baseline CONTRACT.md clauses, not
  the change-request clauses -- they carry declared_files=[] and
  method_surface=false, and the existing notes live runner keys
  on the CHANGE_REQUEST.md identity, so run_contract_probes
  returned 17 records on run 238's shipped tree and none for
  these three.

Fixtures are preserved records: the clause list is run 238's
frozen contract_clauses (plan-v004.json metadata) and the notes
package is run 238's shipped tree (17/17, __main__.py present).
Run 236/240's shape is the same tree with __main__.py removed --
exactly the file C06's declared_files probe names missing.
"""

from __future__ import annotations

import json
import shutil
import tempfile
import time
import unittest
from pathlib import Path

from freetalon.orchestrator.contract_clauses import run_contract_probes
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
from freetalon.orchestrator.tool_registry import (
    ToolRegistry,
    register_default_claws,
)
from freetalon.screening.failure_visibility import verdict_seam_resolution

FIXTURES = Path(__file__).parent / "fixtures"
CLAUSES = json.loads(
    (FIXTURES / "w4_sliceb_clauses.json").read_text(encoding="utf-8")
)
BASELINE_IDS = [
    "contract-C01-record-fields",
    "contract-C02-clock-seam",
    "contract-C04-persistence",
]
CLEAN_17 = {"total": 17, "passed": 17, "failed_tests": [], "error_tests": []}
ESCALATION = (
    "timed-out nodes exhausted their retries "
    "(timeout_retries_exhausted); node-5 (run-wide re-plan "
    "budget spent (3 re-plans across the run))"
)


def _tree(tmp: str, *, with_main: bool = True) -> Path:
    tree = Path(tmp) / "tree"
    notes = tree / "freetalon" / "notes"
    notes.mkdir(parents=True)
    src = FIXTURES / "w4_sliceb_notes"
    for name in ("__init__.py", "store.py", "server.py"):
        shutil.copy(src / name, notes / name)
    if with_main:
        shutil.copy(src / "__main__.py", notes / "__main__.py")
    return tree


class BaselineClauseProbeTests(unittest.TestCase):
    def test_baseline_clauses_now_probed_and_green_on_run238_tree(self):
        with tempfile.TemporaryDirectory() as tmp:
            records = run_contract_probes(CLAUSES, _tree(tmp))
            for clause_id in BASELINE_IDS:
                mine = [r for r in records if r["clause_id"] == clause_id]
                self.assertTrue(mine, f"no probe records for {clause_id}")
                self.assertTrue(
                    all(r["ok"] for r in mine),
                    f"{clause_id} not green: {mine}",
                )

    def test_baseline_probes_fail_on_a_tree_without_notes_store(self):
        with tempfile.TemporaryDirectory() as tmp:
            tree = Path(tmp) / "tree"
            (tree / "freetalon" / "notes").mkdir(parents=True)
            records = run_contract_probes(CLAUSES, tree)
            for clause_id in BASELINE_IDS:
                mine = [r for r in records if r["clause_id"] == clause_id]
                self.assertTrue(mine, f"no probe records for {clause_id}")
                self.assertFalse(any(r["ok"] for r in mine))


class SeamResolutionSliceBTests(unittest.TestCase):
    def test_run238_shape_seam_returns_pass(self):
        # INCONCLUSIVE, timeout classification, shipped v4 tree:
        # before Slice B this was no_verdict_yet (C01/C02/C04
        # unprobeable); the seam must now verdict PASS.
        with tempfile.TemporaryDirectory() as tmp:
            result = verdict_seam_resolution(
                CLEAN_17,
                criteria_verdict="INCONCLUSIVE",
                failure_classification="timeout_retries_exhausted",
                plan_status="PlanStatus.INCONCLUSIVE",
                shipped_tree_root=_tree(tmp),
                clauses=CLAUSES,
            )
            self.assertTrue(result["verification_invoked"])
            self.assertEqual(result["verdict_state"], "verified")
            self.assertEqual(result["criteria_verdict"], "PASS")
            self.assertEqual(result["verdict"], "COMPLETED")

    def test_run236_shape_partial_reaches_seam_and_fails_on_c06(self):
        # PARTIAL + process-terminal classification + a tree that
        # really lacks __main__.py: the seam is reached and C06 is
        # named. Superseded in part by the run-347 slice
        # (2027-01-02): this shape is exactly one uncovered
        # declared_files probe over a fully green external suite,
        # so seam proportionality resolves PARTIAL naming C06 --
        # not a PASS, and no longer a FAIL (run 347 was this shape
        # at 17/17 and FAILED was the mislabel).
        with tempfile.TemporaryDirectory() as tmp:
            result = verdict_seam_resolution(
                CLEAN_17,
                criteria_verdict="PARTIAL",
                failure_classification="timeout_retries_exhausted",
                plan_status="PlanStatus.FAILED",
                shipped_tree_root=_tree(tmp, with_main=False),
                clauses=CLAUSES,
            )
            self.assertTrue(result["verification_invoked"])
            self.assertEqual(result["verdict_state"], "verified")
            self.assertEqual(result["criteria_verdict"], "PARTIAL")
            self.assertEqual(
                result["seam_proportionality_clause"],
                "contract-C06-server-construction-server-py",
            )
            self.assertTrue(
                any(
                    "contract-C06-server-construction-server-py" in r
                    for r in result["verification_reasons"]
                ),
                result["verification_reasons"],
            )

    def test_partial_with_replan_budget_spent_is_process_terminal(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = verdict_seam_resolution(
                CLEAN_17,
                criteria_verdict="PARTIAL",
                failure_classification="replan_budget_spent",
                plan_status="PlanStatus.FAILED",
                shipped_tree_root=_tree(tmp),
                clauses=CLAUSES,
            )
            self.assertTrue(result["verification_invoked"])
            self.assertEqual(result["criteria_verdict"], "PASS")

    def test_partial_non_terminal_is_standing(self):
        # A PARTIAL with no process-terminal classification is a
        # standing verdict: the seam must not re-open it.
        with tempfile.TemporaryDirectory() as tmp:
            result = verdict_seam_resolution(
                CLEAN_17,
                criteria_verdict="PARTIAL",
                failure_classification="test-failure",
                plan_status="PlanStatus.FAILED",
                shipped_tree_root=_tree(tmp),
                clauses=CLAUSES,
            )
            self.assertFalse(result["verification_invoked"])
            self.assertEqual(result["verdict_state"], "standing")
            self.assertEqual(result["criteria_verdict"], "PARTIAL")


def _make_runner(tmpdir):
    store = ExecutionPlanStateStore(db_path=Path(tmpdir) / "state.db")
    registry = ToolRegistry(strict=True)
    register_default_claws(registry)
    run_store = RunStore(Path(tmpdir) / "runs")
    return LoopRunner(store, registry, run_store=run_store), store


def _partial_plan(tree: Path, probe_results) -> ExecutionPlan:
    """A plan whose clause accounting is PARTIAL pre-seam.

    One executing verifier node, COMPLETED, verifies every clause;
    scaffold nodes implement them. The stale probe_results carry
    C06 failing (the earlier version's tree lacked __main__.py),
    so _evaluate_goal's ladder returns PARTIAL under the
    process-terminal escalation: some clauses verified, C06
    failed. This is runs 236/240's finish shape.
    """
    all_ids = [c["id"] for c in CLAUSES]
    nodes = [
        PlanNode(
            id="impl", objective="implement", assigned_claw="scaffold",
            inputs={"clauses": {"implements": all_ids, "verifies": []},
                    "file_path": "freetalon/notes/store.py"},
            status=PlanStatus.COMPLETED,
            criteria=[{"type": "file_exists",
                       "path": "freetalon/notes/store.py"}],
            measurement={"verdict": "PASS"},
        ),
        PlanNode(
            id="verify", objective="verify", assigned_claw="bash",
            inputs={"clauses": {"implements": [], "verifies": all_ids},
                    "command": "python -m unittest tests.test_notes"},
            status=PlanStatus.COMPLETED,
            criteria=[{"type": "exit_code"}],
            measurement={"verdict": "PASS"},
        ),
    ]
    return ExecutionPlan(
        plan_id="plan-w4b",
        intent=TaskIntent(goal="w4 sliceb demo"),
        nodes=nodes,
        status=PlanStatus.FAILED,
        metadata={
            "contract_clauses": CLAUSES,
            "repo_root": str(tree),
            "contract_probe_results": probe_results,
        },
    )


def _finish(runner, store, plan, run_id="run-w4b", *, version=1, shipping=None):
    contract = GoalContract(objective="w4 sliceb demo")
    runner._run_store.run_dir(run_id).mkdir(parents=True, exist_ok=True)
    store.save(plan)
    return runner._finish_run(
        run_id, plan, contract,
        version=version, attempts=[], decision_history=[],
        escalation=ESCALATION,
        started=time.monotonic(),
        started_at="2026-12-30T00:00:00-08:00",
        shipping=shipping,
    )


class FinishRunPartialSeamTests(unittest.TestCase):
    def test_partial_process_terminal_failing_tree_seam_fails(self):
        # 236/240 shape: PARTIAL pre-seam, shipped tree lacks
        # __main__.py. Before Slice B the verdict stayed PARTIAL
        # with no seam event; now the seam runs and its FAIL (C06
        # named) becomes the verdict.
        with tempfile.TemporaryDirectory() as tmp:
            tree = _tree(tmp, with_main=False)
            stale = run_contract_probes(CLAUSES, tree)
            runner, store = _make_runner(tmp)
            result = _finish(runner, store, _partial_plan(tree, stale))
            self.assertEqual(result.goal_verdict, "FAIL")
            self.assertIn("verdict seam", result.goal_detail)
            self.assertIn(
                "contract-C06-server-construction-server-py",
                result.goal_detail,
            )
            self.assertEqual(result.plan.status, PlanStatus.FAILED)

    def test_partial_process_terminal_green_tree_seam_passes(self):
        # Same PARTIAL accounting (stale C06 failure in the final
        # version's probe record), but the SHIPPED tree has
        # __main__.py: the seam probes the shipped tree, not the
        # stale accounting, and its PASS completes the run.
        with tempfile.TemporaryDirectory() as tmp:
            tree = _tree(tmp, with_main=True)
            # Stale records: C06 failing, everything else as probed
            # on the green tree (C01/C02/C04 had no records at all
            # before Slice B; clause accounting here only needs
            # C06 failed + a verified clause for PARTIAL).
            stale = [
                r for r in run_contract_probes(CLAUSES, tree)
                if r["clause_id"]
                != "contract-C06-server-construction-server-py"
            ]
            stale.append({
                "clause_id": "contract-C06-server-construction-server-py",
                "probe": "declared_files", "ok": False,
                "detail": "declared files missing: "
                          "freetalon/notes/__main__.py",
            })
            runner, store = _make_runner(tmp)
            result = _finish(runner, store, _partial_plan(tree, stale))
            self.assertEqual(result.goal_verdict, "PASS")
            self.assertIn("verdict seam", result.goal_detail)
            self.assertEqual(result.plan.status, PlanStatus.COMPLETED)


    def test_partial_restored_shipping_seam_does_not_overwrite(self):
        # Build18 shape at _finish_run level: PARTIAL for the
        # final version (v2), shipping restored v1 green tree.
        # Seam must not probe the restored tree and flip to PASS.
        with tempfile.TemporaryDirectory() as tmp:
            tree = _tree(tmp, with_main=True)
            stale = [
                r for r in run_contract_probes(CLAUSES, tree)
                if r["clause_id"]
                != "contract-C06-server-construction-server-py"
            ]
            stale.append({
                "clause_id": "contract-C06-server-construction-server-py",
                "probe": "declared_files", "ok": False,
                "detail": "declared files missing: "
                          "freetalon/notes/__main__.py",
            })
            runner, store = _make_runner(tmp)
            shipping = {
                "restored": True, "shipped_version": 1,
                "final_version": 2, "versions": [],
            }
            result = _finish(
                runner, store, _partial_plan(tree, stale),
                version=2, shipping=shipping,
            )
            self.assertEqual(result.goal_verdict, "PARTIAL")
            self.assertNotIn("verdict seam", result.goal_detail)
            self.assertEqual(result.shipped_version, 1)


if __name__ == "__main__":
    unittest.main()
