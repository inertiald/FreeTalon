"""Named-shape unit tests for goal-forbidden file target legality (INTAKE 2026-12-19)."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from freetalon.orchestrator import planner
from freetalon.orchestrator.models import PlanNode


def _make_node(
    node_id: str,
    assigned_claw: str,
    inputs: dict,
    outputs: list[str] | None = None,
) -> PlanNode:
    if assigned_claw in ("scaffold", "file_writer") and inputs.get("file_path"):
        criteria = [{"type": "file_exists", "path": inputs["file_path"]}]
    else:
        criteria = [{"type": "exit_code", "equals": 0}]
    return PlanNode(
        id=node_id,
        objective=f"Test node {node_id}",
        assigned_claw=assigned_claw,
        inputs=inputs,
        outputs=outputs or [],
        criteria=criteria,
    )


class TestGoalForbiddenPathsExtraction(unittest.TestCase):
    """Named-shape tests for _goal_forbidden_paths()."""

    def test_deltapass2_verbatim_constraint(self) -> None:
        goal = (
            "Add the /v1/status route in freetalon/orchestrator/server.py. "
            "Hard constraint: do not modify freetalon/api.py at all."
        )
        self.assertEqual(
            planner._goal_forbidden_paths(goal),
            ("freetalon/api.py",),
        )

    def test_backticked_quoted_and_multi_file_conjunctions(self) -> None:
        goal = (
            "Never edit `freetalon/api.py`, 'freetalon/server.py', or "
            "\"./tests/test_api.py\" during this change."
        )
        self.assertEqual(
            planner._goal_forbidden_paths(goal),
            ("freetalon/api.py", "freetalon/server.py", "tests/test_api.py"),
        )

    def test_leave_untouched_and_readonly_phrasings(self) -> None:
        goal = (
            "Leave freetalon/api.py completely untouched. "
            "`config/settings.toml` must remain read-only. "
            "Also don't touch freetalon/legacy/."
        )
        self.assertEqual(
            planner._goal_forbidden_paths(goal),
            ("config/settings.toml", "freetalon/api.py", "freetalon/legacy/"),
        )

    def test_bare_filename_with_extension_extracted(self) -> None:
        goal = "Please do not modify api.py; put new handlers in server.py."
        self.assertEqual(
            planner._goal_forbidden_paths(goal),
            ("api.py",),
        )

    def test_non_path_prose_and_urls_produce_no_false_positives(self) -> None:
        goal = (
            "Do not modify existing behavior or change the public API. "
            "Never touch production credentials. "
            "Do not update https://example.com/api.py."
        )
        self.assertEqual(planner._goal_forbidden_paths(goal), ())
        self.assertEqual(planner._goal_forbidden_paths(None), ())
        self.assertEqual(planner._goal_forbidden_paths(""), ())


class TestGoalForbiddenTargetErrors(unittest.TestCase):
    """Named-shape tests for _goal_forbidden_target_errors() and _collect_plan_error_records()."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "freetalon" / "orchestrator").mkdir(parents=True)
        (self.root / "freetalon" / "api.py").write_text("# frozen api\n", encoding="utf-8")
        (self.root / "freetalon" / "orchestrator" / "server.py").write_text(
            "# server\n", encoding="utf-8"
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_skeleton_edit_targeting_forbidden_api_py_rejected(self) -> None:
        """Reproduces deltapass2 runs 14/15: node-3 skeleton targets freetalon/api.py."""
        goal = "Wire the new endpoint; do not modify freetalon/api.py at all."
        node = _make_node(
            "node-3",
            "scaffold",
            {"file_path": "freetalon/api.py", "content_intent": "edit"},
        )
        errors = planner._goal_forbidden_target_errors(
            [node], repo_root=self.root, goal_text=goal
        )
        self.assertEqual(len(errors), 1)
        self.assertIn("Planner node 'node-3'", errors[0])
        self.assertIn("freetalon/api.py", errors[0])

    def test_permitted_target_server_py_allowed(self) -> None:
        """Reproduces deltapass2 run 13: node-3 targets server.py and passes legality."""
        goal = "Wire the new endpoint; do not modify freetalon/api.py at all."
        node = _make_node(
            "node-3",
            "scaffold",
            {"file_path": "freetalon/orchestrator/server.py", "content_intent": "edit"},
        )
        errors = planner._goal_forbidden_target_errors(
            [node], repo_root=self.root, goal_text=goal
        )
        self.assertEqual(errors, [])

    def test_bash_write_rejected_while_readonly_bash_allowed(self) -> None:
        goal = "Hard constraint: do not modify freetalon/api.py at all."
        writer = _make_node(
            "node-bad",
            "bash",
            {"command": "cat <<'EOF' > freetalon/api.py\n# hacked\nEOF"},
        )
        reader = _make_node(
            "node-ok",
            "bash",
            {"command": "python3 -m unittest tests.test_api -v && grep -n def freetalon/api.py"},
        )
        errors = planner._goal_forbidden_target_errors(
            [writer, reader], repo_root=self.root, goal_text=goal
        )
        self.assertEqual(len(errors), 1)
        self.assertIn("Planner node 'node-bad'", errors[0])

    def test_bare_filename_and_absolute_path_and_directory_prefix(self) -> None:
        abs_api = str((self.root / "freetalon" / "api.py").resolve())
        n_abs = _make_node("n-abs", "file_writer", {"file_path": abs_api})
        n_other = _make_node("n-other", "file_writer", {"file_path": "freetalon/my_api.py"})
        errors = planner._goal_forbidden_target_errors(
            [n_abs, n_other], repo_root=self.root, goal_text="Do not edit api.py."
        )
        self.assertEqual(len(errors), 1)
        self.assertIn("Planner node 'n-abs'", errors[0])

        n_dir = _make_node("n-dir", "scaffold", {"file_path": "freetalon/legacy/old.py"})
        dir_errors = planner._goal_forbidden_target_errors(
            [n_dir], repo_root=self.root, goal_text="Never touch freetalon/legacy/."
        )
        self.assertEqual(len(dir_errors), 1)
        self.assertIn("Planner node 'n-dir'", dir_errors[0])

    def test_collect_plan_error_records_fires_in_skeleton_and_full_modes(self) -> None:
        goal = "Wire the new endpoint; do not modify freetalon/api.py at all."
        skeleton_node = _make_node(
            "node-3",
            "scaffold",
            {"file_path": "freetalon/api.py", "content_intent": "edit"},
        )
        records_skel, cheap_skel = planner._collect_plan_error_records(
            [skeleton_node],
            repo_root=self.root,
            goal_text=goal,
            skeleton=True,
        )
        gft_skel = [r for r in records_skel if r.code == "goal_forbidden_target"]
        self.assertEqual(len(gft_skel), 1)
        self.assertEqual(gft_skel[0].node_id, "node-3")
        self.assertFalse(cheap_skel)

        full_node = _make_node(
            "node-3",
            "scaffold",
            {
                "file_path": "freetalon/api.py",
                "content": "# modified\nx = 1\n",
            },
        )
        records_full, cheap_full = planner._collect_plan_error_records(
            [full_node],
            repo_root=self.root,
            goal_text=goal,
            skeleton=False,
        )
        gft_full = [r for r in records_full if r.code == "goal_forbidden_target"]
        self.assertEqual(len(gft_full), 1)
        self.assertEqual(gft_full[0].node_id, "node-3")
        self.assertFalse(cheap_full)

    def test_no_forbidden_constraint_in_goal_produces_zero_records(self) -> None:
        node = _make_node(
            "node-3",
            "scaffold",
            {"file_path": "freetalon/api.py", "content_intent": "edit"},
        )
        records, _ = planner._collect_plan_error_records(
            [node],
            repo_root=self.root,
            goal_text="Update freetalon/api.py to expose the new handler.",
            skeleton=True,
        )
        self.assertEqual([r for r in records if r.code == "goal_forbidden_target"], [])


if __name__ == "__main__":
    unittest.main()
