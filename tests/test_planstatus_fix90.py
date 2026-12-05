"""BACKLOG #90 / #92: PlanStatus follows the run's checks.

#90: the terminal plan status was the raw executor status of the
last (often partial delta) plan version, while the goal verdict --
computed from measures, contract probes, and clause verification
-- said something else, in both directions (PARTIAL verdict with a
COMPLETED plan; complete clause verification with a FAILED plan).
Clause verification was likewise judged on the final delta's node
list alone, discarding earlier versions' passing verification of
the same cumulative tree.

#92: the planner repair loop's stuck detector keyed
clause_coverage rejections on the error code alone (the records
are plan-level: no node, no payload), so three DIFFERENT clause
gaps tripped it and killed runs whose repairs were changing the
defect each round (r2-01: C01 verifies -> C09 implements -> C01
verifies).
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from freetalon.orchestrator import planner as planner_module
from freetalon.orchestrator.loop import LoopRunner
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


def _make_runner(tmpdir: str):
    store = ExecutionPlanStateStore(db_path=Path(tmpdir) / "state.db")
    registry = ToolRegistry(strict=True)
    register_default_claws(registry)
    run_store = RunStore(Path(tmpdir) / "runs")
    return LoopRunner(store, registry, run_store=run_store), store, registry


def _plan(plan_id: str, nodes: list[PlanNode], metadata=None) -> ExecutionPlan:
    return ExecutionPlan(
        plan_id=plan_id,
        intent=TaskIntent(goal="test"),
        nodes=nodes,
        metadata=metadata or {},
    )


CLAUSES = [
    {"id": "C01-alpha", "heading": "Alpha"},
    {"id": "C02-beta", "heading": "Beta"},
]


class ClauseCoverageSignatureTests(unittest.TestCase):
    def _sig(self, message: str):
        record = planner_module.PlanError(code="clause_coverage", message=message)
        return planner_module._rejection_signature("{}", [record])

    def test_distinct_clause_defects_are_distinct_signatures(self):
        verifies_c01 = self._sig(
            "contract clause C01-alpha (Alpha) has no verification node"
            ' — declare it in the "verifies" list of the node whose'
            " tests or checks prove it (inputs.clauses)"
        )
        implements_c09 = self._sig(
            "contract clause C02-beta (Beta) has no implementation node"
            ' — declare it in the "implements" list of the node that'
            " implements it (inputs.clauses)"
        )
        verifies_c02 = self._sig(
            "contract clause C02-beta (Beta) has no verification node"
            ' — declare it in the "verifies" list of the node whose'
            " tests or checks prove it (inputs.clauses)"
        )
        # The r2-01 oscillation sequence: three different defects,
        # three different signatures -- no stuck streak can form.
        self.assertNotEqual(verifies_c01, implements_c09)
        self.assertNotEqual(implements_c09, verifies_c02)
        self.assertNotEqual(verifies_c01, verifies_c02)

    def test_identical_clause_defect_keys_identically(self):
        message = (
            "contract clause C01-alpha (Alpha) has no verification node"
            ' — declare it in the "verifies" list of the node whose'
            " tests or checks prove it (inputs.clauses)"
        )
        self.assertEqual(self._sig(message), self._sig(message))

    def test_clause_record_without_clause_id_keeps_none_component(self):
        record = planner_module.PlanError(
            code="clause_coverage", message="coverage is wrong somehow"
        )
        signature = planner_module._rejection_signature("{}", [record])
        self.assertEqual(
            signature, frozenset({("clause_coverage", None, None)})
        )


class CumulativeClauseVerdictTests(unittest.TestCase):
    def _evaluate(self, runner, plan, prior):
        contract = GoalContract(objective="clause demo")
        return runner._evaluate_goal(
            contract,
            plan,
            [],
            1.0,
            "re-plan budget spent (3 re-plans)",
            prior_verified_clause_ids=prior,
        )

    def test_earlier_version_verification_survives_final_delta(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner, _store, _reg = _make_runner(tmp)
            # Final delta: one node, declares nothing, never ran --
            # judged on its own nodes alone, both clauses are
            # unverified (the pre-fix r2-03 run6 shape: 0/7).
            node = PlanNode(
                id="node-1", objective="leftover check", assigned_claw="bash",
                inputs={"command": "true"},
            )
            plan = _plan(
                "plan-cumulative", [node], metadata={"contract_clauses": CLAUSES}
            )
            plan.status = PlanStatus.FAILED
            verdict, _detail = self._evaluate(runner, plan, prior=None)
            self.assertEqual(verdict, "INCONCLUSIVE")
            # The same run, with both clauses verified by an earlier
            # version: the checks are green, so the verdict is PASS
            # despite the terminal escalation.
            verdict, detail = self._evaluate(
                runner, plan, prior={"C01-alpha", "C02-beta"}
            )
            self.assertEqual(verdict, "PASS")
            self.assertIn("2/2 verified or waived", detail)

    def test_prior_verification_never_overrides_final_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner, _store, _reg = _make_runner(tmp)
            failing_probe = {
                "clause_id": "C01-alpha",
                "probe": "declared_files",
                "ok": False,
                "detail": "missing",
            }
            node = PlanNode(
                id="node-1", objective="check", assigned_claw="bash",
                inputs={"command": "true"},
            )
            plan = _plan(
                "plan-still-failed",
                [node],
                metadata={
                    "contract_clauses": CLAUSES,
                    "contract_probe_results": [failing_probe],
                },
            )
            plan.status = PlanStatus.FAILED
            verdict, _detail = self._evaluate(
                runner, plan, prior={"C01-alpha", "C02-beta"}
            )
            self.assertNotEqual(verdict, "PASS")


class TerminalStatusReconciliationTests(unittest.TestCase):
    def test_unmeasurable_verdict_leaves_status_untouched(self):
        # A missing measure is UNMEASURABLE, not a check outcome:
        # reconciliation must not touch the status.
        with tempfile.TemporaryDirectory() as tmp:
            runner, store, _reg = _make_runner(tmp)
            node = PlanNode(
                id="node-1",
                objective="report a metric",
                assigned_claw="bash",
                inputs={"command": "true"},
                criteria=[{"type": "exit_code", "equals": 0}],
            )
            plan = _plan("plan-inverse", [node])
            store.save(plan)
            contract = GoalContract(
                objective="measure demo",
                success_measures=[
                    SuccessMeasure(
                        name="absent", metric="never_reported", op=">=", value=1
                    )
                ],
                budget=RunBudget(max_replans=0),
            )
            result = runner.run_plan(plan, contract)
            # UNMEASURABLE is not a check outcome: status untouched.
            self.assertEqual(result.goal_verdict, "UNMEASURABLE")
            self.assertEqual(result.plan.status, PlanStatus.COMPLETED)

    def test_failed_verdict_relabels_completed_plan(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner, store, registry = _make_runner(tmp)

            async def scorer(inputs):
                return {"metrics": {"score": 0.9}}

            registry.register("scorer", scorer)
            node = PlanNode(
                id="node-1",
                objective="score it",
                assigned_claw="scorer",
                criteria=[
                    {"type": "metric", "name": "score", "op": ">=", "value": 0.8}
                ],
            )
            plan = _plan("plan-relabel", [node])
            store.save(plan)
            contract = GoalContract(
                objective="measure demo",
                success_measures=[
                    SuccessMeasure(
                        name="great score", metric="score", op=">=", value=0.95
                    )
                ],
                budget=RunBudget(max_replans=0),
            )
            result = runner.run_plan(plan, contract)
            self.assertEqual(result.goal_verdict, "FAIL")
            self.assertEqual(result.plan.status, PlanStatus.FAILED)


if __name__ == "__main__":
    unittest.main()
