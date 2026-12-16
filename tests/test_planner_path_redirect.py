"""Deterministic missing-directory path redirect (2026-12-16, QUEUE #177).

First slice of the planner observation loop: the planner
observes one intermediate reality signal while planning --
whether a write node's target directory exists -- and code
catches-and-redirects the one known-bad shape with a unique
ground-truth correction. The 9834dfc incumbent batch lost
missing_directory rejections in 15 of 21 assembled-plan cycles
(step_3 writing freetalon/tests/test_tags.py, a directory that
does not exist; the path itself supplied by a pass-2 fill), and
the clause-producer fix at a7ba05c explicitly named
missing_directory as NOT addressed. _missing_directory_errors
already names the correction in its hint ("Repo tests live at
{root}/tests/, not freetalon/tests/"); this slice performs
that move deterministically in parse, on the opted-in
full-plan path only, following the suite-relocation pattern
(b2b0e30).

These tests pin: (a) a node targeting the nonexistent
freetalon/tests/ directory is caught and redirected before
execution -- at the transform level (scaffold, relative, and
bash-heredoc forms; criterion and output references move with
the target) and at the parse level (an opted-in parse accepts
a plan whose only defect was that path and records the
redirect in system-owned metadata); (b) a node targeting an
existing directory passes byte-identical (no records, no field
changes), as do shapes with no unique correction (any other
missing directory, a corrected parent that does not exist
either, a plan that creates the directory itself); (c) the
flag-off behavior is unchanged -- a default parse of the same
plan meets the same missing_directory rejection as before.
"""

from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path

from freetalon.orchestrator import planner as planner_module
from freetalon.orchestrator.intake import LLMResponseError
from freetalon.orchestrator.models import PlanNode


def _scaffold_node(node_id: str, target: str, depends_on=None) -> PlanNode:
    return PlanNode(
        id=node_id,
        objective=f"Write {node_id}",
        hypothesis="the module computes its values",
        assigned_claw="scaffold",
        inputs={"file_path": target, "content": "x = 1\n"},
        outputs=[target],
        acceptance=["The file exists."],
        criteria=[{"type": "file_exists", "path": target}],
        depends_on=depends_on or [],
    )


def _bash_node(node_id: str, command: str, depends_on=None) -> PlanNode:
    return PlanNode(
        id=node_id,
        objective=f"Run {node_id}",
        hypothesis="the check passes",
        assigned_claw="bash",
        inputs={"command": command},
        outputs=[],
        acceptance=["The check passes."],
        criteria=[{"type": "exit_code", "expected": 0}],
        depends_on=depends_on or [],
    )


class RedirectCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "tests").mkdir()
        (self.root / "freetalon").mkdir()

    def tearDown(self) -> None:
        self._tmp.cleanup()


class TestRedirectMissingDirectoryPaths(RedirectCase):
    def test_scaffold_absolute_target_redirects(self) -> None:
        target = str(self.root / "freetalon" / "tests" / "test_tags.py")
        node = _scaffold_node("step_3", target)
        records = planner_module._redirect_missing_directory_paths(
            [node], self.root
        )
        corrected = str(self.root / "tests" / "test_tags.py")
        self.assertEqual(
            records,
            [{"node": "step_3", "from_path": target, "to_path": corrected}],
        )
        self.assertEqual(node.inputs["file_path"], corrected)
        self.assertEqual(node.outputs, [corrected])
        self.assertEqual(
            node.criteria, [{"type": "file_exists", "path": corrected}]
        )
        # The payload is the model's own: untouched.
        self.assertEqual(node.inputs["content"], "x = 1\n")

    def test_relative_target_redirects(self) -> None:
        node = _scaffold_node("step_3", "freetalon/tests/test_tags.py")
        records = planner_module._redirect_missing_directory_paths(
            [node], self.root
        )
        self.assertEqual(
            records,
            [
                {
                    "node": "step_3",
                    "from_path": "freetalon/tests/test_tags.py",
                    "to_path": "tests/test_tags.py",
                }
            ],
        )
        self.assertEqual(node.inputs["file_path"], "tests/test_tags.py")

    def test_bash_heredoc_target_redirects(self) -> None:
        command = (
            "cat > freetalon/tests/test_tags.py <<'EOF'\n"
            "x = 1\n"
            "EOF\n"
        )
        node = _bash_node("step_3", command)
        records = planner_module._redirect_missing_directory_paths(
            [node], self.root
        )
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["to_path"], "tests/test_tags.py")
        self.assertIn("cat > tests/test_tags.py", node.inputs["command"])
        # The heredoc body is file content, not a path: untouched.
        self.assertIn("\nx = 1\n", node.inputs["command"])

    def test_existing_directory_passes_byte_identical(self) -> None:
        node = _scaffold_node("step_1", "tests/test_tags.py")
        before = copy.deepcopy(node)
        records = planner_module._redirect_missing_directory_paths(
            [node], self.root
        )
        self.assertEqual(records, [])
        self.assertEqual(node, before)

    def test_other_missing_directory_is_not_redirected(self) -> None:
        # No unique correction exists for an arbitrary missing
        # directory: the shape keeps today's rejection.
        node = _bash_node(
            "step_2", "cat > freetalon/newdir/x.py <<'EOF'\nx = 1\nEOF\n"
        )
        before = copy.deepcopy(node)
        records = planner_module._redirect_missing_directory_paths(
            [node], self.root
        )
        self.assertEqual(records, [])
        self.assertEqual(node, before)

    def test_corrected_parent_missing_is_not_redirected(self) -> None:
        # tests/sub/ does not exist either: code does not invent
        # a location, so the rejection stands.
        node = _scaffold_node("step_3", "freetalon/tests/sub/test_tags.py")
        records = planner_module._redirect_missing_directory_paths(
            [node], self.root
        )
        self.assertEqual(records, [])
        self.assertEqual(
            node.inputs["file_path"], "freetalon/tests/sub/test_tags.py"
        )

    def test_plan_created_directory_is_not_redirected(self) -> None:
        # The validator credits a directory the plan itself
        # creates; the redirect mirrors that crediting.
        maker = _bash_node("step_1", "mkdir -p freetalon/tests")
        writer = _bash_node(
            "step_3",
            "cat > freetalon/tests/test_tags.py <<'EOF'\nx = 1\nEOF\n",
            depends_on=["step_1"],
        )
        records = planner_module._redirect_missing_directory_paths(
            [maker, writer], self.root
        )
        self.assertEqual(records, [])
        self.assertIn(
            "freetalon/tests/test_tags.py", writer.inputs["command"]
        )


