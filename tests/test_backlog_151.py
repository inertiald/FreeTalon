"""BACKLOG #151: close the two doors the #149 verification found,
plus Fix C (the #149 item's deferred second session).

Part 2 -- the Fix A timeout door. Verification run 1 at
34121c8 (run-20261208T194535Z-d9e35f) failed by node TIMEOUT:
its re-plan brief carried failing_tests [] (no test could be
attributed), Fix A's anchor never engaged, the split went
all-verify-only, and the accepted delta implemented nothing.
The split now anchors on the failed nodes' exercised clauses
when the brief stamps a non-attributed failure (timeout
diagnostics or a converted escalation).

Part 3 -- Fix C, from the 470f8fa diagnosis: the stagnation
gate gains definition-level granularity -- verification run 3
at 34121c8 terminated on the gate although all three failing
test definitions had CHANGED across v001->v002 and v002 wrote
no implementation file -- and a non-terminal first hit (one
feedback retry per stagnation episode).

Part 1 (extending Fix B to NEW test files in delta mode) is
deliberately NOT implemented: the campaign authoring shape it
would ban is pinned legal in delta mode by the build 7/9/11
replan tests. See the #151 build report.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from freetalon.orchestrator import planner as planner_module
from freetalon.orchestrator.contract_clauses import clause_delta_errors
from freetalon.orchestrator.judge import Judge
from freetalon.orchestrator.models import (
    ExecutionPlan,
    GoalContract,
    PlanNode,
    PlanStatus,
    RunBudget,
    TaskIntent,
)

SERVER_CLAUSES = [
    {"id": "C08", "heading": "http api"},
    {"id": "C09", "heading": "server construction"},
    {"id": "C10", "heading": "configuration"},
]
SERVER_IDS = ["C08", "C09", "C10"]


def _timeout_brief(*, stamped: bool):
    """Verification run 1's brief shape: node-9 (the server-test
    runner) timed out, so no failing test could be attributed;
    the judge stamped the conversion + timeout diagnostics."""
    facts = {
        cid: {
            "implement_passed": True,
            "probe_failed": False,
            "failed_verify_nodes": ["node-9"],
            "verify_nodes": ["node-9", "node-10"],
        }
        for cid in SERVER_IDS
    }
    brief = {
        "uncovered_clauses": [
            {
                "id": cid,
                "reasons": ["verification node has not passed"],
                "state": "unverified",
            }
            for cid in SERVER_IDS
        ],
        "clause_system_facts": facts,
        "failing_tests": [],
        "failed_nodes": [
            {
                "id": "node-9",
                "objective": "run server tests",
                "assigned_claw": "bash",
                "inputs": {
                    "command": (
                        "cd /wt && ./.venv/bin/python -m unittest "
                        "tests.test_logstream_server"
                    ),
                    "clauses": {
                        "implements": [],
                        "verifies": list(SERVER_IDS),
                    },
                },
                "diagnostics": "node timed out after 300s",
            }
        ],
    }
    if stamped:
        brief["timeout_diagnostics"] = [
            {"node_id": "node-9", "attempts": 3}
        ]
        brief["escalation_conversion"] = {
            "failure_class": "timeout_retries_exhausted",
            "from_version": 1,
        }
    return brief


class TestTimeoutDoorAnchor151(unittest.TestCase):
    def test_control_without_stamps_stays_all_verify_only(self):
        # The 470f8fa control shape on the same brief: no
        # non-attribution stamps, so the facts pass classifies
        # the whole set verify-only and nothing anchors it.
        must, verify_only = planner_module._replan_required_clause_split(
            _timeout_brief(stamped=False), SERVER_CLAUSES
        )
        self.assertEqual(must, [])
        self.assertEqual(sorted(verify_only), SERVER_IDS)

    def test_timeout_brief_anchors_first_exercised_clause(self):
        must, verify_only = planner_module._replan_required_clause_split(
            _timeout_brief(stamped=True), SERVER_CLAUSES
        )
        self.assertEqual(must, ["C08"])
        self.assertEqual(sorted(verify_only), ["C09", "C10"])

    def test_timeout_anchor_rejects_run1_delta_end_to_end(self):
        # Run 1's accepted v002 shape -- every node implements
        # [], the only write is a NEW test file under a verifies
        # declaration -- fed the LIVE split output, the seam the
        # #147 tests missed and #149 closed for failing tests.
        _must, verify_only = planner_module._replan_required_clause_split(
            _timeout_brief(stamped=True), SERVER_CLAUSES
        )
        nodes = [
            PlanNode(
                id="node-2",
                objective="author fast server tests",
                assigned_claw="scaffold",
                inputs={
                    "file_path": "tests/test_logstream_server_fast.py",
                    "content": "x = 1\n",
                    "clauses": {
                        "implements": [],
                        "verifies": list(SERVER_IDS),
                    },
                },
                criteria=[{"type": "file_exists"}],
            ),
            PlanNode(
                id="node-3",
                objective="run fast server tests",
                assigned_claw="bash",
                inputs={
                    "command": (
                        "./.venv/bin/python -m unittest "
                        "tests.test_logstream_server_fast"
                    ),
                    "clauses": {
                        "implements": [],
                        "verifies": list(SERVER_IDS),
                    },
                },
                criteria=[{"type": "exit_code", "equals": 0}],
            ),
        ]
        errors = clause_delta_errors(
            nodes,
            SERVER_CLAUSES,
            list(SERVER_IDS),
            verify_only_ids=verify_only,
        )
        self.assertTrue(
            any("C08" in e and "not implemented" in e for e in errors),
            errors,
        )


TEST_FILE_V1 = '''import unittest


class TestRecordsRecentRoute(unittest.TestCase):
    def test_records_recent_invalid_limit(self):
        self.assertEqual(recent(limit="x"), 400)

    def test_records_recent_with_limit(self):
        self.assertEqual(recent(limit=5), 200)


class TestStatsRoute(unittest.TestCase):
    def test_stats_with_source(self):
        self.assertEqual(stats(source="a"), 200)
'''

# Every failing definition changed; the file's other content is
# untouched in shape -- the 34121c8 run-3 v001->v002 diff class.
TEST_FILE_V2 = '''import unittest


class TestRecordsRecentRoute(unittest.TestCase):
    def test_records_recent_invalid_limit(self):
        self.assertEqual(recent(limit="x"), 401)

    def test_records_recent_with_limit(self):
        self.assertEqual(recent(limit=5), 201)


class TestStatsRoute(unittest.TestCase):
    def test_stats_with_source(self):
        self.assertEqual(stats(source="a"), 202)
'''

FAILING_IDS = [
    "tests.test_logstream_server.TestRecordsRecentRoute."
    "test_records_recent_invalid_limit",
    "tests.test_logstream_server.TestRecordsRecentRoute."
    "test_records_recent_with_limit",
    "tests.test_logstream_server.TestStatsRoute.test_stats_with_source",
]

STDERR = """FFF
======================================================================
FAIL: test_records_recent_invalid_limit (tests.test_logstream_server.TestRecordsRecentRoute.test_records_recent_invalid_limit)
----------------------------------------------------------------------
AssertionError: 400 != 401

