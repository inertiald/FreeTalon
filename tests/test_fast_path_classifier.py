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

    def test_lazy_cli_dispatcher_import_stays_fast_path_and_selects_cli_tests(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            self._build_fixture_repo(root)
            _write(root, "freetalon/fleet/__init__.py", "")
            _write(root, "freetalon/fleet/ops_cli.py", "def main(argv=None):\n    return 0\n")
            _write(
                root,
                "freetalon/cli.py",
                "def cmd_ops(args):\n"
                "    from .fleet.ops_cli import main as ops_main\n"
                "    return ops_main(args)\n",
            )
            _write(root, "tests/test_cli.py", "import unittest\nfrom freetalon import cli\n")
            _write(
                root,
                "tests/test_fleet_ops_cli.py",
                "import unittest\nfrom freetalon.fleet import ops_cli\n",
            )

            report = fpc.classify_change(
                root,
                ["freetalon/fleet/ops_cli.py", "tests/test_fleet_ops_cli.py"],
            )
            self.assertEqual(report.verdict, fpc.FAST_PATH_ISOLATED)
            self.assertEqual(report.coupling_reasons, ())
            by_path = {fv.path: fv for fv in report.file_verdicts}
            self.assertEqual(
                by_path["freetalon/fleet/ops_cli.py"].lazy_dispatcher_importers,
                ("freetalon/cli.py",),
            )
            self.assertIn("tests.test_cli", report.scoped_test_modules)
            self.assertIn("tests.test_fleet_ops_cli", report.scoped_test_modules)

    def test_eager_cli_import_and_lazy_orchestrator_import_still_require_batch_gate(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            self._build_fixture_repo(root)
            _write(root, "freetalon/cli_core_helper.py", "def parse():\n    return {}\n")
            _write(
                root,
                "freetalon/cli.py",
                "from freetalon.cli_core_helper import parse\n",
            )
            _write(root, "freetalon/runtime_lazy_helper.py", "def step():\n    return 1\n")
            _write(
                root,
                "freetalon/orchestrator/looping/runner.py",
                "def run():\n"
                "    from freetalon.runtime_lazy_helper import step\n"
                "    return step()\n",
            )

            rep_eager_cli = fpc.classify_change(root, ["freetalon/cli_core_helper.py"])
            self.assertEqual(rep_eager_cli.verdict, fpc.BATCH_GATE_COUPLED)
            self.assertIn(
                "freetalon/cli.py",
                rep_eager_cli.file_verdicts[0].reverse_importers_in_shared,
            )

            rep_lazy_orch = fpc.classify_change(root, ["freetalon/runtime_lazy_helper.py"])
            self.assertEqual(rep_lazy_orch.verdict, fpc.BATCH_GATE_COUPLED)
            self.assertIn(
                "freetalon/orchestrator/looping/runner.py",
                rep_lazy_orch.file_verdicts[0].reverse_importers_in_shared,
            )

            rep_direct_cli = fpc.classify_change(root, ["freetalon/cli.py"])
            self.assertEqual(rep_direct_cli.verdict, fpc.BATCH_GATE_COUPLED)

    def test_audit_detects_hardcoded_static_ports_and_allows_ephemeral(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            _write(
                root,
                "tests/test_static_ports.py",
                "import socket\n"
                "from http.server import ThreadingHTTPServer\n"
                "def test_bad(GossipService, Handler):\n"
                "    s = socket.socket()\n"
                "    s.bind(('localhost', 48101))\n"
                "    GossipService(port=48311)\n"
                "    ThreadingHTTPServer(('localhost', 18080), Handler)\n",
            )
            _write(
                root,
                "tests/test_ephemeral_ports.py",
                "import socket\n"
                "from http.server import ThreadingHTTPServer\n"
                "def test_ok(GossipService, Handler, free_port):\n"
                "    s = socket.socket()\n"
                "    s.bind(('localhost', 0))\n"
                "    GossipService(port=free_port)\n"
                "    ThreadingHTTPServer(('localhost', 0), Handler)\n"
                "    cfg = {'port': 8765}\n"
                "    return cfg\n",
            )
            hazards = fpc.audit_test_coupling(root, min_severity="high")
            bad = [h for h in hazards if h.path == "tests/test_static_ports.py"]
            good = [h for h in hazards if h.path == "tests/test_ephemeral_ports.py"]
            self.assertEqual([h.kind for h in bad], ["hardcoded_static_port"] * 3)
            self.assertEqual([h.line for h in bad], [5, 6, 7])
            self.assertEqual(good, [])

    def test_audit_detects_uncleaned_sys_path_in_functions_and_allows_module_or_guarded(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            _write(
                root,
                "tests/test_sys_path_leak.py",
                "import sys\n"
                "sys.path.insert(0, '/opt/repo')\n"
                "def test_bad():\n"
                "    sys.path.insert(0, '/opt/rogue')\n"
                "    sys.path.append('/opt/extra')\n"
                "    sys.path[0] = '/opt/override'\n"
                "    del sys.path[0]\n",
            )
            _write(
                root,
                "tests/test_sys_path_clean.py",
                "import sys\n"
                "from unittest import mock\n"
                "sys.path.insert(0, '/opt/repo')\n"
                "def test_ok_patch_object():\n"
                "    with mock.patch.object(sys, 'path', list(sys.path)):\n"
                "        sys.path.insert(0, '/opt/scoped')\n"
                "def test_ok_patch_str():\n"
                "    with mock.patch('sys.path', list(sys.path)):\n"
                "        sys.path.append('/opt/scoped2')\n"
                "def test_ok_try_finally():\n"
                "    orig = list(sys.path)\n"
                "    try:\n"
                "        sys.path.insert(0, '/opt/scoped3')\n"
                "    finally:\n"
                "        sys.path[:] = orig\n",
            )
            hazards = fpc.audit_test_coupling(root, min_severity="high")
            bad = [h for h in hazards if h.path == "tests/test_sys_path_leak.py"]
            good = [h for h in hazards if h.path == "tests/test_sys_path_clean.py"]
            self.assertEqual([h.kind for h in bad], ["uncleaned_sys_path"] * 4)
            self.assertEqual([h.line for h in bad], [4, 5, 6, 7])
            self.assertEqual(good, [])

    def test_audit_detects_unbounded_urlopen_and_allows_bounded_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            _write(
                root,
                "tests/test_urlopen_bad.py",
                "import urllib.request\n"
                "from urllib.request import urlopen\n"
                "def test_bad(req):\n"
                "    urllib.request.urlopen(req)\n"
                "    urlopen('http://localhost/health')\n"
                "    urllib.request.urlopen(req, timeout=None)\n"
                "    urllib.request.urlopen(req, None, None)\n",
            )
            _write(
                root,
                "tests/test_urlopen_ok.py",
                "import urllib.request\n"
                "from urllib.request import urlopen\n"
                "def test_ok(req, kw):\n"
                "    urllib.request.urlopen(req, timeout=3.0)\n"
                "    urlopen('http://localhost/health', timeout=5)\n"
                "    urllib.request.urlopen(req, None, 2.5)\n"
                "    urllib.request.urlopen(req, **kw)\n",
            )
            hazards = fpc.audit_test_coupling(root, min_severity="high")
            bad = [h for h in hazards if h.path == "tests/test_urlopen_bad.py"]
            good = [h for h in hazards if h.path == "tests/test_urlopen_ok.py"]
            self.assertEqual([h.kind for h in bad], ["unbounded_urlopen"] * 4)
            self.assertEqual([h.line for h in bad], [4, 5, 6, 7])
            self.assertEqual(good, [])


if __name__ == "__main__":
    unittest.main()
