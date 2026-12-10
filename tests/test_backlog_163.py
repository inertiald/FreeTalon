"""BACKLOG #163 (B1): the materialized-diff gate at candidate
acceptance (keeper adjudication of verification #6 diagnosis B).

Verification #6 run 30 (loop run-20261210T102403Z-89d0d4) produced
two un-noted test-only tree diffs (v002->v003 and v003->v004,
changed=tests/test_logstream.py, no #156 system note) through
deltas every declared-form gate accepted: node-2 declared
implements and "wrote" freetalon/logstream/server.py, and node-3
declared implements and wrote only the test file. The transitions
were test-only only in MATERIALIZED fact -- in both versions the
server.py fill outcome is content_equals_existing: True (the
"fix" reproduced the standing file byte-for-byte) -- and no loop
gate re-checked materialization; only the scorer's post-hoc
tree-diff saw the shape.

The gate (judge.validate_delta_plan's materialized limb, fed the
plan's repo_root by the loop) recomputes what will ACTUALLY change:
each declared write target's composed final content against the
standing tree. A declared-mixed delta that materializes test-only
is rejected at acceptance unless every node materially writing a
test file carries the system's repair note (differs_by) -- the
same terms a declared test-only delta must meet. #155's accepted
split shape (genuine note + a REAL sibling change) stays accepted;
so do real sibling changes, no-op fills inside otherwise-real
diffs, and every delta judged without a repo root.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from freetalon.orchestrator.judge import Judge, RunBudget
from freetalon.orchestrator.models import PlanNode

# Run 30's clause ids, verbatim from its preserved plans.
C = {
    "records": "C01-records",
    "windows": "C05-windows",
    "persistence": "C07-persistence",
    "http": "C08-http-api-server-py",
    "construction": "C09-server-construction-server-py",
    "config": "C10-configuration-env-only",
}

SERVER_PATH = "freetalon/logstream/server.py"
STORE_PATH = "freetalon/logstream/store.py"
TEST_PATH = "tests/test_logstream.py"

SERVER_V1 = (
    "from http.server import BaseHTTPRequestHandler\n\n\n"
    "class Handler(BaseHTTPRequestHandler):\n"
    "    def do_GET(self):\n"
    "        self.send_response(404)\n"
)
SERVER_V2 = SERVER_V1.replace("404", "200")
TEST_V1 = (
    "import unittest\n\n\n"
    "class TestLogstream(unittest.TestCase):\n"
    "    def test_records_recent_limit(self):\n"
    "        self.assertEqual(404, 404)\n"
)
TEST_V2 = TEST_V1.replace("404, 404", "200, 200")

SYSTEM_NOTE = (
    "system repair note: tests/test_logstream.py judged "
    "test-suspect by the system's own determination (#156)"
)


def _scaffold(node_id, target, content, clauses, differs_by=""):
    node = PlanNode(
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
    if differs_by:
        node.differs_by = differs_by
    return node


def _verify_node(verifies):
    return PlanNode(
        id="node-4",
        objective="run the logstream tests",
        assigned_claw="bash",
        inputs={
            "command": (
                "./.venv/bin/python -m unittest tests.test_logstream"
            ),
            "clauses": {"implements": [], "verifies": verifies},
        },
        criteria=[{"type": "exit_code", "equals": 0}],
    )


def _run30_nodes(version):
    """Run 30's shape, from its preserved plan-v003 / plan-v004:
    node-2 declares implements and fills server.py with the
    standing bytes (the content_equals_existing no-op); node-3
    declares implements and really edits only the test file;
    node-4 verifies. No node carries a system note."""
    if version == 3:
        server_clauses = [C["http"], C["construction"]]
        test_clauses = [C["http"], C["windows"]]
    else:
        server_clauses = [C["http"], C["construction"], C["config"]]
        test_clauses = [
            C["records"],
            "C02-level-vocabulary-exact-strings-no-synonyms",
            "C03-public-view",
            "C04-clock-seam",
            C["windows"],
            C["persistence"],
            C["http"],
            C["construction"],
            C["config"],
        ]
    return [
        _scaffold(
            "node-2",
            SERVER_PATH,
            SERVER_V1,
            {"implements": server_clauses, "verifies": []},
        ),
        _scaffold(
            "node-3",
            TEST_PATH,
            TEST_V2,
            {"implements": test_clauses, "verifies": []},
        ),
        _verify_node(test_clauses),
    ]


def _brief():
    return {
        "failed_nodes": [],
        "failing_tests": [
            "tests.test_logstream.TestLogstream."
            "test_records_recent_limit"
        ],
    }


class _TreeCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        (self.root / SERVER_PATH).parent.mkdir(parents=True)
        (self.root / SERVER_PATH).write_text(SERVER_V1, encoding="utf-8")
        (self.root / TEST_PATH).parent.mkdir(parents=True)
        (self.root / TEST_PATH).write_text(TEST_V1, encoding="utf-8")
        self.judge = Judge(RunBudget())

    def validate(self, nodes, **kwargs):
        return self.judge.validate_delta_plan(_brief(), nodes, **kwargs)


class TestRun30Replay163(_TreeCase):
    def test_v004_shape_rejected_on_materialized_diff(self):
        error = self.validate(_run30_nodes(4), repo_root=self.root)
        self.assertIsNotNone(error)
        self.assertIn("materialized_test_only_delta", error)
        self.assertIn(SERVER_PATH, error)
        self.assertIn(TEST_PATH, error)

    def test_v003_shape_rejected_on_materialized_diff(self):
        error = self.validate(_run30_nodes(3), repo_root=self.root)
        self.assertIsNotNone(error)
        self.assertIn("materialized_test_only_delta", error)

    def test_run30_shape_accepted_without_repo_root(self):
        # The gate is fed by the loop's repo_root; a caller that
        # does not supply one gets exactly the declared-form gate
        # (which accepts this shape -- the run-30 seam itself).
        self.assertIsNone(self.validate(_run30_nodes(4)))

    def test_verify_labelled_writer_with_noop_sibling_rejected(self):
        # The #152-carried form of the same shape: a verify-labelled
        # test writer whose implementing sibling's write is a
        # byte-identical no-op. Declared #152/#155 both pass it
        # (the sibling declares the verified clauses and a non-test
        # path); materially the diff is test-only and un-noted.
        nodes = [
            _scaffold(
                "node-2",
                SERVER_PATH,
                SERVER_V1,
                {
                    "implements": [C["http"], C["windows"]],
                    "verifies": [],
                },
            ),
            _scaffold(
                "node-3",
                TEST_PATH,
                TEST_V2,
                {
                    "implements": [],
                    "verifies": [C["http"], C["windows"]],
                },
            ),
            _verify_node([C["http"], C["windows"]]),
        ]
        brief = {"failed_nodes": [], "failing_tests": []}
        error = self.judge.validate_delta_plan(
            brief, nodes, repo_root=self.root
        )
        self.assertIsNotNone(error)
        self.assertIn("materialized_test_only_delta", error)

    def test_net_noop_across_nodes_rejected(self):
        # Composition is net: a real server.py change that a later
        # node in the same delta writes back to the standing bytes
        # materializes as nothing.
        nodes = _run30_nodes(4)
        nodes.insert(
            0,
            _scaffold(
                "node-0",
                SERVER_PATH,
                SERVER_V2,
                {"implements": [C["http"]], "verifies": []},
            ),
        )
        error = self.validate(nodes, repo_root=self.root)
        self.assertIsNotNone(error)
        self.assertIn("materialized_test_only_delta", error)


class TestPreservedShapes163(_TreeCase):
    def test_split_shape_with_real_sibling_change_accepted(self):
        # #155's accepted split shape, materialized: one declaring
        # node owns the test write, a declaring sibling REALLY
        # changes the implementation file.
        nodes = [
            _scaffold(
                "node-1",
                TEST_PATH,
                TEST_V2,
                {
                    "implements": [C["http"], C["construction"]],
                    "verifies": [],
                },
            ),
            _scaffold(
                "node-3",
                SERVER_PATH,
                SERVER_V2,
                {"implements": [C["construction"]], "verifies": []},
            ),
            _verify_node([C["http"], C["construction"]]),
        ]
        self.assertIsNone(self.validate(nodes, repo_root=self.root))

    def test_run30_shape_with_real_server_change_accepted(self):
        nodes = _run30_nodes(4)
        nodes[0].inputs["content"] = SERVER_V2
        self.assertIsNone(self.validate(nodes, repo_root=self.root))

    def test_noted_test_repair_with_noop_sibling_accepted(self):
        # The #156 channel: the test-writing node carries the
        # system's note; the sibling's no-op fill does not convert
        # the noted repair into a violation.
        nodes = [
            _scaffold(
                "node-2",
                SERVER_PATH,
                SERVER_V1,
                {
                    "implements": [C["http"], C["construction"]],
                    "verifies": [],
                },
            ),
            _scaffold(
                "node-3",
                TEST_PATH,
                TEST_V2,
                {"implements": [C["http"]], "verifies": []},
                differs_by=SYSTEM_NOTE,
            ),
            _verify_node([C["http"]]),
        ]
        self.assertIsNone(self.validate(nodes, repo_root=self.root))

    def test_noted_test_repair_alone_accepted(self):
        nodes = [
            _scaffold(
                "node-3",
                TEST_PATH,
                TEST_V2,
                {"implements": [C["http"]], "verifies": []},
                differs_by=SYSTEM_NOTE,
            ),
            _verify_node([C["http"]]),
        ]
        self.assertIsNone(self.validate(nodes, repo_root=self.root))

    def test_noop_fill_inside_otherwise_real_diff_accepted(self):
        # A no-op fill on one implementation file is not a
        # violation when another implementation file really
        # changes (here: created) in the same delta.
        nodes = _run30_nodes(4)
        nodes.append(
            _scaffold(
                "node-5",
                STORE_PATH,
                "class Store:\n    pass\n",
                {"implements": [C["persistence"]], "verifies": []},
            )
        )
        self.assertIsNone(self.validate(nodes, repo_root=self.root))

    def test_empty_materialized_diff_accepted(self):
        # Every write reproduces the standing bytes: the delta
        # changes nothing, which is not a test-only diff.
        nodes = _run30_nodes(4)
        nodes[1].inputs["content"] = TEST_V1
        self.assertIsNone(self.validate(nodes, repo_root=self.root))

    def test_unprovable_bash_write_counts_as_materialized(self):
        # A bash heredoc write of the implementation file cannot be
        # proven byte-identical at this layer, so it counts as a
        # real change and the gate stays silent (the gate fires
        # only on a fully provable no-op).
        command = (
            "cat > " + SERVER_PATH + " <<'EOF'\n"
            + SERVER_V1
            + "EOF"
        )
        bash_writer = PlanNode(
            id="node-2",
            objective="write the server module",
            assigned_claw="bash",
            inputs={
                "command": command,
                "clauses": {
                    "implements": [C["http"], C["construction"]],
                    "verifies": [],
                },
            },
            criteria=[{"type": "exit_code", "equals": 0}],
        )
        nodes = _run30_nodes(4)
        nodes[0] = bash_writer
        self.assertIsNone(self.validate(nodes, repo_root=self.root))


if __name__ == "__main__":
    unittest.main()
