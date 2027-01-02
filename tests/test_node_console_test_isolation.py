"""Hermetic regression tests for node-console test-suite isolation.

Guards against os.environ, tempdir (mkdtemp), and sys.modules leakage in:
- tests/test_node_console_beacon.py
- tests/test_node_console_sigterm.py
- tests/test_node_console_field.py
"""

from __future__ import annotations

import ast
import glob
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

TESTS_DIR = Path(__file__).resolve().parent
GUARDED_TEST_FILES = (
    "test_node_console_beacon.py",
    "test_node_console_sigterm.py",
    "test_node_console_field.py",
)

SENTINEL_ENV_KEYS = (
    "FREETALON_ETC",
    "FREETALON_VAR",
    "FREETALON_APPLY",
    "FREETALON_MACHINE_ID",
    "FREETALON_ETHTOOL",
)


def _find_bare_environ_mutations(path: Path) -> list[int]:
    """Return line numbers of any direct os.environ[...] assign/delete."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    hits: list[int] = []

    def _is_os_environ_sub(node: ast.AST) -> bool:
        if not isinstance(node, ast.Subscript):
            return False
        val = node.value
        return (
            isinstance(val, ast.Attribute)
            and val.attr == "environ"
            and isinstance(val.value, ast.Name)
            and val.value.id == "os"
        )

    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            if any(_is_os_environ_sub(t) for t in node.targets):
                hits.append(node.lineno)
        elif isinstance(node, ast.Delete):
            if any(_is_os_environ_sub(t) for t in node.targets):
                hits.append(node.lineno)
    return sorted(hits)


def _find_mkdtemp_calls(path: Path) -> list[int]:
    """Return line numbers of any tempfile.mkdtemp(...) calls."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    hits: list[int] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            fn = node.func
            if isinstance(fn, ast.Attribute) and fn.attr == "mkdtemp":
                hits.append(node.lineno)
            elif isinstance(fn, ast.Name) and fn.id == "mkdtemp":
                hits.append(node.lineno)
    return sorted(hits)


class NodeConsoleIsolationTests(unittest.TestCase):
    def test_no_bare_os_environ_mutations_in_guarded_tests(self) -> None:
        for name in GUARDED_TEST_FILES:
            path = TESTS_DIR / name
            self.assertEqual(
                _find_bare_environ_mutations(path),
                [],
                f"{name} must use mock.patch.dict(os.environ, ...) instead of bare os.environ[...] mutations",
            )

    def test_no_leaked_mkdtemp_in_guarded_tests(self) -> None:
        for name in GUARDED_TEST_FILES:
            path = TESTS_DIR / name
            self.assertEqual(
                _find_mkdtemp_calls(path),
                [],
                f"{name} must use TemporaryDirectory instead of uncleaned mkdtemp",
            )

    def test_beacon_load_console_preserves_env_unset_and_preset(self) -> None:
        from tests import test_node_console_beacon as beacon_mod

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            clean_env = {k: v for k, v in os.environ.items() if k not in SENTINEL_ENV_KEYS}
            with mock.patch.dict(os.environ, clean_env, clear=True):
                before = dict(os.environ)
                mod = beacon_mod._load_console(tmp)
                self.assertEqual(dict(os.environ), before)
                self.assertEqual(str(mod.ETC), str(tmp / "etc"))
                self.assertEqual(str(mod.VAR), str(tmp / "var"))

            sentinels = {k: f"sentinel-{k}" for k in SENTINEL_ENV_KEYS}
            with mock.patch.dict(os.environ, sentinels, clear=False):
                before = dict(os.environ)
                beacon_mod._load_console(tmp)
                self.assertEqual(dict(os.environ), before)

    def test_sigterm_load_console_preserves_env(self) -> None:
        from tests import test_node_console_sigterm as sigterm_mod

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            clean_env = {k: v for k, v in os.environ.items() if k not in SENTINEL_ENV_KEYS}
            with mock.patch.dict(os.environ, clean_env, clear=True):
                before = dict(os.environ)
                mod = sigterm_mod._load_console(tmp)
                self.assertEqual(dict(os.environ), before)
                self.assertEqual(str(mod.ETC), str(tmp / "etc"))
                self.assertEqual(str(mod.VAR), str(tmp / "var"))

    def test_field_load_console_preserves_env_and_cleans_tempdir_and_sys_modules(self) -> None:
        from tests import test_node_console_field as field_mod

        clean_env = {k: v for k, v in os.environ.items() if k not in SENTINEL_ENV_KEYS}
        before_dirs = set(glob.glob(os.path.join(tempfile.gettempdir(), "field-test-*")))
        with mock.patch.dict(os.environ, clean_env, clear=True):
            before = dict(os.environ)
            mod = field_mod._load_console()
            self.assertEqual(dict(os.environ), before)
            self.assertTrue(hasattr(mod, "CONSOLE_VERSION"))
        after_dirs = set(glob.glob(os.path.join(tempfile.gettempdir(), "field-test-*")))
        self.assertEqual(after_dirs - before_dirs, set())

        field_mod.tearDownModule()
        self.assertNotIn("node_console_field", sys.modules)


if __name__ == "__main__":
    unittest.main()