======================================================================
FAIL: test_records_recent_with_limit (tests.test_logstream_server.TestRecordsRecentRoute.test_records_recent_with_limit)
----------------------------------------------------------------------
AssertionError: 200 != 201

======================================================================
FAIL: test_stats_with_source (tests.test_logstream_server.TestStatsRoute.test_stats_with_source)
----------------------------------------------------------------------
AssertionError: 200 != 202

----------------------------------------------------------------------
Ran 3 tests in 0.5s

FAILED (failures=3)
"""


def _repeat_writer(node_id, target):
    """A delta node re-attacking through ``target``. It declares
    an implements clause so the judge's Fix B test-write backstop
    (which adjudicates the failing file's ownership) passes and
    the stagnation gate is the only judge in play."""
    return PlanNode(
        id=node_id,
        objective=f"rewrite {target}",
        assigned_claw="file_writer",
        inputs={
            "file_path": target,
            "content": "x = 1\n",
            "clauses": {"implements": ["C08"], "verifies": []},
        },
        status=PlanStatus.DRAFT,
        criteria=[{"type": "file_exists"}],
    )


def _repeat_sibling(node_id="n2"):
    """An implements-declaring sibling writing the implementation
    file (freetalon/logstream/server.py).

    #155 fixture re-pin (documented; the rule was NOT weakened to
    fit this fixture): the stagnation tests use _repeat_writer as
    a vehicle so the stagnation gate is the only judge in play,
    but a LONE implements-declaring test-only writer is itself
    the #155 v004 violation shape (declared_implements_no_impl_
    write). With the sibling alongside, the delta's declaring
    union writes an implementation file, the #155 limb stays
    silent, and the stagnation gate (which runs first in
    validate_delta_plan) remains the only judge, exactly as these
    tests intend. The identical-definitions control does NOT get
    the sibling: its stagnation verdict depends on the delta's
    targets staying a subset of the last change's files, and its
    error returns from the stagnation gate before the #155 limb
    is reached either way.
    """
    return PlanNode(
        id=node_id,
        objective="rewrite freetalon/logstream/server.py",
        assigned_claw="file_writer",
        inputs={
            "file_path": "freetalon/logstream/server.py",
            "content": "x = 1\n",
            "clauses": {"implements": ["C08"], "verifies": []},
        },
        status=PlanStatus.DRAFT,
        criteria=[{"type": "file_exists"}],
    )


def _writer(node_id, target, content="x = 1\n", status=PlanStatus.COMPLETED):
    return PlanNode(
        id=node_id,
        objective=f"write {target}",
        assigned_claw="file_writer",
        inputs={"file_path": target, "content": content},
        status=status,
        criteria=[{"type": "file_exists"}],
    )


def _runner():
    return PlanNode(
        id="node-9",
        objective="run server tests",
        assigned_claw="bash",
        inputs={
            "command": "./.venv/bin/python -m unittest tests.test_logstream_server",
            "stderr": STDERR,
            "exit_code": 1,
        },
        status=PlanStatus.FAILED,
        measurement={
            "node_id": "node-9",
            "verdict": "FAIL",
            "results": [
                {
                    "criterion": {"type": "exit_code", "equals": 0},
                    "passed": False,
                    "measured": True,
                    "detail": "exit_code 1 != 0",
                }
            ],
            "envelope_status": "completed",
        },
        criteria=[{"type": "exit_code", "equals": 0}],
    )


def _plan(nodes, root):
    return ExecutionPlan(
        plan_id="p151",
        intent=TaskIntent(goal="build it"),
        nodes=nodes,
        status=PlanStatus.FAILED,
        metadata={"repo_root": str(root)},
    )


def _brief(judge, nodes, root, version):
    return judge.build_replan_brief(
        GoalContract(objective="build it"),
        _plan(nodes, root),
        [{"node_id": "node-9", "verdict": "FAIL", "results": [],
          "envelope_status": "completed"}],
        [],
        version,
    )


class TestStagnationDefinitionGate151(unittest.TestCase):
    def _run3_shape(self, tmp, v2_test_text):
        """v001 authors impl + test file and fails the three
        server tests; v002 rewrites only the test file and fails
        them again. Returns (judge, brief2)."""
        root = Path(tmp)
        (root / "tests").mkdir(parents=True)
        test_path = root / "tests" / "test_logstream_server.py"
        test_path.write_text(TEST_FILE_V1, encoding="utf-8")
        judge = Judge(RunBudget())
        v1 = [
            _writer("node-3", "freetalon/logstream/server.py"),
            _writer("node-7", "tests/test_logstream_server.py", TEST_FILE_V1),
            _runner(),
        ]
        brief1 = _brief(judge, v1, root, 1)
        self.assertEqual(sorted(brief1["failing_tests"]), sorted(FAILING_IDS))
        self.assertNotIn("stagnation", brief1)
        test_path.write_text(v2_test_text, encoding="utf-8")
        v2 = [
            _writer("node-1", "tests/test_logstream_server.py", v2_test_text),
            _runner(),
        ]
        brief2 = _brief(judge, v2, root, 2)
        self.assertIn("stagnation", brief2)
        return judge, brief2

    def test_changed_definitions_silence_the_gate(self):
        # The 34121c8 run-3 replay: definitions changed across
        # v001->v002 and v002 wrote no implementation file -- the
        # run must NOT terminate on the stagnation gate.
        with tempfile.TemporaryDirectory() as tmp:
            judge, brief2 = self._run3_shape(tmp, TEST_FILE_V2)
            stagnation = brief2["stagnation"]
            self.assertEqual(
                stagnation["last_change_files"],
                ["tests/test_logstream_server.py"],
            )
            self.assertIs(stagnation["definitions_identical"], False)
            self.assertEqual(
                sorted(stagnation["failing_test_definitions"]),
                sorted(FAILING_IDS),
            )
            for test_id in FAILING_IDS:
                self.assertNotEqual(
                    stagnation["failing_test_definitions"][test_id],
                    stagnation["previous_failing_test_definitions"][test_id],
                )
            repeat = _repeat_writer("n1", "tests/test_logstream_server.py")
            self.assertIsNone(
                judge.validate_delta_plan(brief2, [repeat, _repeat_sibling()])
            )
            self.assertIsNone(
                judge.stagnation_feedback_for(brief2, "anything")
            )

    def test_identical_definitions_gate_fires_and_feedback_is_once(self):
        # The genuine-stagnation control: definitions byte-
        # identical across both versions, the last change wrote
        # only the test file, the new delta re-attacks through
        # the same file -- the gate fires; the first hit earns
        # one feedback retry, the second is terminal.
        with tempfile.TemporaryDirectory() as tmp:
            judge, brief2 = self._run3_shape(tmp, TEST_FILE_V1)
            stagnation = brief2["stagnation"]
            self.assertIs(stagnation["definitions_identical"], True)
            repeat = _repeat_writer("n1", "tests/test_logstream_server.py")
            error = judge.validate_delta_plan(brief2, [repeat])
            self.assertIsNotNone(error)
            self.assertIn("stagnation", error)
            feedback = judge.stagnation_feedback_for(brief2, error)
            self.assertEqual(feedback, error)
            self.assertIsNone(judge.stagnation_feedback_for(brief2, error))
            # A non-stagnation rejection never earns feedback.
            self.assertIsNone(
                judge.stagnation_feedback_for(
                    brief2, "re-plan repeats failed approach (bash)"
                )
            )

    def test_impl_write_by_last_change_silences_the_gate(self):
        # Limb 2: the last change wrote an implementation file
        # the failing tests exercise (the brief's suspect map
        # names it) -- the persisting failure set is not a
        # repeated approach.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tests").mkdir(parents=True)
            (root / "tests" / "test_logstream_server.py").write_text(
                TEST_FILE_V1, encoding="utf-8"
            )
            judge = Judge(RunBudget())
            v1 = [
                _writer("node-3", "freetalon/logstream/server.py"),
                _writer(
                    "node-7", "tests/test_logstream_server.py", TEST_FILE_V1
                ),
                _runner(),
            ]
            _brief(judge, v1, root, 1)
            v2 = [
                _writer("node-1", "freetalon/logstream/server.py"),
                _writer(
                    "node-2", "tests/test_logstream_server.py", TEST_FILE_V1
                ),
                _runner(),
            ]
            brief2 = _brief(judge, v2, root, 2)
            self.assertIs(brief2["stagnation"]["definitions_identical"], True)
            brief2["suspect_map"] = {
                test_id: {
                    "file": "tests/test_logstream_server.py",
                    "modules": ["freetalon/logstream/server.py"],
                }
                for test_id in FAILING_IDS
            }
            repeat = _repeat_writer("n1", "tests/test_logstream_server.py")
            self.assertIsNone(
                judge.validate_delta_plan(brief2, [repeat, _repeat_sibling()])
            )

    def test_stagnation_feedback_renders_in_replan_prompt(self):
        text = planner_module._format_brief_for_prompt(
            {
                "goal": {"objective": "build it"},
                "stagnation_feedback": (
                    "re-plan repeats failed approach (stagnation: "
                    "the failing tests X are unchanged)"
                ),
            }
        )
        self.assertIn("Stagnation feedback (system)", text)
        self.assertIn("feedback, not a verdict", text)


if __name__ == "__main__":
    unittest.main()
