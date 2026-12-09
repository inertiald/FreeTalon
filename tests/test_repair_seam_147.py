"""BACKLOG #147: Task C repair-seam fix (diagnosis at e96a252, runs 3+4).

Four fixes, each with a falsifiable unit-level replay of the
observed run 3 / run 4 shapes:

1. Seam guard: local repair declines a test-file target, above all
   when the traceback lands in an implementation file.
2. Delta validator: (a) the system-facts split keeps an anchor
   clause must-implement per shared-verifier group, so the run-4
   one-node verify-only plan (implements [] everywhere) is
   rejected by clause_delta_errors; (b) pytest / absolute-path
   verify commands are rejected instead of spending budget.
3. Brief diagnostics: the implementation traceback (frames + first
   exception line) rides the brief, not just the unittest tail.
4. Clause granularity: a shared monolithic verify node that fails
   with some tests passing leaves its clauses unverified, not
   failed; a sole-clause verifier still fails its clause.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from freetalon.orchestrator import planner as planner_module
from freetalon.orchestrator.contract_clauses import (
    clause_delta_errors,
    clause_states,
)
from freetalon.orchestrator.judge import Judge, implementation_traceback
from freetalon.orchestrator.models import (
    ExecutionPlan,
    GoalContract,
    PlanNode,
    PlanStatus,
    RunBudget,
    TaskIntent,
)

SERVER_SRC = '''\
class Handler:
    def do_GET(self):
        count = len(store.records)
        return count
'''

TEST_SRC = '''\
import unittest


class TestHealth(unittest.TestCase):
    def test_health_empty(self):
        self.assertEqual(1, 2)
'''

DIAG = (
    'Traceback (most recent call last):\n'
    '  File "server.py", line 3, in do_GET\n'
    "AttributeError: 'LogStreamStore' object has no attribute 'records'\n"
    '  File "tests/test_logstream_server.py", line 6, in test_health_empty\n'
    'AssertionError: 1 != 2\n'
    'Ran 25 tests in 1.0s\nFAILED (errors=2)\n'
)


def _write_node(node_id, target, content, clauses=None):
    inputs = {"file_path": target, "content": content}
    if clauses is not None:
        inputs["clauses"] = clauses
    return PlanNode(
        id=node_id, objective=f"write {target}", assigned_claw="scaffold",
        inputs=inputs, status=PlanStatus.COMPLETED,
        criteria=[{"type": "file_exists"}],
    )


def _failed_node(node_id="node-9", command="./.venv/bin/python -m unittest tests.test_logstream_server"):
    return PlanNode(
        id=node_id, objective="run server tests", assigned_claw="bash",
        inputs={"command": command, "stderr": DIAG},
        status=PlanStatus.FAILED,
        measurement={"verdict": "FAIL", "results": [
            {"measured": True, "passed": False,
             "criterion": {"type": "exit_code", "equals": 0}}]},
        criteria=[{"type": "exit_code", "equals": 0}],
    )


class TestSeamGuard(unittest.TestCase):
    def _plan_and_brief(self, root: Path):
        (root / "server.py").write_text(SERVER_SRC)
        (root / "tests").mkdir(exist_ok=True)
        (root / "tests" / "test_logstream_server.py").write_text(TEST_SRC)
        nodes = [
            _write_node("node-3", "server.py", SERVER_SRC),
            _write_node("node-7", "tests/test_logstream_server.py", TEST_SRC),
            _failed_node(),
        ]
        plan = ExecutionPlan(
            plan_id="p147", intent=TaskIntent(goal="build it"),
            nodes=nodes, metadata={"repo_root": str(root)},
        )
        brief = {"failed_nodes": [{
            "id": "node-9",
            "measurement": nodes[2].measurement,
            "diagnostics": DIAG,
            "inputs": dict(nodes[2].inputs),
        }]}
        return plan, brief

    def test_test_target_with_impl_traceback_is_declined(self):
        with tempfile.TemporaryDirectory() as tmp:
            plan, brief = self._plan_and_brief(Path(tmp))
            target, decline = planner_module._local_repair_target(
                plan, brief, Path(tmp))
            self.assertIsNone(target)
            self.assertIsNotNone(decline)
            self.assertIn(decline[0], (
                "test_target_impl_traceback", "test_file_target"))

    def test_is_test_file_path(self):
        f = planner_module._is_test_file_path
        self.assertTrue(f("tests/test_logstream_server.py"))
        self.assertTrue(f("/x/test_health.py"))
        self.assertTrue(f("foo_test.py"))
        self.assertFalse(f("freetalon/orchestrator/planner.py"))
        self.assertFalse(f("server.py"))


CLAUSES = [
    {"id": "C08", "heading": "http api"},
    {"id": "C09", "heading": "server construction"},
    {"id": "C10", "heading": "configuration"},
]


class TestDeltaValidator(unittest.TestCase):
    def test_system_facts_split_keeps_anchor(self):
        brief = {
            "uncovered_clauses": [
                {"id": c["id"], "reasons": ["every verification node failed"],
                 "state": "failed", "verify_nodes": ["node-9"]}
                for c in CLAUSES],
            "clause_system_facts": {
                c["id"]: {
                    "implement_passed": True, "probe_failed": False,
                    "failed_verify_nodes": ["node-9"],
                    "verify_nodes": ["node-9"],
                } for c in CLAUSES},
        }
        must, verify_only = planner_module._replan_required_clause_split(
            brief, CLAUSES)
        self.assertTrue(must, "anchor clause must stay must-implement")
        self.assertEqual(sorted(must + verify_only), ["C08", "C09", "C10"])

    def test_run4_degenerate_plan_rejected(self):
        # run 4 v4 shape: one node, verifies all, implements nothing
        node = PlanNode(
            id="node-1", objective="verify only", assigned_claw="bash",
            inputs={"command": "./.venv/bin/python -m unittest tests.test_logstream_server",
                    "clauses": {"implements": [], "verifies": ["C08", "C09", "C10"]}},
            criteria=[{"type": "exit_code", "equals": 0}],
        )
        errors = clause_delta_errors([node], CLAUSES, ["C08", "C09", "C10"])
        self.assertTrue(errors)
        self.assertTrue(any("not implemented" in e for e in errors))

    def test_verify_command_errors(self):
        def node(cmd):
            return PlanNode(id="n1", objective="v", assigned_claw="bash",
                            inputs={"command": cmd},
                            criteria=[{"type": "exit_code", "equals": 0}])
        bad1 = planner_module._delta_verify_command_errors(
            [node("/home/seeker/projects/FreeTalon/.venv/bin/python -m pytest tests/test_logstream_server.py -v")])
        self.assertTrue(bad1)
        bad2 = planner_module._delta_verify_command_errors(
            [node("./.venv/bin/python -m pytest tests/x.py")])
        self.assertTrue(bad2)
        bad3 = planner_module._delta_verify_command_errors(
            [node("/usr/bin/python3 -m unittest tests.x")])
        self.assertTrue(bad3)
        good = planner_module._delta_verify_command_errors(
            [node("./.venv/bin/python -m unittest tests.test_logstream_server")])
        self.assertEqual(good, [])


class TestBriefTraceback(unittest.TestCase):
    def test_implementation_traceback_extracted(self):
        node = _failed_node()
        text = implementation_traceback(node)
        self.assertIn("server.py", text)
        self.assertIn("AttributeError", text)
        self.assertNotIn("test_logstream_server.py\", line 6", text)

    def test_brief_carries_traceback(self):
        node = _failed_node()
        judge = Judge(RunBudget())
        contract = GoalContract(objective="build it")
        plan = ExecutionPlan(plan_id="p", intent=TaskIntent(goal="build it"),
                             nodes=[node])
        brief = judge.build_replan_brief(contract, plan, [], [], 1)
        entry = brief["failed_nodes"][0]
        self.assertIn("server.py", entry["implementation_traceback"])
        self.assertIn("AttributeError", entry["diagnostics"])


class TestClauseGranularity(unittest.TestCase):
    def _verify_node(self, clauses, ran=25, failed=2):
        out = (f"Ran {ran} tests in 1.0s\n"
               f"FAILED (errors={failed})\n")
        return PlanNode(
            id="node-9", objective="run module", assigned_claw="bash",
            inputs={"command": "./.venv/bin/python -m unittest tests.test_logstream_server",
                    "stderr": out,
                    "clauses": {"implements": [], "verifies": clauses}},
            status=PlanStatus.FAILED,
            criteria=[{"type": "exit_code", "equals": 0}],
        )

    def _impl_node(self, clause):
        return PlanNode(
            id=f"impl-{clause}", objective="impl", assigned_claw="scaffold",
            inputs={"clauses": {"implements": [clause], "verifies": []}},
            status=PlanStatus.COMPLETED,
            criteria=[{"type": "file_exists"}],
        )

    def test_shared_partial_failure_is_unverified_not_failed(self):
        nodes = [self._impl_node(c["id"]) for c in CLAUSES]
        nodes.append(self._verify_node(["C08", "C09", "C10"]))
        states = clause_states(CLAUSES, nodes, [])
        for c in CLAUSES:
            self.assertEqual(states[c["id"]]["state"], "unverified",
                             states[c["id"]])

    def test_sole_verifier_failure_still_failed(self):
        nodes = [self._impl_node("C08"), self._verify_node(["C08"])]
        states = clause_states(CLAUSES[:1], nodes, [])
        self.assertEqual(states["C08"]["state"], "failed")


LIVE_CLAUSES = [{"id": f"C{i:02d}", "heading": f"clause {i}"} for i in range(1, 11)]
STORE_IDS = [f"C{i:02d}" for i in range(1, 8)]
SERVER_IDS = [f"C{i:02d}" for i in range(8, 11)]


def _live_brief(failing_tests=None):
    """The 470f8fa live brief shape: every clause "unverified",
    shared monolithic verifiers in the system facts, one failed
    module-run node for the store tests."""
    facts = {}
    for cid in STORE_IDS:
        facts[cid] = {
            "implement_passed": True, "probe_failed": False,
            "failed_verify_nodes": ["node-8"],
            "verify_nodes": ["node-8", "node-10"],
        }
    for cid in SERVER_IDS:
        facts[cid] = {
            "implement_passed": True, "probe_failed": False,
            "failed_verify_nodes": ["node-9"],
            "verify_nodes": ["node-9", "node-10"],
        }
    brief = {
        "uncovered_clauses": [
            {"id": c["id"], "reasons": ["verification node has not passed"],
             "state": "unverified"}
            for c in LIVE_CLAUSES
        ],
        "clause_system_facts": facts,
        "failed_nodes": [{
            "id": "node-8",
            "objective": "run store tests",
            "assigned_claw": "bash",
            "inputs": {
                "command": (
                    "cd /wt && ./.venv/bin/python -m unittest "
                    "tests.test_logstream_store"
                ),
                "clauses": {"implements": [], "verifies": list(STORE_IDS)},
                "stderr": (
                    "FAIL: test_windows_as_floats "
                    "(tests.test_logstream_store.TestLogStreamStore."
                    "test_windows_as_floats)"
                ),
            },
            "diagnostics": (
                "AssertionError: 0 is not an instance of <class 'float'>"
            ),
        }],
    }
    if failing_tests is not None:
        brief["failing_tests"] = failing_tests
    return brief


class TestAnchorOnFailingTests149(unittest.TestCase):
    FAILING = [
        "tests.test_logstream_store.TestLogStreamStore.test_windows_as_floats"
    ]

    def test_live_shape_without_failing_tests_is_all_verify_only(self):
        # Control: the pre-#149 behaviour on this brief shape --
        # the facts pass classifies the whole required set
        # verify-only because no entry state is "failed".
        must, verify_only = planner_module._replan_required_clause_split(
            _live_brief(), LIVE_CLAUSES)
        self.assertEqual(must, [])
        self.assertEqual(sorted(verify_only), STORE_IDS + SERVER_IDS)

    def test_failing_tests_anchor_the_exercised_clauses(self):
        must, verify_only = planner_module._replan_required_clause_split(
            _live_brief(self.FAILING), LIVE_CLAUSES)
        self.assertEqual(sorted(must), STORE_IDS)
        self.assertEqual(sorted(verify_only), SERVER_IDS)

    def test_end_to_end_split_into_validator_rejects_degenerate(self):
        # The seam the #147 tests missed: the LIVE split output fed
        # into clause_delta_errors. The run-2/3/4 v002 shape (one
        # verify-only node, implements [] everywhere) must be
        # rejected for the anchored clauses.
        _must, verify_only = planner_module._replan_required_clause_split(
            _live_brief(self.FAILING), LIVE_CLAUSES)
        node = PlanNode(
            id="node-1", objective="verify only", assigned_claw="bash",
            inputs={
                "command": "./.venv/bin/python -m unittest discover",
                "clauses": {
                    "implements": [],
                    "verifies": [c["id"] for c in LIVE_CLAUSES],
                },
            },
            criteria=[{"type": "exit_code", "equals": 0}],
        )
        errors = clause_delta_errors(
            [node], LIVE_CLAUSES, [c["id"] for c in LIVE_CLAUSES],
            verify_only_ids=verify_only,
        )
        self.assertTrue(any("not implemented" in e for e in errors), errors)

    def test_end_to_end_control_without_failing_tests_accepts(self):
        _must, verify_only = planner_module._replan_required_clause_split(
            _live_brief(), LIVE_CLAUSES)
        node = PlanNode(
            id="node-1", objective="verify only", assigned_claw="bash",
            inputs={
                "command": "./.venv/bin/python -m unittest discover",
                "clauses": {
                    "implements": [],
                    "verifies": [c["id"] for c in LIVE_CLAUSES],
                },
            },
            criteria=[{"type": "exit_code", "equals": 0}],
        )
        errors = clause_delta_errors(
            [node], LIVE_CLAUSES, [c["id"] for c in LIVE_CLAUSES],
            verify_only_ids=verify_only,
        )
        self.assertEqual(errors, [])


class TestDeltaTestWrite149(unittest.TestCase):
    def _scaffold(self, target, clauses):
        return PlanNode(
            id="node-1", objective=f"write {target}",
            assigned_claw="scaffold",
            inputs={"file_path": target, "content": "x = 1\n",
                    "clauses": clauses},
            criteria=[{"type": "file_exists"}],
        )

    def test_verify_labelled_test_write_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tests").mkdir()
            (root / "tests" / "test_logstream_store.py").write_text(
                "x = 1\n")
            node = self._scaffold(
                "tests/test_logstream_store.py",
                {"implements": [], "verifies": ["C05"]},
            )
            errors = planner_module._delta_test_write_errors([node], root)
            self.assertEqual(len(errors), 1)
            self.assertIn("test_write_in_delta", errors[0])

    def test_owned_test_write_passes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tests").mkdir()
            (root / "tests" / "test_logstream_store.py").write_text(
                "x = 1\n")
            node = self._scaffold(
                "tests/test_logstream_store.py",
                {"implements": ["C05"], "verifies": []},
            )
            self.assertEqual(
                planner_module._delta_test_write_errors([node], root), [])

    def test_new_test_file_creation_passes(self):
        # Campaign build 7's shape: the delta AUTHORS a test
        # fixture that does not stand in the tree yet, under a
        # verifies declaration -- authoring, not a rewrite of the
        # measurement. #152 fixture adjustment (documented): as
        # originally written this fixture was a SINGLE node with
        # no implementing sibling -- that is itself the #152
        # violation shape, not build 7's shape (build 7's delta
        # pairs the fixture node with a sibling implementing the
        # verified clause). The fixture now carries that sibling,
        # minimally, matching the real campaign shape; the rule
        # was not weakened to fit it.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            node = self._scaffold(
                "tests/test_pairing_fixture.py",
                {"implements": [], "verifies": ["C05"]},
            )
            sibling = PlanNode(
                id="node-0", objective="implement the pairing server",
                assigned_claw="scaffold",
                inputs={"file_path": "freetalon/pairing/server.py",
                        "content": "x = 1\n",
                        "clauses": {"implements": ["C05"], "verifies": []}},
                criteria=[{"type": "file_exists"}],
            )
            self.assertEqual(
                planner_module._delta_test_write_errors(
                    [sibling, node], root), [])

    def test_implementation_write_unaffected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "freetalon" / "logstream").mkdir(parents=True)
            (root / "freetalon" / "logstream" / "store.py").write_text(
                "x = 1\n")
            node = self._scaffold(
                "freetalon/logstream/store.py",
                {"implements": [], "verifies": ["C05"]},
            )
            self.assertEqual(
                planner_module._delta_test_write_errors([node], root), [])

    def test_judge_delta_gate_rejects_test_write(self):
        judge = Judge(RunBudget())
        brief = {
            "failed_nodes": [],
            "failing_tests": [
                "tests.test_logstream_store.TestLogStreamStore."
                "test_windows_as_floats"
            ],
        }
        node = self._scaffold(
            "tests/test_logstream_store.py",
            {"implements": [], "verifies": ["C05"]},
        )
        error = judge.validate_delta_plan(brief, [node])
        self.assertIsNotNone(error)
        self.assertIn("test_logstream_store.py", error)

    def test_judge_delta_gate_allows_owned_test_write(self):
        judge = Judge(RunBudget())
        brief = {
            "failed_nodes": [],
            "failing_tests": [
                "tests.test_logstream_store.TestLogStreamStore."
                "test_windows_as_floats"
            ],
        }
        node = self._scaffold(
            "tests/test_logstream_store.py",
            {"implements": ["C05"], "verifies": []},
        )
        # #155 fixture re-pin (documented; the rule was NOT weakened
        # to fit this fixture): under the declared-vs-actual limb a
        # declaration alone no longer owns a test-only delta -- the
        # owned test repair stays legal only carrying the system's
        # repair note. The note below is stamped in the repair
        # path's own form ("node-local repair: ... rewritten in
        # response to the measured failure at ..."); parse strips
        # any planner-emitted differs_by, so a note present at this
        # gate is system-stamped by construction. The shape under
        # test (a single implements-declaring node writing only the
        # owned test file) is unchanged. The same shape WITHOUT the
        # note is pinned rejected in tests/test_backlog_155.py.
        node.differs_by = (
            "node-local repair: TestLogStreamStore rewritten in "
            "response to the measured failure at node-1 "
            "(tests.test_logstream_store.TestLogStreamStore."
            "test_windows_as_floats)"
        )
        self.assertIsNone(judge.validate_delta_plan(brief, [node]))


class TestDeltaVerifyCommand149(unittest.TestCase):
    def _errors(self, command):
        node = PlanNode(
            id="n1", objective="v", assigned_claw="bash",
            inputs={"command": command},
            criteria=[{"type": "exit_code", "equals": 0}],
        )
        return planner_module._delta_verify_command_errors([node])

    def test_bare_python_rejected(self):
        self.assertTrue(self._errors(
            "python -m unittest tests.test_logstream_store"))

    def test_bare_python_after_cd_rejected(self):
        self.assertTrue(self._errors(
            "cd /home/x/wt && python -m unittest tests.test_logstream_store"))

    def test_bare_python3_probe_rejected(self):
        self.assertTrue(self._errors("python3 -c \"import freetalon\""))

    def test_absolute_interpreter_in_later_segment_rejected(self):
        self.assertTrue(self._errors(
            "./.venv/bin/python -m unittest tests.x && "
            "/usr/bin/python3 -m unittest tests.y"))

    def test_worktree_form_with_env_prefix_ok(self):
        self.assertEqual(self._errors(
            "PYTHONPATH=. ./.venv/bin/python -m unittest "
            "tests.test_logstream_store"), [])


RUN1_STDERR = (
    "Traceback (most recent call last):\n"
    '  File "/usr/lib/python3.12/socketserver.py", line 691, '
    "in process_request_thread\n"
    '  File "/usr/lib/python3.12/http/server.py", line 123, '
    "in handle_one_request\n"
    '  File "/home/seeker/freetalon-workspace/tools/heldout/worktrees/'
    'c-run1/freetalon/logstream/server.py", line 191, in do_GET\n'
    '  File "/home/seeker/freetalon-workspace/tools/heldout/worktrees/'
    'c-run1/freetalon/logstream/server.py", line 88, in _handle_request\n'
    "UnboundLocalError: cannot access local variable 'logical_path'\n"
    "Traceback (most recent call last):\n"
    '  File "/usr/lib/python3.12/socketserver.py", line 316, '
    "in finish_request\n"
    "http.client.RemoteDisconnected: Remote end closed connection "
    "without response\n"
)


class TestImplementationTraceback149(unittest.TestCase):
    def _node(self):
        return PlanNode(
            id="node-9", objective="run server tests",
            assigned_claw="bash",
            inputs={
                "command": (
                    "./.venv/bin/python -m unittest "
                    "tests.test_logstream_server"
                ),
                "stderr": RUN1_STDERR,
            },
            status=PlanStatus.FAILED,
            criteria=[{"type": "exit_code", "equals": 0}],
        )

    def _assert_run1_shape(self, text):
        self.assertIn('server.py", line 88', text)
        self.assertIn("UnboundLocalError", text)
        self.assertNotIn("socketserver", text)
        self.assertNotIn("RemoteDisconnected", text)

    def test_worktree_frames_only_with_root(self):
        text = implementation_traceback(
            self._node(),
            worktree_root=(
                "/home/seeker/freetalon-workspace/tools/heldout/"
                "worktrees/c-run1"
            ),
        )
        self._assert_run1_shape(text)

    def test_stdlib_frames_excluded_without_context(self):
        self._assert_run1_shape(implementation_traceback(self._node()))

    def test_produced_files_restriction(self):
        text = implementation_traceback(
            self._node(),
            produced_files=["freetalon/logstream/server.py"],
        )
        self._assert_run1_shape(text)


if __name__ == "__main__":
    unittest.main()
