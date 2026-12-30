"""QUEUE W4 Slice A: the planner declared-implements trap fix.

Named shapes, replayed from preserved records (raw fields copied
verbatim from the records cited; the validator reads only id /
assigned_claw / inputs.file_path / inputs.command /
inputs.clauses / differs_by, and those fields are exact):

- Run 236 (run-20261230T090903Z-bca6a3) planner_attempts.jsonl
  line 25, re-plan attempt 2: step_1 (scaffold) creates
  freetalon/notes/__main__.py declaring
  implements=[contract-C06-server-construction-server-py];
  step_2 (bash, writes nothing) declares
  implements=[contract-C02-clock-seam]. The brief's
  clause_system_facts (replan-brief-v001.json, same in both runs)
  land C06 (implement_passed, implement_nodes=[node-2],
  probe_failed=True) and do NOT land C02 (implement_passed=False).
  Pre-fix, the landed-clause exclusion erased step_1 from the
  declaring set, the written-path union read empty, and the delta
  was rejected declared_implements_no_impl_write even though it
  contains a non-test implementation write. Post-fix (A1: union
  over ALL implements-declaring nodes BEFORE the landed-clause
  exclusion): no such error.

- Run 240 (run-20261230T110301Z-b6026c) planner_attempts.jsonl
  lines 34/39/44 (call 2, attempts 1-3): the delta records are the
  SAME shape as run 236 attempt 2 (step_1 present, writing
  __main__.py, declaring landed C06; step_2 bash declaring C02),
  and the brief facts are identical, so the same verdict must
  follow. The diagnosis's "(bash-only declaration, no writing
  node)" parenthetical describes the POST-exclusion declaring
  set, not the raw delta; the distilled shape it names -- a sole
  non-writing bash declaring node and NO writing node anywhere in
  the delta -- is the counter-shape pinned below and must still
  be rejected.

- A2 shape (diagnosis section 6, A2): the sole declaring node is
  a non-writing bash verifier and another node in the same delta
  writes a non-test file without declaring implements:
  the declaration is attributed to the writing node instead of
  rejecting. Counter-shape: the other node writes only a test
  file -- still rejected.

- #155 v004 shape (run-1 v004, pinned in test_backlog_155.py):
  one declaring node writing ONLY a test file, no implementation
  write anywhere -- still rejected (asserted here too, so this
  file stands alone).
"""

from __future__ import annotations

import unittest

from freetalon.orchestrator import planner as planner_module
from freetalon.orchestrator.judge import Judge, RunBudget
from freetalon.orchestrator.models import PlanNode

C02 = "contract-C02-clock-seam"
C06 = "contract-C06-server-construction-server-py"

VERIFIES_236 = [
    "change-request-C01-1-tags-on-notes",
    "change-request-C02-2-filtered-listing",
    "change-request-C03-3-bulk-create",
    "change-request-C04-4-what-does-not-change",
    "contract-C01-record-fields",
    "contract-C02-clock-seam",
    "contract-C04-persistence",
    "contract-C06-server-construction-server-py",
]

COMMAND_236 = (
    "cd /home/seeker/freetalon-workspace/tools/heldout/worktrees/"
    "b-0d8e5406-run236 && ./.venv/bin/python -m unittest "
    "freetalon.notes.tests.test_change_request -v"
)
COMMAND_240 = (
    "cd /home/seeker/freetalon-workspace/tools/heldout/worktrees/"
    "b-0d8e5406-run240 && ./.venv/bin/python -m unittest "
    "freetalon.notes.tests.test_change_request -v"
)


def _facts():
    """clause_system_facts from replan-brief-v001.json (runs 236
    and 240 carry identical entries for C02/C06)."""
    return {
        C06: {
            "implement_nodes": ["node-2"],
            "verify_nodes": ["node-5"],
            "failed_verify_nodes": [],
            "implement_passed": True,
            "probe_failed": True,
        },
        C02: {
            "implement_nodes": ["node-5"],
            "verify_nodes": ["node-5"],
            "failed_verify_nodes": [],
            "implement_passed": False,
            "probe_failed": False,
        },
    }


def _run236_attempt2_nodes(command=COMMAND_236):
    """Run 236 attempt-2 delta (planner_attempts.jsonl line 25);
    run 240 call-2 attempts carry the identical node shape."""
    return [
        PlanNode(
            id="step_1",
            objective="create freetalon/notes/__main__.py",
            assigned_claw="scaffold",
            inputs={
                "file_path": "freetalon/notes/__main__.py",
                "content_intent": "entry point",
                "clauses": {"implements": [C06], "verifies": []},
            },
            criteria=[{"type": "file_exists"}],
        ),
        PlanNode(
            id="step_2",
            objective="run the notes change-request tests",
            assigned_claw="bash",
            inputs={
                "command": command,
                "clauses": {
                    "implements": [C02],
                    "verifies": list(VERIFIES_236),
                },
            },
            criteria=[{"type": "exit_code", "equals": 0}],
        ),
    ]


