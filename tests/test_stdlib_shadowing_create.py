"""QUEUE W W3-S4 (2026-12-29): stdlib-shadowing scaffold creates.

From the W3 invented-files diagnosis: create targets' names were
judged nowhere before acceptance, so h3-p1 draw 2's accepted plan
wrote a top-level ``unittest/__main__.py`` (and a rejected plan's
file set carried ``unittest/__init__.py``) -- a worktree-root
``unittest`` package shadowing the stdlib module every verifier
command depends on, flagged by no record.

These tests pin ``_stdlib_shadowing_create_errors`` and its
registration in ``_collect_plan_error_records`` under the code
``stdlib_shadowing_create``: only NEW top-level stdlib-shadowing
scaffold creates are rejected; a genuine project package, creates
nested under a non-shadowing top level, an already-existing
top-level segment, a goal-named target, and non-scaffold writes
all pass.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from freetalon.orchestrator.models import PlanNode
from freetalon.orchestrator.planner import (
    _collect_plan_error_records,
    _stdlib_shadowing_create_errors,
)


def _node(node_id, claw, inputs=None, criteria=None):
    return PlanNode(
        id=node_id,
        objective="x",
        assigned_claw=claw,
        inputs=inputs or {},
        criteria=criteria or [],
    )


def _scaffold(node_id, file_path):
    return _node(
        node_id, "scaffold", {"file_path": file_path, "content": "# x\n"}
    )


class StdlibShadowingCreateCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "freetalon").mkdir()
        (self.root / "freetalon" / "__init__.py").write_text("")
        (self.root / "tests").mkdir()

    def errors_for(self, nodes, goal_text=None):
        return _stdlib_shadowing_create_errors(
            nodes, self.root, goal_text=goal_text
        )

    def codes_for(self, nodes, goal_text=None):
        records, _cheap = _collect_plan_error_records(
            nodes, self.root, goal_text=goal_text
        )
        return [r for r in records if r.code == "stdlib_shadowing_create"]


class TestShadowingCreatesRejected(StdlibShadowingCreateCase):
    def test_top_level_unittest_main_rejected(self):
        # h3-p1 draw 2's accepted plan-v001 shape, verbatim target.
        errors = self.errors_for([_scaffold("node-1", "unittest/__main__.py")])
        self.assertEqual(len(errors), 1)
        self.assertIn("node-1", errors[0])
        self.assertIn("unittest", errors[0])
        self.assertIn("standard library", errors[0])
        self.assertIn("shadow", errors[0])

    def test_top_level_unittest_init_rejected(self):
        errors = self.errors_for([_scaffold("node-1", "unittest/__init__.py")])
        self.assertEqual(len(errors), 1)

    def test_top_level_stdlib_file_rejected(self):
        errors = self.errors_for([_scaffold("node-1", "json.py")])
        self.assertEqual(len(errors), 1)
        self.assertIn("json", errors[0])

    def test_collector_emits_record_with_node_id(self):
        records = self.codes_for([_scaffold("node-3", "email/__init__.py")])
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].node_id, "node-3")


class TestSoundCreatesPass(StdlibShadowingCreateCase):
    def test_genuine_project_package_not_rejected(self):
        nodes = [_scaffold("node-1", "freetalon/newmod.py")]
        self.assertEqual(self.errors_for(nodes), [])
        self.assertEqual(self.codes_for(nodes), [])

    def test_nested_under_non_shadowing_top_not_rejected(self):
        nodes = [_scaffold("node-1", "freetalon/unittest/__init__.py")]
        self.assertEqual(self.errors_for(nodes), [])
        self.assertEqual(self.codes_for(nodes), [])

    def test_tests_top_level_not_rejected(self):
        nodes = [_scaffold("node-1", "tests/test_newmod.py")]
        self.assertEqual(self.errors_for(nodes), [])

    def test_existing_top_level_segment_not_new(self):
        (self.root / "email").mkdir()
        (self.root / "email" / "__init__.py").write_text("")
        nodes = [_scaffold("node-1", "email/helper.py")]
        self.assertEqual(self.errors_for(nodes), [])

    def test_goal_named_target_not_rejected(self):
        nodes = [_scaffold("node-1", "unittest/__main__.py")]
        goal = "Create unittest/__main__.py as the entry point."
        self.assertEqual(self.errors_for(nodes, goal_text=goal), [])
        self.assertEqual(self.codes_for(nodes, goal_text=goal), [])

    def test_bash_write_out_of_scope(self):
        nodes = [
            _node(
                "node-1",
                "bash",
                {"command": "cat > unittest/__main__.py <<'EOF'\n# x\nEOF"},
            )
        ]
        self.assertEqual(self.errors_for(nodes), [])


if __name__ == "__main__":
    unittest.main()
