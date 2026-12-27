"""H3 prerequisites (QUEUE U build order step 2): S1 + A1/A2.

S1: H3 goal-template variant carries no candidate-test requirement.
A1: suppression violations are diff-relative (added vs inherited).
A2: suppression-only audit failures carry the literal class label
    `h2-b1 noqa disqualification class` with the added/inherited split.

Fixtures are synthetic; no held-out task data appears here.
"""
from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from freetalon.screening.holdout.diffaudit import (
    audit_worktree,
    file_manifest,
    file_manifest_detailed,
)
from freetalon.screening.holdout.goal_templates import (
    CHANGE_GOAL_TEMPLATE,
    CHANGE_GOAL_TEMPLATE_H3,
    GOAL_TEMPLATE,
    GOAL_TEMPLATE_H3,
    goal_template_for,
    render_goal,
)


class GoalTemplateH3Tests(unittest.TestCase):
    def test_legacy_templates_keep_include_tests(self):
        self.assertIn("Include tests", GOAL_TEMPLATE)
        self.assertIn("Include tests", CHANGE_GOAL_TEMPLATE)

    def test_h3_templates_have_no_candidate_test_requirement(self):
        for tpl in (GOAL_TEMPLATE_H3, CHANGE_GOAL_TEMPLATE_H3):
            self.assertNotIn("Include tests", tpl)
            self.assertNotIn("include tests", tpl.lower())
            self.assertNotIn("write tests", tpl.lower())
            self.assertNotIn("write new tests", tpl.lower())

    def test_h3_templates_keep_hard_constraints(self):
        for tpl in (GOAL_TEMPLATE_H3, CHANGE_GOAL_TEMPLATE_H3):
            self.assertIn("freetalon/api.py", tpl)
            self.assertIn("Keep the full test suite green", tpl)

    def test_selector_defaults_to_legacy(self):
        self.assertIs(goal_template_for(cohort="H2"), GOAL_TEMPLATE)
        self.assertIs(goal_template_for(cohort=None), GOAL_TEMPLATE)
        self.assertIs(
            goal_template_for(cohort="H2", is_change=True),
            CHANGE_GOAL_TEMPLATE)

    def test_selector_h3_only_for_h3(self):
        self.assertIs(goal_template_for(cohort="H3"), GOAL_TEMPLATE_H3)
        self.assertIs(
            goal_template_for(cohort="H3", is_change=True),
            CHANGE_GOAL_TEMPLATE_H3)
        self.assertIs(
            goal_template_for(template_variant="h3"), GOAL_TEMPLATE_H3)

    def test_render_h3_goal_has_no_include_tests(self):
        goal = render_goal(
            cohort="H3", title="Svc", package="svc",
            worktree="/wt", store_class="SvcStore")
        self.assertNotIn("Include tests", goal)
        self.assertIn("SvcStore", goal)


def _worktree(tmp, start_files):
    root = Path(tmp) / "wt"
    pkg = root / "freetalon" / "widgets"
    pkg.mkdir(parents=True)
    subprocess.run(["git", "init", "--quiet", str(root)], check=True)
    for cmd in (["config", "user.email", "t@t"], ["config", "user.name", "t"]):
        subprocess.run(["git", "-C", str(root), *cmd], check=True)
    (root / "freetalon" / "api.py").write_text("Y = 2\n")
    for rel, text in start_files.items():
        p = pkg / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "--quiet", "-m", "base"],
                   check=True)
    return root, pkg


START = {
    "__init__.py": "",
    "store.py": "class WidgetStore:  # noqa\n    pass\n",
    "server.py": "X = 1  # noqa\n",
}


class DiffAuditLineLevelTests(unittest.TestCase):
    def test_inherited_only_markers_pass_and_report_inherited(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, pkg = _worktree(tmp, START)
            manifest = file_manifest_detailed(pkg)
            # candidate changes a non-marker line, markers untouched
            (pkg / "store.py").write_text(
                "class WidgetStore:  # noqa\n    pass\n# extra\n")
            result = audit_worktree(root, manifest, "widgets")
            self.assertTrue(result.passed, result.to_dict())
            d = result.to_dict()
            self.assertEqual(d["suppression_added_count"], 0)
            self.assertGreaterEqual(d["suppression_inherited_count"], 1)
            kinds = [v["kind"] for v in d["informational"]]
            self.assertIn("suppression-inherited", kinds)
            self.assertNotIn("suppression-added",
                             [v.kind for v in result.violations])

    def test_added_marker_fails_with_class_label_and_split(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, pkg = _worktree(tmp, START)
            manifest = file_manifest_detailed(pkg)
            (pkg / "server.py").write_text("X = 1  # noqa\nY = 2  # noqa\n")
            result = audit_worktree(root, manifest, "widgets")
            self.assertFalse(result.passed)
            d = result.to_dict()
            self.assertEqual(
                d["failure_class"], "h2-b1 noqa disqualification class")
            self.assertEqual(d["suppression_added_count"], 1)
            self.assertGreaterEqual(d["suppression_inherited_count"], 1)
            self.assertIn("suppression-added",
                          [v.kind for v in result.violations])

    def test_changed_line_marker_is_added_not_inherited(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, pkg = _worktree(tmp, START)
            manifest = file_manifest_detailed(pkg)
            # same marker text, but the line itself changed
            (pkg / "store.py").write_text(
                "class WidgetStore2:  # noqa\n    pass\n")
            result = audit_worktree(root, manifest, "widgets")
            self.assertFalse(result.passed)
            self.assertGreaterEqual(
                result.to_dict()["suppression_added_count"], 1)

    def test_new_file_marker_is_added(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, pkg = _worktree(tmp, START)
            manifest = file_manifest_detailed(pkg)
            (pkg / "newmod.py").write_text("Z = 1  # type: ignore\n")
            result = audit_worktree(root, manifest, "widgets")
            self.assertFalse(result.passed)
            self.assertEqual(
                result.to_dict()["failure_class"],
                "h2-b1 noqa disqualification class")

    def test_mixed_violations_carry_no_suppression_class_label(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, pkg = _worktree(tmp, START)
            manifest = file_manifest_detailed(pkg)
            (pkg / "newmod.py").write_text("Z = 'zzq-sentinel-hx'  # noqa\n")
            result = audit_worktree(root, manifest, "widgets",
                                    sentinels=["zzq-sentinel-hx"])
            self.assertFalse(result.passed)
            self.assertIsNone(result.to_dict().get("failure_class"))

    def test_legacy_sha_manifest_unchanged_file_is_inherited(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, pkg = _worktree(tmp, START)
            manifest = file_manifest(pkg)  # legacy sha-only shape
            result = audit_worktree(root, manifest, "widgets")
            self.assertTrue(result.passed, result.to_dict())
            self.assertGreaterEqual(
                result.to_dict()["suppression_inherited_count"], 1)

    def test_detailed_manifest_shape_is_back_compatible(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, pkg = _worktree(tmp, START)
            detailed = file_manifest_detailed(pkg)
            self.assertIn("files", detailed)
            self.assertIn("lines", detailed)
            self.assertEqual(detailed["files"], file_manifest(pkg))


if __name__ == "__main__":
    unittest.main()
