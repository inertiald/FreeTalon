"""BACKLOG #135 Fix 1: collateral verify-only clause split.

Task C at 99411ee runs 1/4: one failing verifier (node-9) stamped
C08+C09+C10 "every verification node failed"; the re-planner's
repair declared C08 and the delta rule rejected the plan over
collateral C09/C10. A clause whose only disqualifier is the shared
verifier's failure, named by no probe, is verify-only; one clause
per verifier group stays must-implement as the repair anchor.
"""
from __future__ import annotations

import unittest

from freetalon.orchestrator import planner as planner_module
from freetalon.orchestrator.contract_clauses import clause_states, uncovered_clauses
from freetalon.orchestrator.models import PlanNode, PlanStatus

CLAUSES = [
    {"id": cid, "spec": "pkg/SPEC.md", "heading": cid, "text": f"## {cid}\n",
     "declared_files": [], "method_surface": False}
    for cid in ("C08-http", "C09-construction", "C10-config", "C11-solo")
]


def _entry(cid, nodes, reasons=("every verification node failed",)):
    return {"id": cid, "heading": cid, "reasons": list(reasons),
            "state": "failed", "verify_nodes": list(nodes)}


def _brief(entries, probes=()):
    return {"uncovered_clauses": entries,
            "contract_probe_failures": list(probes)}


def _node(node_id, clauses_inputs, status=None):
    kw = {}
    if status is not None:
        kw["status"] = status
    return PlanNode(id=node_id, objective=f"Node {node_id}",
                    assigned_claw="bash", inputs={"clauses": clauses_inputs},
                    criteria=[{"type": "exit_code", "equals": 0}], **kw)


class TestCollateralSplit(unittest.TestCase):
    def test_shared_verifier_group_first_stays_rest_verify_only(self):
        brief = _brief([_entry("C08-http", ["node-9"]),
                        _entry("C09-construction", ["node-9"]),
                        _entry("C10-config", ["node-9"])])
        must, verify_only = planner_module._replan_required_clause_split(brief, CLAUSES)
        self.assertEqual(must, ["C08-http"])
        self.assertEqual(verify_only, ["C09-construction", "C10-config"])

    def test_solo_verifier_failure_stays_must_implement(self):
        brief = _brief([_entry("C11-solo", ["node-7"])])
        must, verify_only = planner_module._replan_required_clause_split(brief, CLAUSES)
        self.assertEqual(must, ["C11-solo"])
        self.assertEqual(verify_only, [])

    def test_probe_named_clause_stays_and_anchors_siblings(self):
        brief = _brief(
            [_entry("C08-http", ["node-9"]),
             _entry("C09-construction", ["node-9"]),
             _entry("C10-config", ["node-9"])],
            probes=[{"clause_id": "C09-construction", "probe": "p", "detail": "x"}])
        must, verify_only = planner_module._replan_required_clause_split(brief, CLAUSES)
        self.assertEqual(must, ["C09-construction"])
        self.assertEqual(verify_only, ["C08-http", "C10-config"])

    def test_other_disqualifier_stays_must_implement(self):
        brief = _brief([
            _entry("C08-http", ["node-9"],
                   reasons=("every verification node failed", "no implementation node")),
            _entry("C09-construction", ["node-9"])])
        must, verify_only = planner_module._replan_required_clause_split(brief, CLAUSES)
        self.assertEqual(must, ["C08-http"])
        self.assertEqual(verify_only, ["C09-construction"])

    def test_no_verify_nodes_means_no_collateral(self):
        brief = _brief([_entry("C08-http", []), _entry("C09-construction", [])])
        must, verify_only = planner_module._replan_required_clause_split(brief, CLAUSES)
        self.assertEqual(verify_only, [])
        self.assertEqual(must, ["C08-http", "C09-construction"])

    def test_distinct_verifiers_do_not_share(self):
        brief = _brief([_entry("C08-http", ["node-9"]),
                        _entry("C09-construction", ["node-3"])])
        must, verify_only = planner_module._replan_required_clause_split(brief, CLAUSES)
        self.assertEqual(verify_only, [])
        self.assertEqual(must, ["C08-http", "C09-construction"])


class TestClauseStatesCarryVerifiers(unittest.TestCase):
    def test_uncovered_entries_carry_verify_nodes_and_split(self):
        nodes = [
            _node("node-1", {"implements": ["C08-http", "C09-construction", "C10-config"],
                             "verifies": []}),
            _node("node-9", {"implements": [], "verifies": ["C08-http", "C09-construction", "C10-config"]},
                  status=PlanStatus.FAILED),
        ]
        states = clause_states(CLAUSES[:3], nodes, [])
        for cid in ("C08-http", "C09-construction", "C10-config"):
            self.assertEqual(states[cid]["verify_nodes"], ["node-9"], states[cid])
            self.assertEqual(states[cid]["reasons"], ["every verification node failed"])
        brief = _brief(uncovered_clauses(CLAUSES[:3], nodes, []))
        must, verify_only = planner_module._replan_required_clause_split(brief, CLAUSES[:3])
        self.assertEqual(must, ["C08-http"])
        self.assertEqual(verify_only, ["C09-construction", "C10-config"])


if __name__ == "__main__":
    unittest.main()
