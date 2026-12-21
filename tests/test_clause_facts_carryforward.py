"""Clause-system-facts carry-forward (clearance-v2 smoke diagnosis,
2026-12-20, section 6 — the named smallest next slice).

Run 56 at bb8925c (preserved run dir
run-20261221T061324Z-4b037e): the v001 brief stamped every clause
implement_passed=true with real implement nodes (C01: [node-2];
C02/C03: [node-2, node-3]; C04: [node-3]). Later generations were
verify-only versions (v003: node-1/node-2 verifiers only; v004:
node-1/node-2 verifiers, both FAILED), so the facts reset every
clause to implement_passed=false / implement_nodes=[]. Against the
v004 brief the planner emitted a verifies-only skeleton,
clause_coverage rejected it (all-4 signature), and localized
recovery blocked the branch. Clearance-v2 eligibility
(sole-remaining + implement_passed=true) was empty by construction.

Fix: when a failed version contains NO implementation nodes at
all, clause_system_facts carries implement_passed / implement_nodes
forward from the most recent version that had them (previous_facts,
maintained per clause by the Judge across briefs). Verify-side
fields always come from the current version; a version declaring
any implementation node stamps from its own declarations.
"""
from __future__ import annotations

import unittest

from freetalon.orchestrator.contract_clauses import clause_system_facts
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


def _run56_v1_nodes():
    """Run 56 plan-v001 declarations with the outcomes its v001
    brief stamped: implementations PASSed, shared verifiers FAILED."""
    return [
        _node("node-1", {"verifies": [C04]}, PlanStatus.FAILED, "FAIL"),
        _node("node-2", {"implements": [C01, C02, C03]},
              PlanStatus.COMPLETED, "PASS"),
        _node("node-3", {"implements": [C02, C03, C04]},
              PlanStatus.COMPLETED, "PASS"),
        _node("node-4", {"verifies": ALL}, PlanStatus.COMPLETED, "PASS"),
        _node("node-5", {"verifies": ALL}, PlanStatus.FAILED, "FAIL"),
        _node("node-6", {"verifies": [C04]}, PlanStatus.FAILED, "FAIL"),
    ]


def _run56_v4_nodes():
    """Run 56 plan-v004: verify-only version, node-1/node-2 FAILED."""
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


