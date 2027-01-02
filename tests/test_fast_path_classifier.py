"""Hermetic unit tests for scripts/fast_path_classifier.py."""

from __future__ import annotations

import io
import json
import pathlib
import tempfile
import unittest
from contextlib import redirect_stdout

from scripts import fast_path_classifier as fpc


def _write(root: pathlib.Path, rel: str, text: str) -> None:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


class TestFastPathClassifier(unittest.TestCase):
    def _build_fixture_repo(self, root: pathlib.Path) -> None:
        _write(root, "freetalon/__init__.py", "")
        _write(root, "freetalon/orchestrator/__init__.py", "")
        _write(root, "freetalon/orchestrator/looping/__init__.py", "")
        _write(
            root,
            "freetalon/orchestrator/looping/runner.py",
            "from freetalon.helper_shared import compute\n",
        )
        _write(root, "freetalon/helper_shared.py", "def compute():\n    return 1\n")
        _write(root, "freetalon/leaf_tool.py", "def run_leaf():\n    return 42\n")
        _write(root, "scripts/__init__.py", "")
        _write(
            root,
            "scripts/standalone_tool.py",
            "from freetalon.leaf_tool import run_leaf\n",
        )
        _write(root, "STATUS.md", "# Status\n")
        _write(root, "tests/__init__.py", "")
        _write(
            root,
            "tests/test_leaf_tool.py",
            "import unittest\nfrom freetalon.leaf_tool import run_leaf\n",
        )
        _write(
            root,
            "tests/test_standalone_tool.py",
            "import unittest\nfrom scripts.standalone_tool import run_leaf\n",
        )

    def test_docs_only_pr_is_fast_path_isolated(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            self._build_fixture_repo(root)
            report = fpc.classify_change(root, ["STATUS.md", "docs/notes.md"])
            self.assertEqual(report.verdict, fpc.FAST_PATH_ISOLATED)
            self.assertEqual(report.coupling_reasons, ())

    def test_additive_script_and_test_is_fast_path_with_scoped_cmd(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            self._build_fixture_repo(root)
            report = fpc.classify_change(
                root,
                ["scripts/standalone_tool.py", "tests/test_standalone_tool.py"],
                added_files=["scripts/standalone_tool.py", "tests/test_standalone_tool.py"],
            )
            self.assertEqual(report.verdict, fpc.FAST_PATH_ISOLATED)
            self.assertEqual(report.scoped_test_modules, ("tests.test_standalone_tool",))
            self.assertEqual(
                report.scoped_unittest_command,
                ("python3", "-W", "error", "-m", "unittest", "tests.test_standalone_tool"),
            )

    def test_leaf_module_selects_direct_and_transitive_tests(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            self._build_fixture_repo(root)
            report = fpc.classify_change(root, ["freetalon/leaf_tool.py"])
            self.assertEqual(report.verdict, fpc.FAST_PATH_ISOLATED)
            self.assertEqual(
                report.scoped_test_modules,
                ("tests.test_leaf_tool", "tests.test_standalone_tool"),
            )

    def test_direct_shared_machinery_edit_requires_batch_gate(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            self._build_fixture_repo(root)
            report = fpc.classify_change(root, ["freetalon/orchestrator/looping/runner.py"])
            self.assertEqual(report.verdict, fpc.BATCH_GATE_COUPLED)
            self.assertTrue(any("shared/coupled machinery" in r for r in report.coupling_reasons))

    def test_reverse_imported_helper_escalates_to_batch_gate(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            self._build_fixture_repo(root)
            report = fpc.classify_change(root, ["freetalon/helper_shared.py"])
            self.assertEqual(report.verdict, fpc.BATCH_GATE_COUPLED)
            fv = report.file_verdicts[0]
            self.assertIn(
                "freetalon/orchestrator/looping/runner.py",
                fv.reverse_importers_in_shared,
            )

    def test_workflow_or_requirements_edit_requires_batch_gate(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            self._build_fixture_repo(root)
            report = fpc.classify_change(root, [".github/workflows/tests.yml"])
            self.assertEqual(report.verdict, fpc.BATCH_GATE_COUPLED)

    def test_audit_test_coupling_flags_uncleaned_env_and_hardcoded_tmp(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            _write(
                root,
                "tests/test_leaky.py",
                "import os\n"
                "def test_bad():\n"
                "    os.environ['FOO'] = '1'\n"
                "    p = '/tmp/shared_state.db'\n"
                "    return p\n",
            )
            _write(
                root,
                "tests/test_clean.py",
                "import os\n"
                "from unittest.mock import patch\n"
                "def test_ok():\n"
                "    with patch.dict(os.environ, {'FOO': '1'}):\n"
                "        os.environ['BAR'] = '2'\n",
            )
            hazards = fpc.audit_test_coupling(root)
            kinds = {(h.path, h.kind) for h in hazards}
            self.assertIn(("tests/test_leaky.py", "uncleaned_env_mutation"), kinds)
            self.assertIn(("tests/test_leaky.py", "hardcoded_tmp_path"), kinds)
            self.assertNotIn(("tests/test_clean.py", "uncleaned_env_mutation"), kinds)

    def test_cli_json_and_enforce_fast_path_exit_codes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            self._build_fixture_repo(root)

            buf_ok = io.StringIO()
            with redirect_stdout(buf_ok):
                rc_ok = fpc.main(
                    [
                        "--repo-root",
                        str(root),
                        "--files",
                        "freetalon/leaf_tool.py",
                        "--enforce-fast-path",
                        "--json",
                    ]
                )
            self.assertEqual(rc_ok, 0)
            parsed_ok = json.loads(buf_ok.getvalue())
            self.assertEqual(parsed_ok["classification"]["verdict"], fpc.FAST_PATH_ISOLATED)

            buf_coupled = io.StringIO()
            with redirect_stdout(buf_coupled):
                rc_coupled = fpc.main(
                    [
                        "--repo-root",
                        str(root),
                        "--files",
                        "freetalon/helper_shared.py",
                        "--enforce-fast-path",
                        "--json",
                    ]
                )
            self.assertEqual(rc_coupled, 2)
            parsed_coupled = json.loads(buf_coupled.getvalue())
            self.assertEqual(parsed_coupled["classification"]["verdict"], fpc.BATCH_GATE_COUPLED)

    def test_path_to_module_handles_init_and_non_py(self) -> None:
        self.assertEqual(fpc.path_to_module("freetalon/api.py"), "freetalon.api")
        self.assertEqual(fpc.path_to_module("freetalon/pairing/__init__.py"), "freetalon.pairing")
        self.assertIsNone(fpc.path_to_module("STATUS.md"))


if __name__ == "__main__":
    unittest.main()
