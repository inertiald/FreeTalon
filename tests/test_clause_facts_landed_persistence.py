"""Landed-facts persistence across non-redeclaring versions
(delta-legality smoke diagnosis, 2026-12-21, section 5 — the named
smallest next slice).

Run 64 at d7381b9 (preserved run dir run-20261221T163838Z-95e8e8):
the v001 brief stamped C04 implement_passed=true /
implement_nodes=[node-2] (v1 node-2 declared all 4 clauses and
PASSed). The accepted v2 delta re-declared implements for
C01-C03 only (brief-v002 facts: C01 true/[node-2], C02
true/[node-2, node-3], C03 true/[node-2, node-3]) and NO C04
implement node failed in between (v2 node-2/node-3 PASSed) — yet
the v002 facts reset C04 to implement_passed=false /
implement_nodes=[]. Every later re-plan inherited the dropped
state: clause_coverage demanded a C04 implements declaration
while #155 — correctly, on those facts — refused the only shapes
the planner emitted for it (9 attempts, 4x #155 + 4x coverage,
3 blocked branches, run FAILED on a 17/17 tree).

Fix: the clause_system_facts carry-forward is per-clause. A clause
a version does not re-declare carries its landed evidence forward
in any version shape, until an implement node for that clause
actually FAILs. Never-landed clauses keep every guard at full
strength (the d7381b9 #155/#163 withholdings, verified 4/4 correct
in the diagnosis, are unchanged).
"""
from __future__ import annotations

import unittest

from freetalon.orchestrator.contract_clauses import (
    clause_system_facts,
    landed_clause_ids,
)
from freetalon.orchestrator.judge import Judge
from freetalon.orchestrator.models import (
    ExecutionPlan,
    GoalContract,
    PlanNode,
    PlanStatus,
    RunBudget,
    TaskIntent,
)

C01 = "C01-1-tags-on-notes"
C02 = "C02-2-filtered-listing"
C03 = "C03-3-bulk-create"
C04 = "C04-4-what-does-not-change"
ALL = [C01, C02, C03, C04]
CLAUSES = [
    {"id": cid, "spec": "freetalon/notes/CHANGE_REQUEST.md",
     "heading": cid, "text": f"## {cid}\n",
     "declared_files": [], "method_surface": cid == C03}
    for cid in ALL
]
GOAL = "Implement the notes change request."


def _node(node_id, clauses_inputs, status, verdict=None):
    node = PlanNode(
        id=node_id, objective=f"Node {node_id}", assigned_claw="bash",
        inputs={"clauses": clauses_inputs},
        criteria=[{"type": "exit_code", "equals": 0}],
    )
    node.status = status
    if verdict is not None:
        node.measurement = {"verdict": verdict}
    return node


def _run64_v1_nodes():
    """Run 64 plan-v001: node-2 declared all 4 clauses, PASSed
    (brief-v001 facts: every clause true, C04 [node-2])."""
    return [
        _node("node-2", {"implements": ALL},
              PlanStatus.COMPLETED, "PASS"),
        _node("node-4", {"verifies": ALL},
              PlanStatus.COMPLETED, "PASS"),
    ]


def _run64_v2_nodes():
    """Run 64's accepted v2 delta: re-declares implements for
    C01-C03 only (the brief-v002 own stamps), all PASS."""
    return [
        _node("node-2", {"implements": [C01, C02, C03]},
              PlanStatus.COMPLETED, "PASS"),
        _node("node-3", {"implements": [C02, C03]},
              PlanStatus.COMPLETED, "PASS"),
        _node("node-5", {"verifies": ALL},
              PlanStatus.COMPLETED, "PASS"),
    ]


def _run64_v2_c04_fails_nodes():
    """Variant of v2 in which an implement node for C04 runs and
    FAILs — the one event that may revoke landed evidence."""
    return _run64_v2_nodes() + [
        _node("node-9", {"implements": [C04]},
              PlanStatus.FAILED, "FAIL"),
    ]


def _verify_only_nodes():
    return [
        _node("node-1", {"verifies": ALL}, PlanStatus.FAILED, "FAIL"),
        _node("node-2", {"verifies": ALL}, PlanStatus.FAILED, "FAIL"),
    ]


def _plan(nodes, plan_id):
    return ExecutionPlan(
        plan_id=plan_id,
        intent=TaskIntent(goal=GOAL),
        nodes=nodes,
        metadata={"contract_clauses": CLAUSES},
    )


