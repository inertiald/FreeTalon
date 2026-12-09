"""BACKLOG #155: declared-vs-actual diff check with the system
repair-note waiver (keeper adjudication of #154 piece (d)).

The f4b8b61 re-verification's run 1 produced the batch's one
test-only diff through an implements-DECLARING node (accepted
plan-v004): node-1 declared implements=[C08, C09, C10] and wrote
ONLY tests/test_logstream_server.py; no node wrote an
implementation file, and every in-loop gate read the declaration
and never the diff. The plan-level limb now rejects that shape at
planner and judge: when at least one node declares implements,
the declaring nodes' written-path union must contain a non-test
file -- unless the declaring nodes carry the system's own repair
note (differs_by).

The waiver is bound to the system's stamped channel, never to a
planner field: parse strips any model-emitted differs_by (the
fields are system-owned, written only by the repair path when it
splices a measured fix into a copied node), so a note that
reaches the validators is system-stamped by construction. The
planner-minted case is pinned below at the parse seam itself: a
raw response carrying differs_by is stripped, and the stripped
plan is then judged on its writes alone.
"""

from __future__ import annotations

import json
import unittest

from freetalon.orchestrator import planner as planner_module
from freetalon.orchestrator.judge import Judge, RunBudget
from freetalon.orchestrator.models import PlanNode
from freetalon.orchestrator.planner import parse_planner_response

CLAUSES = [
    {"id": "C08", "heading": "Persistence"},
    {"id": "C09", "heading": "HTTP API"},
    {"id": "C10", "heading": "Server construction"},
]

SYSTEM_NOTE = (
    "node-local repair: TestLogStreamServer rewritten in "
    "response to the measured failure at node-1 "
    "(tests.test_logstream_server.TestLogStreamServer.test_ok)"
)

TEST_CONTENT = (
    "import unittest\n\n\n"
    "class TestLogStreamServer(unittest.TestCase):\n"
    "    def test_ok(self):\n"
    "        self.assertEqual(200, 200)\n"
)


def _scaffold(node_id, target, clauses, differs_by=""):
    node = PlanNode(
        id=node_id,
        objective=f"write {target}",
        assigned_claw="scaffold",
        inputs={
            "file_path": target,
            "content": TEST_CONTENT,
            "clauses": clauses,
        },
        criteria=[{"type": "file_exists"}],
    )
    if differs_by:
        node.differs_by = differs_by
    return node


def _verify_node():
    return PlanNode(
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
    )


def _v004_nodes(differs_by=""):
    """Run-1 v004's shape: one implements-declaring node writing
    only the test file, one verify-only node, no implementation
    write anywhere in the plan."""
    return [
        _scaffold(
            "node-1",
            "tests/test_logstream_server.py",
            {"implements": ["C08", "C09", "C10"], "verifies": []},
            differs_by=differs_by,
        ),
        _verify_node(),
    ]


class TestDeclaredImplementsPlanner155(unittest.TestCase):
    def test_v004_shape_rejected_at_planner(self):
        errors = planner_module._delta_declared_implements_errors(
            _v004_nodes()
        )
        self.assertEqual(len(errors), 1)
        self.assertIn("declared_implements_no_impl_write", errors[0])
        self.assertIn("tests/test_logstream_server.py", errors[0])

    def test_owned_shape_with_system_note_accepted_at_planner(self):
        # The #149 owned test repair, arriving through the
        # system's repair channel (the declaring node carries the
        # stamped note): legal.
        self.assertEqual(
            planner_module._delta_declared_implements_errors(
                _v004_nodes(differs_by=SYSTEM_NOTE)
            ),
            [],
        )

    def test_note_on_non_declaring_node_does_not_waive(self):
        # The waiver binds to the declaring nodes themselves: a
        # note carried by the verify node does not excuse the
        # declaring node's test-only union.
        nodes = _v004_nodes()
        nodes[1].differs_by = SYSTEM_NOTE
        errors = planner_module._delta_declared_implements_errors(nodes)
        self.assertEqual(len(errors), 1)
        self.assertIn("declared_implements_no_impl_write", errors[0])

    def test_split_shape_accepted_at_planner(self):
        # One declaring node owns the test repair, a declaring
        # sibling writes the implementation: the plan-level union
        # carries a non-test file.
        nodes = _v004_nodes()
        nodes.append(
            _scaffold(
                "node-3",
                "freetalon/logstream/server.py",
                {"implements": ["C09"], "verifies": []},
            )
        )
        self.assertEqual(
            planner_module._delta_declared_implements_errors(nodes), []
        )

    def test_empty_union_rejected_at_planner(self):
        # The abstracted-write shape (declaring bash step whose
        # command writes nothing): the union is empty, which
        # contains no non-test file either.
        node = PlanNode(
            id="step_1",
            objective="Step step_1",
            assigned_claw="bash",
            inputs={
                "command": "true",
                "clauses": {"implements": ["C08"], "verifies": []},
            },
            criteria=[{"type": "exit_code", "equals": 0}],
        )
        errors = planner_module._delta_declared_implements_errors([node])
        self.assertEqual(len(errors), 1)
        self.assertIn("declared_implements_no_impl_write", errors[0])

    def test_no_declaring_nodes_silent(self):
        self.assertEqual(
            planner_module._delta_declared_implements_errors(
                [_verify_node()]
            ),
            [],
        )


