"""BACKLOG #152: plan-level ownership rule for delta test-file writes.

The adjudicated route for the residual diagnosis-check-3 gap.
#149 Fix B banned verify-labelled rewrites of EXISTING test
files; its extension to NEW test files stopped in #151 because
at NODE level the legal and violation shapes are identical:

- legal (campaign authoring, build 7/9/11): a verify-labelled
  delta node authors a new test file for clauses a SIBLING node
  in the same plan implements;
- violation (34121c8 run 1, run-20261208T194535Z-d9e35f): a
  verify-labelled node (plan-v002 node-2, scaffold,
  implements=[]) wrote tests/test_logstream_server_fast.py, NO
  sibling implemented the verified clauses, and the run
  COMPLETED on that test-only diff.

The differing facts are plan-level, so the rule is plan-level:
in delta mode a verify-labelled node may write a NEW test file
only if at least one sibling implements at least one clause the
test verifies. No implementing sibling = plan error (planner,
test_write_in_delta) and a judge backstop rejection in
validate_delta_plan, regardless of new/existing and regardless
of the brief's failing_tests (run 1's brief carried []).
Existing-file rewrites under implements=[] stay banned outright
per #149 Fix B, sibling or not.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from freetalon.orchestrator import planner as planner_module
from freetalon.orchestrator.judge import Judge
from freetalon.orchestrator.models import PlanNode, RunBudget


def _scaffold(node_id, target, clauses):
    return PlanNode(
        id=node_id, objective=f"write {target}",
        assigned_claw="scaffold",
        inputs={"file_path": target, "content": "x = 1\n",
                "clauses": clauses},
        criteria=[{"type": "file_exists"}],
    )


def _run1_shape():
    """34121c8 run 1 plan-v002 node-2, in substance: a
    verify-labelled scaffold node authoring a NEW fast-server
    test file; the plan's other nodes implement nothing."""
    return [
        _scaffold(
            "node-2", "tests/test_logstream_server_fast.py",
            {"implements": [], "verifies": ["C08", "C09", "C10"]},
        ),
        _scaffold(
            "node-3", "freetalon/logstream/server.py",
            {"implements": [], "verifies": ["C08"]},
        ),
    ]


def _campaign_shape():
    """Campaign build 7/9/11 authoring shape: the test-fixture
    node verifies the clause its server sibling implements."""
    return [
        _scaffold(
            "step-1", "freetalon/pairing/server.py",
            {"implements": ["C05"], "verifies": []},
        ),
        _scaffold(
            "step-2", "tests/test_pairing_fixture.py",
            {"implements": [], "verifies": ["C05"]},
        ),
    ]


class TestPlannerOwnership152(unittest.TestCase):
    def test_run1_shape_rejected_at_plan_level(self):
        with tempfile.TemporaryDirectory() as tmp:
            errors = planner_module._delta_test_write_errors(
                _run1_shape(), Path(tmp))
            self.assertEqual(len(errors), 1)
            self.assertIn("test_write_in_delta", errors[0])
            self.assertIn("test_logstream_server_fast.py", errors[0])
            self.assertIn("no sibling", errors[0])

    def test_campaign_authoring_shape_stays_legal(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(
                planner_module._delta_test_write_errors(
                    _campaign_shape(), Path(tmp)), [])

    def test_sibling_implementing_a_different_clause_does_not_own(self):
        nodes = _campaign_shape()
        nodes[0] = _scaffold(
            "step-1", "freetalon/pairing/server.py",
            {"implements": ["C99"], "verifies": []},
        )
        with tempfile.TemporaryDirectory() as tmp:
            errors = planner_module._delta_test_write_errors(
                nodes, Path(tmp))
            self.assertEqual(len(errors), 1)
            self.assertIn("test_write_in_delta", errors[0])

    def test_unlabelled_new_test_write_out_of_scope(self):
        # Scope pin: check 3 adjudicates verify-LABELLED nodes
        # (a non-empty verifies declaration). An unlabelled node
        # is governed by the clause rules in clause-ful deltas
        # and is outside this rule in contract-less deltas (the
        # contract-pinning / seeded-replan / local-repair fixture
        # shapes, whose test writes carry no clause labels at
        # all). The labelled no-sibling shape above is the
        # violation this rule exists to reject.
        nodes = [
            _scaffold(
                "node-1", "tests/test_orphan.py",
                {"implements": [], "verifies": []},
            ),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(
                planner_module._delta_test_write_errors(
                    nodes, Path(tmp)), [])
        judge = Judge(RunBudget())
        brief = {"failed_nodes": [], "failing_tests": []}
        self.assertIsNone(judge.validate_delta_plan(brief, nodes))

    def test_owned_new_test_write_passes(self):
        # The writing node itself declares implements: not
        # verify-labelled, the ownership rule does not apply.
        nodes = [
            _scaffold(
                "node-1", "tests/test_owned.py",
                {"implements": ["C05"], "verifies": []},
            ),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(
                planner_module._delta_test_write_errors(
                    nodes, Path(tmp)), [])

    def test_existing_rewrite_still_banned_even_with_sibling(self):
        # #149 Fix B is untouched: a standing test file rewritten
        # under implements=[] is banned outright -- an
        # implementing sibling does NOT rescue it.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tests").mkdir()
            (root / "tests" / "test_pairing_fixture.py").write_text(
                "x = 1\n")
            errors = planner_module._delta_test_write_errors(
                _campaign_shape(), root)
            self.assertEqual(len(errors), 1)
            self.assertIn("existing test file", errors[0])


class TestJudgeBackstop152(unittest.TestCase):
    def test_run1_shape_rejected_by_judge(self):
        # Run 1's brief carried failing_tests=[] (timeout door):
        # the #149 judge limb cannot fire; the #152 limb must.
        judge = Judge(RunBudget())
        brief = {"failed_nodes": [], "failing_tests": []}
        error = judge.validate_delta_plan(brief, _run1_shape())
        self.assertIsNotNone(error)
        self.assertIn("test_logstream_server_fast.py", error)
        self.assertIn("#152", error)

    def test_campaign_authoring_shape_passes_judge(self):
        judge = Judge(RunBudget())
        brief = {"failed_nodes": [], "failing_tests": []}
        self.assertIsNone(
            judge.validate_delta_plan(brief, _campaign_shape()))

    def test_no_sibling_existing_write_rejected_by_judge(self):
        # Regardless of new/existing: a verify-labelled test
        # write with no implementing sibling is rejected even
        # when the brief names no failing test in that file.
        judge = Judge(RunBudget())
        brief = {"failed_nodes": [], "failing_tests": []}
        nodes = [
            _scaffold(
                "node-1", "tests/test_logstream_store.py",
                {"implements": [], "verifies": ["C05"]},
            ),
        ]
        error = judge.validate_delta_plan(brief, nodes)
        self.assertIsNotNone(error)
        self.assertIn("test_logstream_store.py", error)


if __name__ == "__main__":
    unittest.main()