class TestRun64NamedShape(unittest.TestCase):
    def test_run64_v001_facts_land_all_four(self):
        facts = clause_system_facts(CLAUSES, _run64_v1_nodes(), [])
        for cid in ALL:
            self.assertEqual(facts[cid]["implement_nodes"], ["node-2"], cid)
            self.assertTrue(facts[cid]["implement_passed"], cid)
        self.assertEqual(landed_clause_ids(facts), set(ALL))

    def test_run64_v002_non_redeclared_c04_evidence_retained(self):
        previous = clause_system_facts(CLAUSES, _run64_v1_nodes(), [])
        facts = clause_system_facts(
            CLAUSES, _run64_v2_nodes(), [], previous_facts=previous
        )
        # C01-C03 stamp from v2's own declarations (brief-v002).
        self.assertEqual(facts[C01]["implement_nodes"], ["node-2"])
        self.assertEqual(facts[C02]["implement_nodes"], ["node-2", "node-3"])
        self.assertEqual(facts[C03]["implement_nodes"], ["node-2", "node-3"])
        for cid in (C01, C02, C03):
            self.assertTrue(facts[cid]["implement_passed"], cid)
        # C04 was not re-declared and did not fail: its landed
        # evidence carries forward instead of resetting to false/[].
        self.assertEqual(facts[C04]["implement_nodes"], ["node-2"])
        self.assertTrue(facts[C04]["implement_passed"])
        # With C04 retained, the d7381b9 landed set covers all four.
        self.assertEqual(landed_clause_ids(facts), set(ALL))

    def test_implement_failure_revokes_carry(self):
        previous = clause_system_facts(CLAUSES, _run64_v1_nodes(), [])
        facts = clause_system_facts(
            CLAUSES, _run64_v2_c04_fails_nodes(), [],
            previous_facts=previous,
        )
        # C04's own FAILED implement node stamps its facts; the
        # v001 landing does NOT carry over it.
        self.assertEqual(facts[C04]["implement_nodes"], ["node-9"])
        self.assertFalse(facts[C04]["implement_passed"])
        self.assertEqual(landed_clause_ids(facts), {C01, C02, C03})

    def test_failed_stamp_does_not_resurrect_on_later_carry(self):
        previous = clause_system_facts(CLAUSES, _run64_v1_nodes(), [])
        failed = clause_system_facts(
            CLAUSES, _run64_v2_c04_fails_nodes(), [],
            previous_facts=previous,
        )
        facts = clause_system_facts(
            CLAUSES, _verify_only_nodes(), [], previous_facts=failed
        )
        # The most recent C04 evidence is the failure: it carries
        # as failed, never back to the v001 landing.
        self.assertEqual(facts[C04]["implement_nodes"], ["node-9"])
        self.assertFalse(facts[C04]["implement_passed"])
        self.assertNotIn(C04, landed_clause_ids(facts))

    def test_never_landed_clause_stays_unlanded(self):
        # No history at all: a C01-C03-only version leaves C04
        # exactly as the guards have always seen a never-landed
        # clause — false/[], outside the landed set.
        facts = clause_system_facts(CLAUSES, _run64_v2_nodes(), [])
        self.assertEqual(facts[C04]["implement_nodes"], [])
        self.assertFalse(facts[C04]["implement_passed"])
        self.assertEqual(landed_clause_ids(facts), {C01, C02, C03})
        # History in which C04 never landed changes nothing.
        facts2 = clause_system_facts(
            CLAUSES, _run64_v2_nodes(), [], previous_facts=facts
        )
        self.assertEqual(facts2[C04]["implement_nodes"], [])
        self.assertFalse(facts2[C04]["implement_passed"])
        self.assertNotIn(C04, landed_clause_ids(facts2))


class TestJudgeRun64Sequence(unittest.TestCase):
    def test_judge_v1_then_v2_retains_c04(self):
        judge = Judge(RunBudget(max_replans=3))
        contract = GoalContract(objective=GOAL)
        brief1 = judge.build_replan_brief(
            contract, _plan(_run64_v1_nodes(), "plan-v1"), [], [],
            plan_version=1,
        )
        self.assertTrue(
            brief1["clause_system_facts"][C04]["implement_passed"]
        )
        brief2 = judge.build_replan_brief(
            contract, _plan(_run64_v2_nodes(), "plan-v2"), [], [],
            plan_version=2,
        )
        facts = brief2["clause_system_facts"]
        self.assertEqual(facts[C04]["implement_nodes"], ["node-2"])
        self.assertTrue(facts[C04]["implement_passed"])
        self.assertEqual(landed_clause_ids(facts), set(ALL))

    def test_judge_failure_revokes_and_stays_revoked(self):
        judge = Judge(RunBudget(max_replans=5))
        contract = GoalContract(objective=GOAL)
        judge.build_replan_brief(
            contract, _plan(_run64_v1_nodes(), "plan-v1"), [], [],
            plan_version=1,
        )
        brief2 = judge.build_replan_brief(
            contract, _plan(_run64_v2_c04_fails_nodes(), "plan-v2"),
            [], [], plan_version=2,
        )
        facts2 = brief2["clause_system_facts"]
        self.assertEqual(facts2[C04]["implement_nodes"], ["node-9"])
        self.assertFalse(facts2[C04]["implement_passed"])
        brief3 = judge.build_replan_brief(
            contract, _plan(_verify_only_nodes(), "plan-v3"), [], [],
            plan_version=3,
        )
        facts3 = brief3["clause_system_facts"]
        self.assertEqual(facts3[C04]["implement_nodes"], ["node-9"])
        self.assertFalse(facts3[C04]["implement_passed"])
        self.assertNotIn(C04, landed_clause_ids(facts3))


if __name__ == "__main__":
    unittest.main()
