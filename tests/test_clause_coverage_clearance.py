"""Clause-coverage replan clearance (2026-12-20).

Diagnosis (suitereloc-smoke-diagnosis-2026-12-20, Task B runs
49/50/51 at a6bd6a0): suite_placement replan rejections fell to
0/14 after suite relocation, and clause_coverage became the top
coded replan rejection (7 coded). Six of the seven named exactly
one shape: C04 alone, already implement_passed=true /
probe_failed=false in every replan brief, demanded as an
implements declaration in repair deltas until its policy switch
fired -- the terminal cause of node-5 in both blocked runs
(50/51) and the upstream feed of both oscillating-ledger blocks.

The #143 facts pass in _replan_required_clause_split only
settles a clause whose FAILED verifier is shared with a sibling;
C04's verifier never failed (the clause was open only as
unverified), so it stayed must-implement. The clearance: a
clause whose clause_system_facts show implement_passed=true AND
probe_failed=false, and which the branch's failing tests do
not exercise, is verify-only for that replan -- the same
clearance condition the oscillation guard (5b92c5b) uses for
its #149-fallback skip. implement_passed=false stays
must-implement, probe_failed=true stays must-implement, and a
clause exercised by a failing test stays must-implement.
"""

from __future__ import annotations

import unittest

from freetalon.orchestrator import planner as planner_module
from freetalon.orchestrator.contract_clauses import clause_delta_errors
from freetalon.orchestrator.models import PlanNode

C04 = "C04-4-what-does-not-change"
CLAUSES = [{"id": C04, "heading": "what does not change"}]

C01 = "C01-1-tags-on-notes"
C02 = "C02-2-filtered-listing"
C03 = "C03-3-bulk-create"
LIVE_CLAUSES = [
    {"id": C01, "heading": "tags on notes"},
    {"id": C02, "heading": "filtered listing"},
    {"id": C03, "heading": "bulk create"},
    {"id": C04, "heading": "what does not change"},
]


def _live_brief(c04_failed, c04_verify):
    """The live Task B v001 brief shape (runs 53/54 at 1b89202):
    C01-C03 open only as unverified (shared verifier node-5
    failed), C04 the #147 facts anchor -- entry state "failed",
    implement_passed=true, probe_failed=false, failed verifiers
    non-empty. Run 53: C04 failed [node-1, node-5, node-6];
    run 54: C04 failed [node-1, node-6]."""
    facts = {}
    for cid in (C01, C02, C03):
        facts[cid] = {
            "implement_passed": True,
            "probe_failed": False,
            "failed_verify_nodes": ["node-5"],
            "verify_nodes": ["node-4", "node-5"],
        }
    facts[C04] = {
        "implement_passed": True,
        "probe_failed": False,
        "failed_verify_nodes": list(c04_failed),
        "verify_nodes": list(c04_verify),
    }
    uncovered = [
        {
            "id": cid,
            "reasons": ["verification node has not passed"],
            "state": "unverified",
            "verify_nodes": ["node-4", "node-5"],
        }
        for cid in (C01, C02, C03)
    ]
    uncovered.append(
        {
            "id": C04,
            "reasons": ["every verification node failed"],
            "state": "failed",
            "verify_nodes": list(c04_verify),
        }
    )
    return {"uncovered_clauses": uncovered, "clause_system_facts": facts}


def _brief(*, implement_passed=True, probe_failed=False, **extra):
    """The runs-50/51 node-5 brief shape: C04 open only as
    unverified, its implementation already passed, no probe
    failure, and no failed verifier (nothing for the #143
    shared-failed-verifier pass to settle)."""
    brief = {
        "uncovered_clauses": [
            {
                "id": C04,
                "reasons": ["verification node has not passed"],
                "state": "unverified",
            }
        ],
        "clause_system_facts": {
            C04: {
                "implement_passed": implement_passed,
                "probe_failed": probe_failed,
                "failed_verify_nodes": [],
                "verify_nodes": ["node-6"],
            }
        },
    }
    brief.update(extra)
    return brief


