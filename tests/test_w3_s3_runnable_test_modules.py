"""QUEUE W W3-S3 — runnable test modules named before first emission.

Diagnosis (queue-w-w3-invented-files-diagnosis-2026-12-29.md, slice
W3-S3): the EXISTING FILES section lists existing files by directory
but never states a single runnable test-module name in dotted form,
so the planner's skeleton emission guesses the convention and
invents colocated ``<package>.test_<module>`` names. W3-S3 adds one
computed line to the section: the tree's existing test modules in
dotted form, plus the rule that a plan's own test files under
``tests/`` run as ``tests.test_<name>``.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from freetalon.orchestrator.planner import (
    _existing_files_section,
    _runnable_test_module_names,
    _runnable_test_modules_line,
)


def _runnable_line(section: str) -> str:
    for line in section.splitlines():
        if line.startswith("RUNNABLE TEST MODULES"):
            return line
    return ""


class RunnableTestModuleNamesTests(unittest.TestCase):
    def test_names_are_dotted_and_sorted(self) -> None:
        entries = [
            ("tests/test_beta.py", 3),
            ("freetalon/parcellocker/baseline_tests.py", 5),
            ("tests/test_alpha.py", 2),
            ("tests/test_sub/test_deep.py", 1),
        ]
        self.assertEqual(
            _runnable_test_module_names(entries),
            [
                "freetalon.parcellocker.baseline_tests",
                "tests.test_alpha",
                "tests.test_beta",
                "tests.test_sub.test_deep",
            ],
        )

    def test_non_test_and_non_runnable_entries_excluded(self) -> None:
        entries = [
            ("freetalon/api.py", 10),
            ("freetalon/pkg/store.py", 4),
            ("tests/helpers.py", 1),
            ("tests/conftest.py", 1),
            ("tests/__init__.py", 0),
            ("freetalon/pkg/__init__.py", 0),
            ("tests/test_notes.txt", 0),
            ("freetalon/pkg/testament.py", 2),
        ]
        self.assertEqual(_runnable_test_module_names(entries), [])

    def test_colocated_test_module_in_focus_package_included(self) -> None:
        entries = [("freetalon/notes/test_notes.py", 7)]
        self.assertEqual(
            _runnable_test_module_names(entries),
            ["freetalon.notes.test_notes"],
        )


class ExistingFilesSectionRunnableLineTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        pkg = self.root / "freetalon" / "parcellocker"
        pkg.mkdir(parents=True)
        (self.root / "freetalon" / "api.py").write_text("def h():\n    pass\n")
        (pkg / "store.py").write_text("def load():\n    pass\n")
        (pkg / "baseline_tests.py").write_text("import unittest\n")
        (pkg / "CONTRACT.md").write_text("# contract\n")
        tests = self.root / "tests"
        tests.mkdir()
        (tests / "test_parcellocker_store.py").write_text("import unittest\n")
        (tests / "test_parcellocker_change.py").write_text("import unittest\n")
        (tests / "helpers.py").write_text("X = 1\n")

    def test_section_names_runnable_modules_in_dotted_form(self) -> None:
        spec = SimpleNamespace(path="freetalon/parcellocker/CONTRACT.md")
        section = _existing_files_section([spec], self.root)
        line = _runnable_line(section)
        self.assertTrue(line, section)
        self.assertIn("freetalon.parcellocker.baseline_tests", line)
        self.assertIn("tests.test_parcellocker_store", line)
        self.assertIn("tests.test_parcellocker_change", line)
        # The rule for the plan's own test files under tests/.
        self.assertIn("tests.test_<name>", line)
        self.assertIn("python -m unittest", line)

    def test_non_test_files_stay_out_of_the_runnable_line(self) -> None:
        spec = SimpleNamespace(path="freetalon/parcellocker/CONTRACT.md")
        section = _existing_files_section([spec], self.root)
        line = _runnable_line(section)
        self.assertNotIn("freetalon.api", line)
        self.assertNotIn("tests.helpers", line)
        self.assertNotIn("store", line.replace("test_parcellocker_store", ""))

    def test_tree_without_test_modules_has_no_runnable_line(self) -> None:
        bare = Path(self._tmp.name) / "bare"
        (bare / "freetalon").mkdir(parents=True)
        (bare / "freetalon" / "api.py").write_text("def h():\n    pass\n")
        section = _existing_files_section([], bare)
        self.assertEqual(_runnable_line(section), "")
        self.assertIn("freetalon/api.py", section)

    def test_runnable_line_is_bounded_with_many_test_modules(self) -> None:
        many = Path(self._tmp.name) / "many"
        (many / "freetalon").mkdir(parents=True)
        (many / "freetalon" / "api.py").write_text("def h():\n    pass\n")
        tests = many / "tests"
        tests.mkdir()
        for i in range(160):
            (tests / f"test_module_{i:03d}.py").write_text("import unittest\n")
        section = _existing_files_section([], many)
        line = _runnable_line(section)
        self.assertTrue(line, section)
        self.assertLessEqual(len(line), 1600)
        self.assertIn("tests.test_module_000", line)
        # Truncation is honest: the omitted count is stated and the
        # conversion rule lets any listed file be named the same way.
        self.assertRegex(line, r"and \d+ more runnable test modules")
        self.assertNotIn("tests.test_module_159", line)


if __name__ == "__main__":
    unittest.main()
