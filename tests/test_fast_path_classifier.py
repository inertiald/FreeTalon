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

    def test_scope_aware_env_audit_does_not_mask_unguarded_helper(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            _write(
                root,
                "tests/test_mixed_scope.py",
                "import os\n"
                "import unittest\n"
                "from unittest.mock import patch\n"
                "\n"
                "def _leaky_helper():\n"
                "    os.environ['LEAKED'] = '1'\n"
                "\n"
                "def _guarded_helper():\n"
                "    with patch.dict(os.environ, {'OK': '1'}):\n"
                "        os.environ['INNER'] = '2'\n"
                "\n"
                "class HasTearDown(unittest.TestCase):\n"
                "    def tearDown(self):\n"
                "        os.environ.pop('CLASS_KEY', None)\n"
                "    def test_ok(self):\n"
                "        os.environ['CLASS_KEY'] = '1'\n"
                "\n"
                "class NoTearDown(unittest.TestCase):\n"
                "    def test_del_leak(self):\n"
                "        del os.environ['OTHER']\n",
            )
            hazards = fpc.audit_test_coupling(root)
            env_lines = [h.line for h in hazards if h.kind == "uncleaned_env_mutation"]
            # Line 6 (_leaky_helper) and line 20 (NoTearDown.test_del_leak) flagged;
            # _guarded_helper (line 10) and HasTearDown.test_ok (line 16) clean.
            self.assertEqual(env_lines, [6, 20])
            self.assertTrue(all(h.severity == "high" for h in hazards))

    def test_audit_detects_mkdtemp_chdir_and_sys_modules_leaks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            _write(
                root,
                "tests/test_leaks.py",
                "import os, sys, tempfile\n"
                "def test_bad():\n"
                "    d = tempfile.mkdtemp(prefix='leak-')\n"
                "    os.chdir(d)\n"
                "    sys.modules['fake_mod'] = object()\n",
            )
            _write(
                root,
                "tests/test_guarded.py",
                "import os, shutil, sys, tempfile\n"
                "from unittest.mock import patch\n"
                "def test_ok():\n"
                "    d = tempfile.mkdtemp(prefix='ok-')\n"
                "    cwd = os.getcwd()\n"
                "    try:\n"
                "        os.chdir(d)\n"
                "    finally:\n"
                "        os.chdir(cwd)\n"
                "        shutil.rmtree(d)\n"
                "    with patch.dict(sys.modules, {}):\n"
                "        sys.modules['fake_mod'] = object()\n",
            )
            hazards = fpc.audit_test_coupling(root)
            by_file_kind = {(h.path, h.kind) for h in hazards}
            self.assertIn(("tests/test_leaks.py", "uncleaned_mkdtemp"), by_file_kind)
            self.assertIn(("tests/test_leaks.py", "uncleaned_chdir"), by_file_kind)
            self.assertIn(("tests/test_leaks.py", "uncleaned_sys_modules"), by_file_kind)
            self.assertEqual(
                [h for h in hazards if h.path == "tests/test_guarded.py"],
                [],
            )

    def test_hardcoded_tmp_severity_stratification(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            _write(
                root,
                "tests/test_tmp_sev.py",
                "import pathlib\n"
                "def test_io_and_literal():\n"
                "    flag = '--workspace=/tmp/ws'\n"
                "    lit = '/tmp/pure_assertion_fixture'\n"
                "    p = pathlib.Path('/tmp/real_io_target.db')\n"
                "    return flag, lit, p\n",
            )
            all_h = fpc.audit_test_coupling(root, min_severity="low")
            high_h = fpc.audit_test_coupling(root, min_severity="high")
            self.assertEqual([(h.line, h.severity) for h in all_h], [(4, "low"), (5, "high")])
            self.assertEqual([(h.line, h.severity) for h in high_h], [(5, "high")])

    def test_cli_audit_changed_only_and_fail_on_hazards(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            self._build_fixture_repo(root)
            _write(
                root,
                "tests/test_preexisting_dirty.py",
                "import os\ndef test_dirty():\n    os.environ['PREEXISTING'] = '1'\n",
            )
            # Clean PR file passes --audit-changed-only --fail-on-hazards even with dirty repo.
            buf_clean = io.StringIO()
            with redirect_stdout(buf_clean):
                rc_clean = fpc.main(
                    [
                        "--repo-root",
                        str(root),
                        "--files",
                        "tests/test_leaf_tool.py",
                        "--audit-coupling",
                        "--audit-changed-only",
                        "--min-severity",
                        "high",
                        "--fail-on-hazards",
                        "--json",
                    ]
                )
            self.assertEqual(rc_clean, 0)
            self.assertEqual(json.loads(buf_clean.getvalue())["coupling_hazards"], [])

            # Dirty PR file fails --audit-changed-only --fail-on-hazards with rc=2.
            buf_dirty = io.StringIO()
            with redirect_stdout(buf_dirty):
                rc_dirty = fpc.main(
                    [
                        "--repo-root",
                        str(root),
                        "--files",
                        "tests/test_preexisting_dirty.py",
                        "--audit-coupling",
                        "--audit-changed-only",
                        "--min-severity",
                        "high",
                        "--fail-on-hazards",
                        "--json",
                    ]
                )
            self.assertEqual(rc_dirty, 2)
            dirty_hz = json.loads(buf_dirty.getvalue())["coupling_hazards"]
            self.assertEqual(len(dirty_hz), 1)
            self.assertEqual(dirty_hz[0]["kind"], "uncleaned_env_mutation")


if __name__ == "__main__":
    unittest.main()