def _plan_json() -> str:
    return json.dumps(
        {
            "nodes": [
                {
                    "id": "step_3",
                    "objective": "Write the tags test",
                    "assigned_claw": "scaffold",
                    "inputs": {
                        "file_path": "freetalon/tests/test_tags.py",
                        "content": "x = 1\n",
                    },
                    "outputs": ["freetalon/tests/test_tags.py"],
                    "criteria": [
                        {
                            "type": "file_exists",
                            "path": "freetalon/tests/test_tags.py",
                        }
                    ],
                    "depends_on": [],
                }
            ]
        }
    )


class TestPathRedirectParseGate(unittest.TestCase):
    def test_opted_in_parse_redirects_and_records(self) -> None:
        nodes, metadata = planner_module.parse_planner_response(
            _plan_json(), path_redirect=True
        )
        records = metadata[planner_module.PATH_REDIRECTS_METADATA_KEY]
        # Parse canonicalizes node ids before the redirect runs,
        # so the record carries the node's parse id.
        self.assertEqual(
            records,
            [
                {
                    "node": nodes[0].id,
                    "from_path": "freetalon/tests/test_tags.py",
                    "to_path": "tests/test_tags.py",
                }
            ],
        )
        self.assertEqual(nodes[0].inputs["file_path"], "tests/test_tags.py")
        self.assertEqual(
            nodes[0].criteria,
            [{"type": "file_exists", "path": "tests/test_tags.py"}],
        )

    def test_default_parse_is_unchanged(self) -> None:
        # Flag-off: the same plan meets the same missing_directory
        # rejection as before the redirect existed, and no
        # redirect record rides the rejection.
        with self.assertRaises(LLMResponseError) as caught:
            planner_module.parse_planner_response(_plan_json())
        codes = {
            record.code
            for record in getattr(caught.exception, "plan_errors", None)
            or []
        }
        self.assertIn("missing_directory", codes)
        self.assertFalse(
            getattr(caught.exception, "path_redirects", None)
        )

    def test_model_supplied_metadata_key_earns_nothing(self) -> None:
        # The metadata key is system-owned: a model payload that
        # carries it has it cleared when nothing was redirected.
        payload = json.loads(_plan_json())
        payload["nodes"][0]["inputs"]["file_path"] = "tests/test_tags.py"
        payload["nodes"][0]["outputs"] = ["tests/test_tags.py"]
        payload["nodes"][0]["criteria"] = [
            {"type": "file_exists", "path": "tests/test_tags.py"}
        ]
        payload["metadata"] = {
            "path_redirects": [{"node": "forged", "from_path": "a"}]
        }
        nodes, metadata = planner_module.parse_planner_response(
            json.dumps(payload), path_redirect=True
        )
        self.assertNotIn(
            planner_module.PATH_REDIRECTS_METADATA_KEY, metadata
        )
        self.assertEqual(nodes[0].inputs["file_path"], "tests/test_tags.py")


if __name__ == "__main__":
    unittest.main()