class TestPureFunctionCarryForward(unittest.TestCase):
    def test_v1_facts_match_preserved_v001_brief(self):
        facts = clause_system_facts(CLAUSES, _run56_v1_nodes(), [])
        self.assertEqual(facts[C01]["implement_nodes"], ["node-2"])
        self.assertEqual(facts[C02]["implement_nodes"], ["node-2", "node-3"])
        self.assertEqual(facts[C03]["implement_nodes"], ["node-2", "node-3"])
        self.assertEqual(facts[C04]["implement_nodes"], ["node-3"])
        for cid in ALL:
            self.assertTrue(facts[cid]["implement_passed"], cid)
            self.assertFalse(facts[cid]["probe_failed"], cid)

    def test_verify_only_version_without_previous_still_resets(self):
        # Baseline (pre-fix) shape, kept explicit: with no history
        # there is nothing to carry, so v004 alone resets.
        facts = clause_system_facts(CLAUSES, _run56_v4_nodes(), [])
        for cid in ALL:
            self.assertEqual(facts[cid]["implement_nodes"], [], cid)
            self.assertFalse(facts[cid]["implement_passed"], cid)

    def test_run56_v004_shape_carries_forward(self):
        previous = clause_system_facts(CLAUSES, _run56_v1_nodes(), [])
        facts = clause_system_facts(
            CLAUSES, _run56_v4_nodes(), [], previous_facts=previous
        )
        self.assertEqual(facts[C01]["implement_nodes"], ["node-2"])
        self.assertEqual(facts[C02]["implement_nodes"], ["node-2", "node-3"])
        self.assertEqual(facts[C03]["implement_nodes"], ["node-2", "node-3"])
        self.assertEqual(facts[C04]["implement_nodes"], ["node-3"])
        for cid in ALL:
            self.assertTrue(facts[cid]["implement_passed"], cid)
            # Verify-side fields are THIS version's, never carried.
            self.assertEqual(facts[cid]["verify_nodes"], ["node-1", "node-2"], cid)
            self.assertEqual(
                facts[cid]["failed_verify_nodes"], ["node-1", "node-2"], cid
            )

    def test_failed_implementation_carries_as_failed(self):
        nodes = _run56_v1_nodes()
        nodes[1].status = PlanStatus.FAILED
        nodes[1].measurement = {"verdict": "FAIL"}
        previous = clause_system_facts(CLAUSES, nodes, [])
        self.assertFalse(previous[C01]["implement_passed"])
        facts = clause_system_facts(
            CLAUSES, _run56_v4_nodes(), [], previous_facts=previous
        )
        self.assertEqual(facts[C01]["implement_nodes"], ["node-2"])
        self.assertFalse(facts[C01]["implement_passed"])

    def test_redeclared_clause_stamps_own_facts_no_carry(self):
        previous = clause_system_facts(CLAUSES, _run56_v1_nodes(), [])
        nodes = [
            _node("node-9", {"implements": [C01]},
                  PlanStatus.FAILED, "FAIL"),
            _node("node-1", {"verifies": ALL}, PlanStatus.FAILED, "FAIL"),
        ]
        facts = clause_system_facts(
            CLAUSES, nodes, [], previous_facts=previous
        )
        # The redeclared clause stamps from its own declarations:
        # its FAILED implement node revokes the landed evidence, no
        # carry fires for it.
        self.assertEqual(facts[C01]["implement_nodes"], ["node-9"])
        self.assertFalse(facts[C01]["implement_passed"])
        # Clauses this version does not re-declare carry forward
        # (landed-facts persistence, 2026-12-21, run 64): the old
        # per-version rule reset them to []/false here, which is
        # the evidence drop this slice removes. Full named-shape
        # coverage lives in test_clause_facts_landed_persistence.
        self.assertEqual(facts[C02]["implement_nodes"], ["node-2", "node-3"])
        self.assertTrue(facts[C02]["implement_passed"])
        self.assertEqual(facts[C04]["implement_nodes"], ["node-3"])
        self.assertTrue(facts[C04]["implement_passed"])


class TestJudgeCarryForward(unittest.TestCase):
    def test_run56_sequence_v1_then_v4(self):
        judge = Judge(RunBudget(max_replans=3))
        contract = GoalContract(objective=GOAL)
        brief1 = judge.build_replan_brief(
            contract, _plan(_run56_v1_nodes(), "plan-v1"), [], [],
            plan_version=1,
        )
        for cid in ALL:
            self.assertTrue(
                brief1["clause_system_facts"][cid]["implement_passed"], cid
            )
        brief4 = judge.build_replan_brief(
            contract, _plan(_run56_v4_nodes(), "plan-v4"), [], [],
            plan_version=4,
        )
        facts = brief4["clause_system_facts"]
        self.assertEqual(facts[C01]["implement_nodes"], ["node-2"])
        self.assertEqual(facts[C04]["implement_nodes"], ["node-3"])
        for cid in ALL:
            self.assertTrue(facts[cid]["implement_passed"], cid)
            self.assertEqual(
                facts[cid]["failed_verify_nodes"], ["node-1", "node-2"], cid
            )

    def test_carry_survives_snapshot_restore(self):
        judge = Judge(RunBudget(max_replans=3))
        contract = GoalContract(objective=GOAL)
        judge.build_replan_brief(
            contract, _plan(_run56_v1_nodes(), "plan-v1"), [], [],
            plan_version=1,
        )
        restored = Judge.from_snapshot(
            RunBudget(max_replans=3), judge.snapshot_state(),
            current_version=2,
        )
        brief = restored.build_replan_brief(
            contract, _plan(_run56_v4_nodes(), "plan-v4"), [], [],
            plan_version=4,
        )
        for cid in ALL:
            self.assertTrue(
                brief["clause_system_facts"][cid]["implement_passed"], cid
            )


if __name__ == "__main__":
    unittest.main()