class TestDeclaredImplementsJudge155(unittest.TestCase):
    def test_v004_shape_rejected_at_judge(self):
        judge = Judge(RunBudget())
        brief = {"failed_nodes": [], "failing_tests": []}
        error = judge.validate_delta_plan(brief, _v004_nodes())
        self.assertIsNotNone(error)
        self.assertIn("declared_implements_no_impl_write", error)

    def test_owned_shape_with_system_note_accepted_at_judge(self):
        judge = Judge(RunBudget())
        brief = {
            "failed_nodes": [],
            "failing_tests": [
                "tests.test_logstream_server.TestLogStreamServer."
                "test_ok"
            ],
        }
        self.assertIsNone(
            judge.validate_delta_plan(
                brief, _v004_nodes(differs_by=SYSTEM_NOTE)
            )
        )

    def test_split_shape_accepted_at_judge(self):
        judge = Judge(RunBudget())
        brief = {"failed_nodes": [], "failing_tests": []}
        nodes = _v004_nodes()
        nodes.append(
            _scaffold(
                "node-3",
                "freetalon/logstream/server.py",
                {"implements": ["C09"], "verifies": []},
            )
        )
        self.assertIsNone(judge.validate_delta_plan(brief, nodes))


def _raw_payload(nodes) -> str:
    return json.dumps({"nodes": nodes, "metadata": {}})


def _raw_scaffold(node_id, target, clauses, extra=None):
    node = {
        "id": node_id,
        "objective": f"write {target}",
        "depends_on": [],
        "assigned_claw": "scaffold",
        "inputs": {
            "file_path": target,
            "content": TEST_CONTENT,
            "clauses": clauses,
        },
        "outputs": [],
        "acceptance": ["The file exists."],
        "criteria": [{"type": "file_exists", "path": target}],
        "error": None,
    }
    if extra:
        node.update(extra)
    return node


class TestPlannerMintedNote155(unittest.TestCase):
    def test_minted_note_is_stripped_and_plan_rejected(self):
        # A planner response that mints its own differs_by: parse
        # strips the field (system-owned), so the waiver never
        # engages and the v004 shape is rejected on its writes.
        raw = [
            _raw_scaffold(
                "node-1",
                "tests/test_logstream_server.py",
                {"implements": ["C08", "C09", "C10"], "verifies": []},
                extra={"differs_by": "model prose claiming a repair"},
            ),
            {
                "id": "node-2",
                "objective": "run the server tests",
                "depends_on": ["node-1"],
                "assigned_claw": "bash",
                "inputs": {
                    "command": (
                        "./.venv/bin/python -m unittest "
                        "tests.test_logstream_server"
                    ),
                    "clauses": {
                        "implements": [],
                        "verifies": ["C08", "C09", "C10"],
                    },
                },
                "outputs": [],
                "acceptance": ["The tests run."],
                "criteria": [{"type": "exit_code", "equals": 0}],
                "error": None,
            },
        ]
        with self.assertRaises(Exception) as caught:
            parse_planner_response(
                _raw_payload(raw),
                clauses=CLAUSES,
                clause_mode="delta",
                clause_required=[],
                skeleton=True,
            )
        messages = [
            record.message
            for record in getattr(caught.exception, "plan_errors", [])
        ]
        self.assertTrue(
            any(
                "declared_implements_no_impl_write" in message
                for message in messages
            ),
            messages,
        )

    def test_minted_note_stripped_from_accepted_plan(self):
        # The seam itself, on a plan that is otherwise legal (the
        # declaring node writes an implementation file): the parse
        # succeeds and the model-emitted note is GONE -- the field
        # a validator later reads can only have been stamped by
        # the system.
        raw = [
            _raw_scaffold(
                "node-1",
                "freetalon/logstream/server.py",
                {"implements": ["C08", "C09", "C10"], "verifies": []},
                extra={"differs_by": "model prose claiming a repair"},
            ),
            {
                "id": "node-2",
                "objective": "run the server tests",
                "depends_on": ["node-1"],
                "assigned_claw": "bash",
                "inputs": {
                    "command": (
                        "./.venv/bin/python -m unittest "
                        "tests.test_logstream_server"
                    ),
                    "clauses": {
                        "implements": [],
                        "verifies": ["C08", "C09", "C10"],
                    },
                },
                "outputs": [],
                "acceptance": ["The tests run."],
                "criteria": [{"type": "exit_code", "equals": 0}],
                "error": None,
            },
        ]
        nodes, _metadata = parse_planner_response(
            _raw_payload(raw),
            clauses=CLAUSES,
            clause_mode="delta",
            clause_required=[],
            skeleton=True,
        )
        self.assertEqual(nodes[0].differs_by, "")


if __name__ == "__main__":
    unittest.main()
