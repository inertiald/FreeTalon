"""Delta legality for already-landed implementations (2026-12-21).

Named by the mislabel-sample diagnosis of Task B runs 58/59/60 at
bb8925c (stewbert/tracking/mislabel-sample-diagnosis-2026-12-21.md,
section 4 + smallest-next-slice):

- Runs 58+59 died terminally on #163 materialized_test_only_delta:
  the re-plan declared implementation writes to server.py / store.py
  that were byte-identical to the standing tree
  (content_equals_existing -- the v1 implementation had already
  landed and PASSed), so the materialized diff was test-only.
- Run 60 oscillated on #155 declared_implements_no_impl_write
  (implements declared, written paths test-only/empty) into the
  policy switch and a run-scoped ledger block.

The seam: a clause whose clause_system_facts show implement_passed
with named implement nodes already landed and PASSed in an earlier
version. A re-plan delta whose declared implementation is entirely
such clauses is satisfied / verify-only -- legal at both #155 limbs
(planner + judge) and at the #163 materialized limb. A clause that
never landed keeps every guard at full strength.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from freetalon.orchestrator import planner as planner_module
from freetalon.orchestrator.contract_clauses import landed_clause_ids
from freetalon.orchestrator.judge import Judge, RunBudget
from freetalon.orchestrator.models import PlanNode

SERVER_PATH = "freetalon/notes/server.py"
STORE_PATH = "freetalon/notes/store.py"
TEST_PATH = "tests/test_tags_and_bulk.py"

SERVER_V1 = "VALUE = 1\n"
STORE_V1 = "STORE = 1\n"
TEST_V1 = "import unittest\n\n\nclass T(unittest.TestCase):\n    pass\n"
TEST_V2 = TEST_V1.replace("pass", "pass\n    def test_new(self):\n        self.assertTrue(True)")

CLAUSES = ["C01", "C02", "C03"]


def _facts(passed=True, nodes=("node-1", "node-2")):
    return {
        clause: {
            "implement_nodes": list(nodes),
            "verify_nodes": ["node-5"],
            "failed_verify_nodes": [],
            "implement_passed": passed,
            "probe_failed": False,
        }
        for clause in CLAUSES
    }


def _scaffold(node_id, target, content, clauses):
    return PlanNode(
        id=node_id,
        objective=f"write {target}",
        assigned_claw="scaffold",
        inputs={
            "file_path": target,
            "content": content,
            "clauses": clauses,
        },
        criteria=[{"type": "file_exists"}],
    )


def _verify_node():
    return PlanNode(
        id="node-5",
        objective="run the notes tests",
        assigned_claw="bash",
        inputs={
            "command": "./.venv/bin/python -m unittest tests.test_tags_and_bulk",
            "clauses": {"implements": [], "verifies": list(CLAUSES)},
        },
        criteria=[{"type": "exit_code", "equals": 0}],
    )


def _run58_nodes():
    """Runs 58/59's combined-branch shape: implementation writes
    byte-identical to the standing tree plus a real test write."""
    return [
        _scaffold(
            "node-2", SERVER_PATH, SERVER_V1,
            {"implements": ["C01", "C02"], "verifies": []},
        ),
        _scaffold(
            "node-3", STORE_PATH, STORE_V1,
            {"implements": ["C03"], "verifies": []},
        ),
        _scaffold(
            "node-4", TEST_PATH, TEST_V2,
            {"implements": list(CLAUSES), "verifies": []},
        ),
        _verify_node(),
    ]


def _run60_nodes():
    """Run 60's shape: implements declared, written paths
    test-only (the implementation is not re-written at all)."""
    return [
        _scaffold(
            "node-4", TEST_PATH, TEST_V2,
            {"implements": list(CLAUSES), "verifies": []},
        ),
        _verify_node(),
    ]


class TestLandedClauseIds(unittest.TestCase):
    def test_passed_with_nodes_lands(self):
        self.assertEqual(landed_clause_ids(_facts()), set(CLAUSES))

    def test_passed_without_nodes_is_not_evidence(self):
        self.assertEqual(landed_clause_ids(_facts(nodes=())), set())

    def test_failed_implementation_does_not_land(self):
        self.assertEqual(landed_clause_ids(_facts(passed=False)), set())

    def test_absent_or_malformed_facts_land_nothing(self):
        self.assertEqual(landed_clause_ids(None), set())
        self.assertEqual(landed_clause_ids({"C01": "yes"}), set())


class _TreeCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        for path, content in (
            (SERVER_PATH, SERVER_V1),
            (STORE_PATH, STORE_V1),
            (TEST_PATH, TEST_V1),
        ):
            full = self.root / path
            full.parent.mkdir(parents=True, exist_ok=True)
            full.write_text(content, encoding="utf-8")
        self.judge = Judge(RunBudget())

    def validate(self, nodes, facts_marker="absent"):
        brief = {"failed_nodes": [], "failing_tests": []}
        if facts_marker != "absent":
            brief["clause_system_facts"] = facts_marker
        return self.judge.validate_delta_plan(
            brief, nodes, repo_root=self.root
        )


class TestMaterialized163DeltaLegality(_TreeCase):
    def test_a_landed_content_equals_existing_delta_accepted(self):
        # (a) content_equals_existing + prior PASS -> verify-only.
        self.assertIsNone(self.validate(_run58_nodes(), _facts()))

    def test_b_same_shape_without_facts_still_rejected(self):
        error = self.validate(_run58_nodes())
        self.assertIsNotNone(error)
        self.assertIn("materialized_test_only_delta", error)

    def test_b_same_shape_failed_implementation_still_rejected(self):
        error = self.validate(_run58_nodes(), _facts(passed=False))
        self.assertIsNotNone(error)
        self.assertIn("materialized_test_only_delta", error)

    def test_b_passed_flag_without_nodes_still_rejected(self):
        error = self.validate(_run58_nodes(), _facts(nodes=()))
        self.assertIsNotNone(error)
        self.assertIn("materialized_test_only_delta", error)

    def test_b_one_unlanded_clause_keeps_the_bar(self):
        facts = _facts()
        facts["C03"] = {
            "implement_nodes": [],
            "verify_nodes": ["node-5"],
            "failed_verify_nodes": [],
            "implement_passed": False,
            "probe_failed": False,
        }
        error = self.validate(_run58_nodes(), facts)
        self.assertIsNotNone(error)
        self.assertIn("materialized_test_only_delta", error)


class TestDeclared155DeltaLegality(_TreeCase):
    def test_a_landed_test_only_delta_accepted_at_judge(self):
        self.assertIsNone(self.validate(_run60_nodes(), _facts()))

    def test_b_never_landed_test_only_delta_rejected_at_judge(self):
        error = self.validate(_run60_nodes())
        self.assertIsNotNone(error)
        self.assertIn("declared_implements_no_impl_write", error)
        error = self.validate(_run60_nodes(), _facts(passed=False))
        self.assertIsNotNone(error)
        self.assertIn("declared_implements_no_impl_write", error)

    def test_a_landed_test_only_delta_accepted_at_planner(self):
        self.assertEqual(
            planner_module._delta_declared_implements_errors(
                _run60_nodes(), _facts()
            ),
            [],
        )

    def test_b_never_landed_test_only_delta_rejected_at_planner(self):
        for facts in (None, _facts(passed=False), _facts(nodes=())):
            errors = planner_module._delta_declared_implements_errors(
                _run60_nodes(), facts
            )
            self.assertEqual(len(errors), 1)
            self.assertIn("declared_implements_no_impl_write", errors[0])

    def test_c_run60_shape_does_not_oscillate(self):
        # (c) The run-60 loop existed because every re-plan attempt
        # re-hit the same #155 rejection, feeding the policy switch
        # and the run-scoped ledger. With the clauses landed, the
        # identical delta validates clean on every attempt at both
        # gates -- no rejection fingerprint is ever produced, so
        # there is nothing for the ledger to accrue.
        for _ in range(3):
            self.assertIsNone(self.validate(_run60_nodes(), _facts()))
            self.assertEqual(
                planner_module._delta_declared_implements_errors(
                    _run60_nodes(), _facts()
                ),
                [],
            )
            self.assertIsNone(self.validate(_run58_nodes(), _facts()))


if __name__ == "__main__":
    unittest.main()
