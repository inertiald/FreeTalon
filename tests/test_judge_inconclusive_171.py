"""BACKLOG #172: judge verdict-accounting fix (from the #171 diagnosis).

Slice 1 -- scaffold verifies must not block probe-only verification:
in clause_states the probe branch is gated on EXECUTING verifies
nodes only. A scaffold test-authoring node in `verifies` is ignored
for credit (#162 A1) and now also for blocking.

Slice 2 -- cross-version evidence composition with a staleness
guard: probe-green and executing-verifier-pass evidence accumulate
separately across versions; _evaluate_goal composes them only when
the verifier pass is at-or-after the last write to the clause, and
a final failed verifier still blocks (#161 F-B).
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from freetalon.orchestrator.contract_clauses import clause_states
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

C05 = "C05-store-api-store-py-and-exceptions"
C06 = "C06-persistence"
CLAUSES = [{"id": C05, "heading": "store api"}]
CLAUSES2 = [
    {"id": C05, "heading": "store api"},
    {"id": C06, "heading": "persistence"},
]


def _probes(clause_ids, ok=True):
    return [
        {"clause_id": cid, "probe": "contract-flow", "ok": ok, "detail": ""}
        for cid in clause_ids
    ]


def _impl(clause_id):
    return PlanNode(
        id=f"impl-{clause_id}", objective="implement", assigned_claw="scaffold",
        inputs={"file_path": "freetalon/waitlist/store.py", "content": "# impl\n",
                "clauses": {"implements": [clause_id], "verifies": []}},
        status=PlanStatus.COMPLETED, criteria=[{"type": "file_exists"}],
    )


def _scaffold_verify(node_id, clause_ids, status=PlanStatus.COMPLETED):
    return PlanNode(
        id=node_id, objective="author the tests", assigned_claw="scaffold",
        inputs={"file_path": "tests/test_waitlist.py", "content": "# tests\n",
                "clauses": {"implements": [], "verifies": list(clause_ids)}},
        status=status, criteria=[{"type": "exit_code", "equals": 0}],
        measurement={"verdict": "PASS"} if status == PlanStatus.COMPLETED else {},
    )


def _bash_verify(node_id, clause_ids, status, command="python -m unittest tests.test_waitlist"):
    return PlanNode(
        id=node_id, objective="run the tests", assigned_claw="bash",
        inputs={"command": command,
                "clauses": {"implements": [], "verifies": list(clause_ids)}},
        status=status, criteria=[{"type": "exit_code", "equals": 0}],
        measurement=(
            {"verdict": "FAIL"} if status == PlanStatus.FAILED
            else {"verdict": "PASS"} if status == PlanStatus.COMPLETED
            else {}
        ),
    )


class TestSlice1ScaffoldDoesNotBlock(unittest.TestCase):
    def test_c05_fixture_probe_pass_scaffold_only_verifies(self):
        nodes = [_impl(C05), _scaffold_verify("node-2", [C05])]
        states = clause_states(CLAUSES, nodes, _probes([C05]))
        self.assertEqual(states[C05]["state"], "verified", states[C05])

    def test_executing_verifier_failed_still_vetoed(self):
        nodes = [
            _impl(C05),
            _scaffold_verify("node-2", [C05]),
            _bash_verify("node-3", [C05], PlanStatus.FAILED),
        ]
        states = clause_states(CLAUSES, nodes, _probes([C05]))
        self.assertEqual(states[C05]["state"], "failed", states[C05])

    def test_executing_not_run_still_unverified(self):
        nodes = [
            _impl(C05),
            _scaffold_verify("node-2", [C05]),
            _bash_verify("node-3", [C05], PlanStatus.DRAFT),
        ]
        states = clause_states(CLAUSES, nodes, _probes([C05]))
        self.assertEqual(states[C05]["state"], "unverified", states[C05])
        self.assertIn("verification node has not passed", states[C05]["reasons"])

    def test_probe_fail_scaffold_pass_still_failed(self):
        nodes = [_impl(C05), _scaffold_verify("node-2", [C05])]
        states = clause_states(CLAUSES, nodes, _probes([C05], ok=False))
        self.assertEqual(states[C05]["state"], "failed", states[C05])


def _make_runner(tmpdir):
    store = ExecutionPlanStateStore(db_path=Path(tmpdir) / "state.db")
    registry = ToolRegistry(strict=True)
    register_default_claws(registry)
    return LoopRunner(store, registry, run_store=RunStore(Path(tmpdir) / "runs"))


def _final_plan(clauses, nodes, probe_ids):
    return ExecutionPlan(
        plan_id="plan-172", intent=TaskIntent(goal="test"), nodes=nodes,
        metadata={
            "contract_clauses": clauses,
            "contract_probe_results": _probes(probe_ids),
        },
    )


class TestSlice2Composition(unittest.TestCase):
    def _evaluate(self, plan, evidence):
        with tempfile.TemporaryDirectory() as tmp:
            runner = _make_runner(tmp)
            plan.status = PlanStatus.FAILED
            return runner._evaluate_goal(
                GoalContract(objective="clause demo"), plan, [], 1.0,
                "re-plan budget spent (3 re-plans)",
                prior_verified_clause_ids=set(),
                prior_clause_evidence=evidence,
            )

    def test_split_evidence_composes_to_verified(self):
        # Final version: scaffold-only verifies + probes green.
        # Earlier version: an executing verifier passed at v2,
        # at-or-after the last write at v1.
        nodes = [_impl(C05), _scaffold_verify("node-2", [C05]),
                 _bash_verify("node-4", [C05], PlanStatus.DRAFT)]
        plan = _final_plan(CLAUSES, nodes, [C05])
        verdict, detail = self._evaluate(plan, {
            C05: {"probe_version": 1, "verifier_version": 2,
                  "verifier_node": "node-9", "last_write_version": 1},
        })
        self.assertEqual(verdict, "PASS", detail)
        self.assertIn("1/1 verified or waived", detail)

    def test_stale_evidence_stays_unverified(self):
        # Verifier passed at v1, but the clause was written again
        # at v2 -- the pass is stale and must not compose.
        nodes = [_impl(C05), _scaffold_verify("node-2", [C05]),
                 _bash_verify("node-4", [C05], PlanStatus.DRAFT)]
        plan = _final_plan(CLAUSES, nodes, [C05])
        verdict, detail = self._evaluate(plan, {
            C05: {"probe_version": 2, "verifier_version": 1,
                  "verifier_node": "node-9", "last_write_version": 2},
        })
        self.assertEqual(verdict, "INCONCLUSIVE", detail)
        self.assertIn(f"unverified: {C05}", detail)

    def test_final_failed_verifier_still_blocks(self):
        # F-B: the final version ran a SHARED executing verifier
        # and it failed -- composition must not restore either
        # clause even with fresh cross-version evidence.
        nodes = [_impl(C05), _impl(C06)]
        nodes.append(_scaffold_verify("node-2", [C05, C06]))
        nodes.append(_bash_verify("node-3", [C05, C06], PlanStatus.FAILED))
        plan = _final_plan(CLAUSES2, nodes, [C05, C06])
        evidence = {
            cid: {"probe_version": 1, "verifier_version": 2,
                  "verifier_node": "node-9", "last_write_version": 1}
            for cid in (C05, C06)
        }
        verdict, detail = self._evaluate(plan, evidence)
        self.assertNotEqual(verdict, "PASS", detail)
        self.assertIn("unverified:", detail)


class TestSlice1VerdictSeam(unittest.TestCase):
    def test_c05_shape_passes_at_seam_without_any_evidence(self):
        # The pure slice-1 seam: final delta is scaffold-only for
        # C05, probes green, escalation spent the budget -- the
        # clause verifies on its probes and the run passes.
        nodes = [_impl(C05), _scaffold_verify("node-2", [C05])]
        plan = _final_plan(CLAUSES, nodes, [C05])
        with tempfile.TemporaryDirectory() as tmp:
            runner = _make_runner(tmp)
            plan.status = PlanStatus.FAILED
            verdict, detail = runner._evaluate_goal(
                GoalContract(objective="clause demo"), plan, [], 1.0,
                "re-plan budget spent (3 re-plans)",
                prior_verified_clause_ids=set(),
            )
            self.assertEqual(verdict, "PASS", detail)


if __name__ == "__main__":
    unittest.main()
