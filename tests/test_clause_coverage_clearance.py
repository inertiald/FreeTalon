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


if __name__ == "__main__":
    unittest.main()
