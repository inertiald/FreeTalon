"""BACKLOG #156: system-stamped repair note bound to a recorded
test-suspect determination (verification 3 at 65e6feb, run 1).

Run 1 at 65e6feb scored 22/22 and still died judge-inconclusive:
node-8's verify run failed exactly one generated test,
test_window_aggregate, whose expectations contradict CONTRACT.md's
pinned window rule (tumbling windows aligned to the epoch:
floor(ts / window_seconds) * window_seconds -- records at ts=100
and ts=150 fall in windows 60 and 120, so window(60.0) holds ONE
record; the generated test asserted count == 2). The system's own
test-suspect machinery (#146/#148) judged the test defective and
told the planner to fix the test; #154's recovery engaged (3
re-plan calls x 4 attempts); every re-plan was a test-only delta
confined to tests/test_logstream_store.py, and #155's validator
correctly rejected each one: a genuine test-only repair is legal
only through the system's own repair note (differs_by), "which
the planner cannot mint" -- and no system path minted one either.

The build: when replan_from_brief derives a recorded test-suspect
determination for a failing test file, parse stamps the repair
note onto a delta node whose writes are confined to that file,
before the delta validators judge the attempt. The determination
is system-computed (the suspect map, from the run's measurements
and the files on disk); parse strips any model-emitted differs_by
before the stamp runs, so a note present at validation is
system-stamped by construction.

Pinned below:
- run 1's shape WITH the determination: accepted, stamped, the
  determination's evidence in the note and in the parse metadata,
  and the judge's delta gate passes the stamped plan;
- the same shape WITHOUT a determination (the correct-test case:
  the suspect machinery judged nothing, so no note exists):
  the #155 rejection stands;
- a determination for a DIFFERENT file does not waive this one;
- a model-minted differs_by never substitutes for the stamp;
- a node writing anything beyond the suspect test file(s) is
  not stamped.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from freetalon.orchestrator import planner as planner_module
from freetalon.orchestrator.judge import Judge, RunBudget
from freetalon.orchestrator.models import PlanNode
from freetalon.orchestrator.planner import parse_planner_response

CLAUSES = [
    {"id": "C08", "heading": "Persistence"},
    {"id": "C09", "heading": "HTTP API"},
    {"id": "C10", "heading": "Server construction"},
]

SUSPECT_FILE = "tests/test_logstream_store.py"
SUSPECT_REASON = (
    "the failure traceback's frames live in the test file "
    "(tests/test_logstream_store.py) and in none of the modules "
    "it exercises (freetalon/logstream/store.py) -- the failure "
    "is inside the test's own helper/assertion path"
)

TEST_CONTENT = (
    "import unittest\n\n\n"
    "class TestLogStreamStore(unittest.TestCase):\n"
    "    def test_window_aggregate(self):\n"
    "        self.assertEqual(1, 1)\n"
)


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


def _raw_verify(node_id="node-2", depends_on=None):
    return {
        "id": node_id,
        "objective": "run the store tests",
        "depends_on": depends_on or [],
        "assigned_claw": "bash",
        "inputs": {
            "command": (
                "./.venv/bin/python -m unittest "
                "tests.test_logstream_store"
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
    }


def _run1_raw(extra=None):
    """Run 1's terminal shape: one implements-declaring node whose
    only write is the failing generated test, one verify node."""
    return [
        _raw_scaffold(
            "step_1",
            SUSPECT_FILE,
            {"implements": ["C08", "C09", "C10"], "verifies": []},
            extra=extra,
        ),
        _raw_verify(depends_on=["step_1"]),
    ]


def _parse(raw_nodes, **kwargs):
    return parse_planner_response(
        _raw_payload(raw_nodes),
        clauses=CLAUSES,
        clause_mode="delta",
        clause_required=[],
        skeleton=True,
        **kwargs,
    )


def _error_codes(caught):
    return [
        record.message
        for record in getattr(caught.exception, "plan_errors", [])
    ]


class TestSuspectStamp156(unittest.TestCase):
    def test_run1_shape_accepted_with_system_stamp(self):
        nodes, metadata = _parse(
            _run1_raw(),
            test_suspect_files={SUSPECT_FILE: SUSPECT_REASON},
        )
        self.assertIn("system repair note (BACKLOG #156)", nodes[0].differs_by)
        self.assertIn(SUSPECT_REASON, nodes[0].differs_by)
        self.assertEqual(nodes[1].differs_by, "")
        records = metadata["test_suspect_repair_notes"]
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["node"], nodes[0].id)
        self.assertEqual(records[0]["paths"], [SUSPECT_FILE])
        self.assertEqual(
            records[0]["test_suspect_reasons"], [SUSPECT_REASON]
        )

    def test_stamped_plan_passes_judge_delta_gate(self):
        nodes, _metadata = _parse(
            _run1_raw(),
            test_suspect_files={SUSPECT_FILE: SUSPECT_REASON},
        )
        judge = Judge(RunBudget())
        brief = {
            "failed_nodes": [],
            "failing_tests": [
                "tests.test_logstream_store.TestLogStreamStore."
                "test_window_aggregate"
            ],
        }
        self.assertIsNone(judge.validate_delta_plan(brief, nodes))

    def test_no_determination_rejection_stands(self):
        # The correct-test case: the suspect machinery recorded no
        # determination for the failing file, so no note exists
        # and #155's rejection is the terminal answer.
        with self.assertRaises(Exception) as caught:
            _parse(_run1_raw())
        self.assertTrue(
            any(
                "declared_implements_no_impl_write" in message
                for message in _error_codes(caught)
            ),
            _error_codes(caught),
        )

    def test_determination_for_other_file_does_not_waive(self):
        with self.assertRaises(Exception) as caught:
            _parse(
                _run1_raw(),
                test_suspect_files={
                    "tests/test_logstream_server.py": SUSPECT_REASON
                },
            )
        self.assertTrue(
            any(
                "declared_implements_no_impl_write" in message
                for message in _error_codes(caught)
            ),
            _error_codes(caught),
        )

    def test_model_minted_note_never_substitutes(self):
        # A planner response minting its own differs_by, with the
        # system's determination naming a different file: parse
        # strips the minted note and the rejection stands.
        with self.assertRaises(Exception) as caught:
            _parse(
                _run1_raw(
                    extra={"differs_by": "model prose claiming a repair"}
                ),
                test_suspect_files={
                    "tests/test_logstream_server.py": SUSPECT_REASON
                },
            )
        self.assertTrue(
            any(
                "declared_implements_no_impl_write" in message
                for message in _error_codes(caught)
            ),
            _error_codes(caught),
        )


class TestStampHelper156(unittest.TestCase):
    def _scaffold_node(self, node_id, target, clauses=None):
        return PlanNode(
            id=node_id,
            objective=f"write {target}",
            assigned_claw="scaffold",
            inputs={
                "file_path": target,
                "content": TEST_CONTENT,
                "clauses": clauses
                or {"implements": ["C08"], "verifies": []},
            },
            criteria=[{"type": "file_exists"}],
        )

    def test_mixed_write_node_not_stamped(self):
        # A node writing an implementation file alongside the
        # suspect test is not a test-only repair: no stamp.
        node = self._scaffold_node("n1", SUSPECT_FILE)
        other = self._scaffold_node("n2", "freetalon/logstream/store.py")
        node.inputs["content"] = TEST_CONTENT
        stamped = planner_module._stamp_test_suspect_repair_notes(
            [node], {SUSPECT_FILE: SUSPECT_REASON}
        )
        self.assertEqual(len(stamped), 1)
        self.assertEqual(other.differs_by, "")
        both = PlanNode(
            id="n3",
            objective="write two files",
            assigned_claw="bash",
            inputs={
                "command": (
                    "cat > tests/test_logstream_store.py <<'EOF'\n"
                    "x\nEOF\n"
                    "cat > freetalon/logstream/store.py <<'EOF'\n"
                    "y\nEOF\n"
                ),
                "clauses": {"implements": ["C08"], "verifies": []},
            },
            criteria=[{"type": "exit_code", "equals": 0}],
        )
        self.assertEqual(
            planner_module._stamp_test_suspect_repair_notes(
                [both], {SUSPECT_FILE: SUSPECT_REASON}
            ),
            [],
        )
        self.assertEqual(both.differs_by, "")

    def test_unrelated_test_file_not_stamped(self):
        node = self._scaffold_node("n1", "tests/test_other.py")
        self.assertEqual(
            planner_module._stamp_test_suspect_repair_notes(
                [node], {SUSPECT_FILE: SUSPECT_REASON}
            ),
            [],
        )
        self.assertEqual(node.differs_by, "")

    def test_empty_determinations_stamp_nothing(self):
        node = self._scaffold_node("n1", SUSPECT_FILE)
        self.assertEqual(
            planner_module._stamp_test_suspect_repair_notes([node], {}),
            [],
        )


class TestVerifyLabelledRewrite156(unittest.TestCase):
    def test_existing_suspect_rewrite_waived_by_stamp(self):
        # Run 1 attempt-3's other shape: a verify-labelled node
        # rewriting the EXISTING suspect test file (test_write_in_delta
        # without the stamp) is waived once the system stamps it.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / SUSPECT_FILE
            target.parent.mkdir(parents=True)
            target.write_text(TEST_CONTENT, encoding="utf-8")
            raw = [
                _raw_scaffold(
                    "step_1",
                    SUSPECT_FILE,
                    {"implements": [], "verifies": ["C08", "C09", "C10"]},
                ),
                _raw_scaffold(
                    "step_2",
                    "freetalon/logstream/store.py",
                    {"implements": ["C08", "C09", "C10"], "verifies": []},
                ),
            ]
            with self.assertRaises(Exception) as caught:
                _parse(raw, repo_root=root)
            self.assertTrue(
                any(
                    "test_write_in_delta" in message
                    for message in _error_codes(caught)
                ),
                _error_codes(caught),
            )
            nodes, metadata = _parse(
                raw,
                repo_root=root,
                test_suspect_files={SUSPECT_FILE: SUSPECT_REASON},
            )
            self.assertIn(
                "system repair note (BACKLOG #156)", nodes[0].differs_by
            )
            self.assertEqual(nodes[1].differs_by, "")
            self.assertEqual(
                metadata["test_suspect_repair_notes"][0]["node"],
                nodes[0].id,
            )


if __name__ == "__main__":
    unittest.main()
