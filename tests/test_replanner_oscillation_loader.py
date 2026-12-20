"""Oscillation guard (2026-12-20): the #149 Fix A tier-fallback
in ``_failing_test_exercised_clause_ids`` must not convert a
test-module loader failure into a must-implement obligation.

Diagnosis (oscillation-diagnosis-2026-12-20, runs 35/36 at
cef3965): the underlying failure was a verifier node failing
with ``ModuleNotFoundError``; every clause's
``clause_system_facts`` read implement_passed=true,
probe_failed=false, and the clauses were open solely as
"unverified". The brief's failing_tests carried a
``unittest.loader._FailedTest.*`` entry -- no test file, no
test -- so neither tier-1 nor tier-2 matching fired, and the
fallback ("every failed node's verifies list") pulled all four
clauses back out of verify-only into must-implement. The honest
verify-only delta was then rejected by clause_coverage and its
literal repair by declared_implements_no_impl_write (#155),
oscillating until the run-scoped ledger blocked the branch.

The guard: a loader-only failing set does not exercise, via the
tier-fallback, a clause whose facts show implement_passed=true
and probe_failed=false. Loader + implement_passed=false still
anchors; real named failing tests are unchanged.
"""

from __future__ import annotations

import unittest

from freetalon.orchestrator import planner as planner_module

CLAUSES = [
    {"id": f"C0{i}", "heading": f"clause {i}"} for i in range(1, 5)
]
IDS = [c["id"] for c in CLAUSES]
LOADER = "unittest.loader._FailedTest.test_notes"


def _brief(*, implement_passed=True, probe_failed=False,
           failing_tests=(LOADER,), facts_ids=None):
    """The preserved runs-35/36 brief shape: one shared failed
    verifier node (node-5) verifying every clause, implementation
    nodes passed, clauses open as unverified."""
    facts = {
        cid: {
            "implement_passed": implement_passed,
            "probe_failed": probe_failed,
            "failed_verify_nodes": ["node-5"],
            "verify_nodes": ["node-5"],
        }
        for cid in (facts_ids if facts_ids is not None else IDS)
    }
    return {
        "uncovered_clauses": [
            {
                "id": cid,
                "reasons": ["verification node has not passed"],
                "state": "unverified",
            }
            for cid in IDS
        ],
        "clause_system_facts": facts,
        "failing_tests": list(failing_tests),
        "failed_nodes": [
            {
                "id": "node-5",
                "inputs": {
                    "command": (
                        "python -m unittest discover -s tests"
                    ),
                    "clauses": {
                        "implements": [],
                        "verifies": list(IDS),
                    },
                },
                "diagnostics": (
                    "ModuleNotFoundError: No module named "
                    "'tests.test_notes'"
                ),
            }
        ],
    }


class TestLoaderFallbackGuard(unittest.TestCase):
    def test_loader_passed_impl_exercises_nothing(self):
        brief = _brief()
        self.assertEqual(
            planner_module._failing_test_exercised_clause_ids(brief),
            set(),
        )

    def test_loader_passed_impl_split_stays_verify_only(self):
        must, verify_only = planner_module._replan_required_clause_split(
            _brief(), CLAUSES
        )
        self.assertEqual(must, [])
        self.assertEqual(verify_only, IDS)

    def test_loader_failed_impl_still_anchors(self):
        # Guard against over-correction: implement_passed=false
        # means the fallback still fires.
        brief = _brief(implement_passed=False)
        self.assertEqual(
            planner_module._failing_test_exercised_clause_ids(brief),
            set(IDS),
        )
        must, verify_only = planner_module._replan_required_clause_split(
            brief, CLAUSES
        )
        self.assertEqual(must, IDS)
        self.assertEqual(verify_only, [])

    def test_loader_probe_failed_still_anchors(self):
        brief = _brief(probe_failed=True)
        self.assertEqual(
            planner_module._failing_test_exercised_clause_ids(brief),
            set(IDS),
        )

    def test_loader_mixed_facts_filters_per_clause(self):
        # C01/C02 cleared by facts; C03/C04 carry no facts entry,
        # so the fallback still exercises them.
        brief = _brief(facts_ids=["C01", "C02"])
        self.assertEqual(
            planner_module._failing_test_exercised_clause_ids(brief),
            {"C03", "C04"},
        )

    def test_real_named_failing_test_unchanged(self):
        # A named test in a named file tier-matches the failed
        # node's command and anchors its clauses must-implement,
        # even with implement_passed=true facts.
        brief = _brief(
            failing_tests=["tests.test_notes.TestNotes.test_tags"]
        )
        brief["failed_nodes"][0]["inputs"]["command"] = (
            "python -m unittest tests/test_notes.py"
        )
        self.assertEqual(
            planner_module._failing_test_exercised_clause_ids(brief),
            set(IDS),
        )
        must, verify_only = planner_module._replan_required_clause_split(
            brief, CLAUSES
        )
        self.assertEqual(must, IDS)
        self.assertEqual(verify_only, [])

    def test_loader_tier2_stderr_match_still_guarded(self):
        # The preserved runs-35/36 shape: the failed verifier's
        # captured stderr literally contains the loader id
        # ("test_notes (unittest.loader._FailedTest.test_notes)"),
        # so tier 2's test-id-in-text match fires. The guard must
        # engage there too, not only at the tier-fallback.
        brief = _brief()
        brief["failed_nodes"][0]["inputs"]["stderr"] = (
            "test_notes (unittest.loader._FailedTest.test_notes)"
            " ... ERROR\nImportError: Failed to import test module"
        )
        self.assertEqual(
            planner_module._failing_test_exercised_clause_ids(brief),
            set(),
        )
        must, verify_only = planner_module._replan_required_clause_split(
            brief, CLAUSES
        )
        self.assertEqual(must, [])
        self.assertEqual(verify_only, IDS)

    def test_loader_tier2_stderr_failed_impl_still_anchors(self):
        brief = _brief(implement_passed=False)
        brief["failed_nodes"][0]["inputs"]["stderr"] = (
            "test_notes (unittest.loader._FailedTest.test_notes)"
            " ... ERROR\nImportError: Failed to import test module"
        )
        self.assertEqual(
            planner_module._failing_test_exercised_clause_ids(brief),
            set(IDS),
        )

    def test_mixed_loader_and_real_fallback_unchanged(self):
        # A real (unmatched) failing test alongside the loader
        # entry keeps the historical fallback for every clause.
        brief = _brief(
            failing_tests=[LOADER, "test_something_real"]
        )
        self.assertEqual(
            planner_module._failing_test_exercised_clause_ids(brief),
            set(IDS),
        )


if __name__ == "__main__":
    unittest.main()