class TestClauseCoverageClearance(unittest.TestCase):
    def test_c04_shape_cleared_to_verify_only(self):
        must, verify_only = planner_module._replan_required_clause_split(
            _brief(), CLAUSES
        )
        self.assertEqual(must, [])
        self.assertEqual(verify_only, [C04])

    def test_c04_shape_delta_accepts_verifies_only_node(self):
        # End to end at the delta rule: a verifies-only node for
        # the cleared clause draws no clause_coverage error.
        _must, verify_only = planner_module._replan_required_clause_split(
            _brief(), CLAUSES
        )
        node = PlanNode(
            id="node-1",
            objective="re-run verification",
            assigned_claw="bash",
            inputs={
                "command": "./.venv/bin/python -m unittest tests.test_notes",
                "clauses": {"implements": [], "verifies": [C04]},
            },
            criteria=[{"type": "exit_code", "equals": 0}],
        )
        errors = clause_delta_errors(
            [node], CLAUSES, [C04], verify_only_ids=verify_only
        )
        self.assertEqual(errors, [])

    def test_implement_not_passed_stays_must_implement(self):
        must, verify_only = planner_module._replan_required_clause_split(
            _brief(implement_passed=False), CLAUSES
        )
        self.assertEqual(must, [C04])
        self.assertEqual(verify_only, [])

    def test_probe_failed_stays_must_implement(self):
        must, verify_only = planner_module._replan_required_clause_split(
            _brief(probe_failed=True), CLAUSES
        )
        self.assertEqual(must, [C04])
        self.assertEqual(verify_only, [])

    def test_exercised_by_failing_test_stays_must_implement(self):
        # A real named failing test exercising C04 anchors it
        # must-implement (Fix A), clearance notwithstanding.
        brief = _brief(
            failing_tests=["tests.test_notes.TestNotes.test_tags"],
            failed_nodes=[
                {
                    "id": "node-5",
                    "inputs": {
                        "command": "python -m unittest tests/test_notes.py",
                        "clauses": {"implements": [], "verifies": [C04]},
                    },
                    "diagnostics": "FAIL: test_tags (tests.test_notes)",
                }
            ],
        )
        self.assertIn(
            C04, planner_module._failing_test_exercised_clause_ids(brief)
        )
        must, verify_only = planner_module._replan_required_clause_split(
            brief, CLAUSES
        )
        self.assertEqual(must, [C04])
        self.assertEqual(verify_only, [])


class TestClauseCoverageClearanceV2LiveShape(unittest.TestCase):
    def test_live_53_anchored_c04_clears_to_verify_only(self):
        # Run 53 shape: C04 is the facts anchor (state "failed")
        # and the sole remaining must-implement clause; node-5
        # is a failed verifier shared with the independently
        # settled C01-C03. The v2 exception clears it.
        brief = _live_brief(
            ["node-1", "node-5", "node-6"],
            ["node-1", "node-4", "node-5", "node-6"],
        )
        must, verify_only = planner_module._replan_required_clause_split(
            brief, LIVE_CLAUSES
        )
        self.assertEqual(must, [])
        self.assertIn(C04, verify_only)
        self.assertEqual(sorted(verify_only), [C01, C02, C03, C04])

    def test_live_54_anchored_c04_clears_to_verify_only(self):
        # Run 54 shape: C04 failed verifiers [node-1, node-6]
        # verify no other clause, but node-4 is a verifier
        # shared with the independently settled C01-C03.
        brief = _live_brief(
            ["node-1", "node-6"], ["node-1", "node-4", "node-6"]
        )
        must, verify_only = planner_module._replan_required_clause_split(
            brief, LIVE_CLAUSES
        )
        self.assertEqual(must, [])
        self.assertIn(C04, verify_only)

    def test_solo_verifier_guard_stays_must_implement(self):
        # Negative (#144): C04's failed verifier node-6 is
        # exclusively its own -- C04 shares no verifier at all
        # with any other required clause -- so it must NOT
        # clear, even as the sole remaining must-implement
        # clause with implement_passed=true / probe_failed=false.
        brief = _live_brief(["node-6"], ["node-6", "node-7"])
        must, verify_only = planner_module._replan_required_clause_split(
            brief, LIVE_CLAUSES
        )
        self.assertEqual(must, [C04])
        self.assertNotIn(C04, verify_only)


if __name__ == "__main__":
    unittest.main()