def _bash_declaring_node(node_id="step_2", command=COMMAND_236):
    return PlanNode(
        id=node_id,
        objective="run the notes change-request tests",
        assigned_claw="bash",
        inputs={
            "command": command,
            "clauses": {"implements": [C02], "verifies": list(VERIFIES_236)},
        },
        criteria=[{"type": "exit_code", "equals": 0}],
    )


def _scaffold(node_id, target, implements):
    return PlanNode(
        id=node_id,
        objective=f"write {target}",
        assigned_claw="scaffold",
        inputs={
            "file_path": target,
            "content": "VALUE = 1\n",
            "clauses": {"implements": list(implements), "verifies": []},
        },
        criteria=[{"type": "file_exists"}],
    )


class TestW4SliceAPlanner(unittest.TestCase):
    def test_run236_attempt2_delta_accepted(self):
        # A1: step_1's __main__.py write counts toward the union
        # even though step_1 is landed-excluded from the declaring
        # set. Pre-fix this returned exactly one
        # declared_implements_no_impl_write error.
        self.assertEqual(
            planner_module._delta_declared_implements_errors(
                _run236_attempt2_nodes(), _facts()
            ),
            [],
        )

    def test_run240_call2_delta_accepted(self):
        # Same raw shape as run 236 attempt 2 (see module
        # docstring): identical facts, identical verdict.
        self.assertEqual(
            planner_module._delta_declared_implements_errors(
                _run236_attempt2_nodes(command=COMMAND_240), _facts()
            ),
            [],
        )

    def test_bash_only_declaration_no_writing_node_rejected(self):
        # The distilled run-240 counter-shape: sole declaring node
        # is a non-writing bash node, no node in the delta writes
        # anything. The #155 guard keeps its teeth.
        errors = planner_module._delta_declared_implements_errors(
            [_bash_declaring_node()], _facts()
        )
        self.assertEqual(len(errors), 1)
        self.assertIn("declared_implements_no_impl_write", errors[0])

    def test_a2_bash_declaring_sibling_writes_impl_accepted(self):
        # A2: sole declaring node is the non-writing bash verifier;
        # a sibling writes a non-test file (declaring nothing).
        nodes = [
            _scaffold("step_1", "freetalon/notes/__main__.py", []),
            _bash_declaring_node(),
        ]
        self.assertEqual(
            planner_module._delta_declared_implements_errors(
                nodes, _facts()
            ),
            [],
        )

    def test_a2_bash_declaring_sibling_writes_test_only_rejected(self):
        nodes = [
            _scaffold("step_1", "tests/test_notes_change_request.py", []),
            _bash_declaring_node(),
        ]
        errors = planner_module._delta_declared_implements_errors(
            nodes, _facts()
        )
        self.assertEqual(len(errors), 1)
        self.assertIn("declared_implements_no_impl_write", errors[0])

    def test_v004_test_only_shape_still_rejected(self):
        # #155 v004: declaring node writes only a test file, no
        # implementation write anywhere in the delta.
        nodes = [
            _scaffold(
                "node-1",
                "tests/test_logstream_server.py",
                ["C08", "C09", "C10"],
            ),
            PlanNode(
                id="node-2",
                objective="run the server tests",
                assigned_claw="bash",
                inputs={
                    "command": (
                        "./.venv/bin/python -m unittest "
                        "tests.test_logstream_server"
                    ),
                    "clauses": {
                        "implements": [],
                        "verifies": ["C08", "C09", "C10"],
                    },
                },
                criteria=[{"type": "exit_code", "equals": 0}],
            ),
        ]
        errors = planner_module._delta_declared_implements_errors(nodes)
        self.assertEqual(len(errors), 1)
        self.assertIn("declared_implements_no_impl_write", errors[0])


class TestW4SliceAJudgeMirror(unittest.TestCase):
    """The judge-side #155 limb is a mirror of the planner limb
    (judge.py _delta_declared_implements_error): the same trap
    would re-fire at the delta gate, so the same fix applies."""

    def _validate(self, nodes, facts_marker="absent"):
        brief = {"failed_nodes": [], "failing_tests": []}
        if facts_marker != "absent":
            brief["clause_system_facts"] = facts_marker
        return Judge(RunBudget()).validate_delta_plan(brief, nodes)

    def test_run236_attempt2_delta_accepted_at_judge(self):
        self.assertIsNone(
            self._validate(_run236_attempt2_nodes(), _facts())
        )

    def test_bash_only_declaration_rejected_at_judge(self):
        error = self._validate([_bash_declaring_node()], _facts())
        self.assertIsNotNone(error)
        self.assertIn("declared_implements_no_impl_write", error)


if __name__ == "__main__":
    unittest.main()
