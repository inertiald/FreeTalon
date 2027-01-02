"""Hermetic unit tests for ShardSandbox & per-test leak isolation in run_ci_test_shard."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SHARD_SCRIPT = REPO_ROOT / "scripts" / "run_ci_test_shard.py"


def _load_shard_module():
    spec = importlib.util.spec_from_file_location("run_ci_test_shard_iso", SHARD_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    prev = sys.modules.get(spec.name)
    sys.modules[spec.name] = mod
    try:
        spec.loader.exec_module(mod)
    finally:
        if prev is None:
            sys.modules.pop(spec.name, None)
        else:
            sys.modules[spec.name] = prev
    return mod


class ShardSandboxTests(unittest.TestCase):
    def test_sandbox_isolates_temp_xdg_and_state_db_and_restores_on_exit(self) -> None:
        mod = _load_shard_module()
        with tempfile.TemporaryDirectory() as base_str:
            base = Path(base_str)
            clean_env = {
                k: v
                for k, v in os.environ.items()
                if k not in ("TMPDIR", "TEMP", "TMP", "XDG_CACHE_HOME", "XDG_CONFIG_HOME", "FREETALON_STATE_DB_PATH")
            }
            with mock.patch.dict(os.environ, clean_env, clear=True):
                with mod.ShardSandbox(3, base_dir=base) as sb:
                    self.assertIsNotNone(sb.root)
                    self.assertTrue(sb.root.is_dir())
                    self.assertEqual(os.environ["TMPDIR"], str(sb.tmp_dir))
                    self.assertEqual(os.environ["TEMP"], str(sb.tmp_dir))
                    self.assertEqual(os.environ["TMP"], str(sb.tmp_dir))
                    self.assertEqual(os.environ["XDG_CACHE_HOME"], str(sb.xdg_cache_dir))
                    self.assertEqual(os.environ["XDG_CONFIG_HOME"], str(sb.xdg_config_dir))
                    self.assertEqual(os.environ["FREETALON_STATE_DB_PATH"], str(sb.state_db_path))
                    self.assertEqual(Path(tempfile.gettempdir()), sb.tmp_dir)
                    sandbox_root = sb.root

                # Cleaned up and env restored after exit.
                self.assertFalse(sandbox_root.exists())
                for key in ("TMPDIR", "TEMP", "TMP", "XDG_CACHE_HOME", "XDG_CONFIG_HOME", "FREETALON_STATE_DB_PATH"):
                    self.assertNotIn(key, os.environ)

    def test_sandbox_preserves_caller_state_db_and_supports_keep(self) -> None:
        mod = _load_shard_module()
        with tempfile.TemporaryDirectory() as base_str:
            base = Path(base_str)
            caller_db = str(base / "caller.db")
            with mock.patch.dict(os.environ, {"FREETALON_STATE_DB_PATH": caller_db}, clear=False):
                with mod.ShardSandbox(1, base_dir=base, keep=True) as sb:
                    self.assertEqual(os.environ["FREETALON_STATE_DB_PATH"], caller_db)
                    kept_root = sb.root
                self.assertIsNotNone(kept_root)
                self.assertTrue(kept_root.is_dir())
                self.assertEqual(os.environ["FREETALON_STATE_DB_PATH"], caller_db)


class TestIsolationLeakTests(unittest.TestCase):
    def _write_leaky_suite(self, root: Path) -> Path:
        tests_dir = root / "sample_tests"
        tests_dir.mkdir(parents=True, exist_ok=True)
        (tests_dir / "test_leaky.py").write_text(
            "import os, tempfile, unittest\n"
            "from pathlib import Path\n"
            "\n"
            "class LeakyOrderTests(unittest.TestCase):\n"
            "    def test_01_leaks_env_and_cwd(self):\n"
            "        os.environ['FT_LEAK_KEY_A'] = 'poisoned'\n"
            "        d = Path(tempfile.mkdtemp(prefix='ft_cwd_'))\n"
            "        os.chdir(d)\n"
            "\n"
            "    def test_02_sees_clean_state_after_revert(self):\n"
            "        self.assertNotIn('FT_LEAK_KEY_A', os.environ)\n",
            encoding="utf-8",
        )
        return tests_dir

    def test_isolate_tests_reverts_env_and_cwd_leaks_and_records_json(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tests_dir = self._write_leaky_suite(root)
            timing_json = root / "timing.json"
            proc = subprocess.run(
                [
                    sys.executable,
                    str(SHARD_SCRIPT),
                    "--shard-index", "0",
                    "--shard-count", "1",
                    "--start-dir", str(tests_dir),
                    "--isolate-shard",
                    "--sandbox-base", str(root / "sandboxes"),
                    "--isolate-tests",
                    "--timing-json", str(timing_json),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
            self.assertIn("detected & reverted 1 test isolation leak(s)", proc.stdout)
            payload = json.loads(timing_json.read_text(encoding="utf-8"))
            self.assertTrue(payload["was_successful"])
            iso = payload["isolation"]
            self.assertTrue(iso["shard_isolated"])
            self.assertTrue(iso["tests_isolated"])
            self.assertFalse(iso["fail_on_leak"])
            self.assertEqual(iso["leak_count"], 1)
            leak = iso["leaks"][0]
            self.assertIn("test_01_leaks_env_and_cwd", leak["test_id"])
            self.assertEqual(leak["env_added"], ["FT_LEAK_KEY_A"])
            self.assertIsNotNone(leak["cwd_before"])
            self.assertIsNotNone(leak["cwd_after"])
            self.assertNotEqual(leak["cwd_before"], leak["cwd_after"])

    def test_fail_on_leak_marks_leaking_test_as_failure_and_exits_nonzero(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tests_dir = self._write_leaky_suite(root)
            timing_json = root / "timing_strict.json"
            proc = subprocess.run(
                [
                    sys.executable,
                    str(SHARD_SCRIPT),
                    "--shard-index", "0",
                    "--shard-count", "1",
                    "--start-dir", str(tests_dir),
                    "--fail-on-leak",
                    "--timing-json", str(timing_json),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 1, msg=proc.stdout + proc.stderr)
            payload = json.loads(timing_json.read_text(encoding="utf-8"))
            self.assertFalse(payload["was_successful"])
            self.assertTrue(payload["isolation"]["fail_on_leak"])
            self.assertEqual(payload["isolation"]["leak_count"], 1)

    def test_clean_suite_passes_with_fail_on_leak_and_zero_leaks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tests_dir = root / "clean_tests"
            tests_dir.mkdir(parents=True, exist_ok=True)
            (tests_dir / "test_clean.py").write_text(
                "import os, tempfile, unittest\n"
                "from pathlib import Path\n"
                "\n"
                "class CleanTests(unittest.TestCase):\n"
                "    def test_uses_isolated_tmp(self):\n"
                "        p = Path(tempfile.gettempdir()) / 'probe.txt'\n"
                "        p.write_text('ok', encoding='utf-8')\n"
                "        self.assertEqual(p.read_text(encoding='utf-8'), 'ok')\n"
                "        self.assertIn('ft_shard_0_', str(p))\n",
                encoding="utf-8",
            )
            timing_json = root / "timing_clean.json"
            proc = subprocess.run(
                [
                    sys.executable,
                    str(SHARD_SCRIPT),
                    "--shard-index", "0",
                    "--shard-count", "1",
                    "--start-dir", str(tests_dir),
                    "--isolate-shard",
                    "--fail-on-leak",
                    "--timing-json", str(timing_json),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
            payload = json.loads(timing_json.read_text(encoding="utf-8"))
            self.assertTrue(payload["was_successful"])
            self.assertEqual(payload["isolation"]["leak_count"], 0)
            self.assertEqual(payload["isolation"]["leaks"], [])

    def test_env_removed_and_modified_keys_are_restored(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tests_dir = root / "mutate_tests"
            tests_dir.mkdir(parents=True, exist_ok=True)
            (tests_dir / "test_mutate.py").write_text(
                "import os, unittest\n"
                "\n"
                "class EnvMutateTests(unittest.TestCase):\n"
                "    def test_01_removes_and_modifies(self):\n"
                "        os.environ.pop('FT_ORIG_REMOVE', None)\n"
                "        os.environ['FT_ORIG_MOD'] = 'changed'\n"
                "\n"
                "    def test_02_sees_original_values(self):\n"
                "        self.assertEqual(os.environ.get('FT_ORIG_REMOVE'), 'keep_me')\n"
                "        self.assertEqual(os.environ.get('FT_ORIG_MOD'), 'original')\n",
                encoding="utf-8",
            )
            timing_json = root / "timing_mutate.json"
            env = dict(os.environ)
            env["FT_ORIG_REMOVE"] = "keep_me"
            env["FT_ORIG_MOD"] = "original"
            proc = subprocess.run(
                [
                    sys.executable,
                    str(SHARD_SCRIPT),
                    "--shard-index", "0",
                    "--shard-count", "1",
                    "--start-dir", str(tests_dir),
                    "--isolate-tests",
                    "--timing-json", str(timing_json),
                ],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
            payload = json.loads(timing_json.read_text(encoding="utf-8"))
            leak = payload["isolation"]["leaks"][0]
            self.assertEqual(leak["env_removed"], ["FT_ORIG_REMOVE"])
            self.assertEqual(leak["env_modified"], ["FT_ORIG_MOD"])

    def test_isolate_tests_reverts_sys_path_and_sys_modules_poisoning(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tests_dir = root / "mod_leak_tests"
            tests_dir.mkdir(parents=True, exist_ok=True)
            rogue_dir = str(root / "rogue_sys_path_entry")
            (tests_dir / "test_mod_leak.py").write_text(
                "import sys, types, unittest\n"
                "\n"
                "class SysModuleAndPathLeakTests(unittest.TestCase):\n"
                "    def test_01_poisons_sys_path_and_modules(self):\n"
                f"        sys.path.insert(0, {rogue_dir!r})\n"
                "        sys.modules['ft_fake_optional_dep'] = None\n"
                "        sys.modules.pop('collections', None)\n"
                "        sys.modules['json'] = types.ModuleType('json_stub')\n"
                "\n"
                "    def test_02_sees_restored_sys_path_and_modules(self):\n"
                f"        self.assertNotIn({rogue_dir!r}, sys.path)\n"
                "        self.assertNotIn('ft_fake_optional_dep', sys.modules)\n"
                "        self.assertIn('collections', sys.modules)\n"
                "        self.assertTrue(hasattr(sys.modules['json'], 'dumps'))\n",
                encoding="utf-8",
            )
            timing_json = root / "timing_mod_leak.json"
            proc = subprocess.run(
                [
                    sys.executable,
                    str(SHARD_SCRIPT),
                    "--shard-index", "0",
                    "--shard-count", "1",
                    "--start-dir", str(tests_dir),
                    "--isolate-tests",
                    "--timing-json", str(timing_json),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
            payload = json.loads(timing_json.read_text(encoding="utf-8"))
            self.assertTrue(payload["was_successful"])
            self.assertEqual(payload["isolation"]["leak_count"], 1)
            leak = payload["isolation"]["leaks"][0]
            self.assertIn("test_01_poisons_sys_path_and_modules", leak["test_id"])
            self.assertEqual(leak["sys_path_added"], [rogue_dir])
            self.assertEqual(leak["sys_path_removed"], [])
            self.assertFalse(leak["sys_path_reordered"])
            self.assertEqual(leak["modules_removed"], ["collections"])
            self.assertEqual(leak["modules_replaced"], ["json"])
            self.assertEqual(leak["modules_poisoned_none"], ["ft_fake_optional_dep"])

    def test_fail_on_leak_catches_sys_modules_poisoning_and_still_reverts(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tests_dir = root / "strict_mod_tests"
            tests_dir.mkdir(parents=True, exist_ok=True)
            (tests_dir / "test_strict_mod.py").write_text(
                "import sys, unittest\n"
                "\n"
                "class StrictModTests(unittest.TestCase):\n"
                "    def test_01_poisons_none_sentinel(self):\n"
                "        sys.modules['ft_blocked_dep'] = None\n"
                "\n"
                "    def test_02_still_runs_clean(self):\n"
                "        self.assertNotIn('ft_blocked_dep', sys.modules)\n",
                encoding="utf-8",
            )
            timing_json = root / "timing_strict_mod.json"
            proc = subprocess.run(
                [
                    sys.executable,
                    str(SHARD_SCRIPT),
                    "--shard-index", "0",
                    "--shard-count", "1",
                    "--start-dir", str(tests_dir),
                    "--fail-on-leak",
                    "--timing-json", str(timing_json),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 1, msg=proc.stdout + proc.stderr)
            payload = json.loads(timing_json.read_text(encoding="utf-8"))
            self.assertFalse(payload["was_successful"])
            self.assertEqual(payload["isolation"]["leak_count"], 1)
            self.assertEqual(
                payload["isolation"]["leaks"][0]["modules_poisoned_none"],
                ["ft_blocked_dep"],
            )

    def test_legitimate_lazy_import_is_not_flagged_as_module_leak(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tests_dir = root / "lazy_import_tests"
            tests_dir.mkdir(parents=True, exist_ok=True)
            (tests_dir / "test_lazy.py").write_text(
                "import unittest\n"
                "\n"
                "class LazyImportTests(unittest.TestCase):\n"
                "    def test_imports_stdlib_module_lazily(self):\n"
                "        import colorsys\n"
                "        self.assertEqual(colorsys.rgb_to_hsv(1.0, 0.0, 0.0), (0.0, 1.0, 1.0))\n",
                encoding="utf-8",
            )
            timing_json = root / "timing_lazy.json"
            proc = subprocess.run(
                [
                    sys.executable,
                    str(SHARD_SCRIPT),
                    "--shard-index", "0",
                    "--shard-count", "1",
                    "--start-dir", str(tests_dir),
                    "--fail-on-leak",
                    "--timing-json", str(timing_json),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
            payload = json.loads(timing_json.read_text(encoding="utf-8"))
            self.assertTrue(payload["was_successful"])
            self.assertEqual(payload["isolation"]["leak_count"], 0)

    def test_sys_path_reorder_detected_and_restored(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tests_dir = root / "reorder_tests"
            tests_dir.mkdir(parents=True, exist_ok=True)
            (tests_dir / "test_reorder.py").write_text(
                "import sys, unittest\n"
                "\n"
                "class SysPathReorderTests(unittest.TestCase):\n"
                "    def test_01_reorders_sys_path(self):\n"
                "        if len(sys.path) >= 2:\n"
                "            sys.path[0], sys.path[1] = sys.path[1], sys.path[0]\n"
                "\n"
                "    def test_02_noop(self):\n"
                "        self.assertGreaterEqual(len(sys.path), 2)\n",
                encoding="utf-8",
            )
            timing_json = root / "timing_reorder.json"
            proc = subprocess.run(
                [
                    sys.executable,
                    str(SHARD_SCRIPT),
                    "--shard-index", "0",
                    "--shard-count", "1",
                    "--start-dir", str(tests_dir),
                    "--isolate-tests",
                    "--timing-json", str(timing_json),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
            payload = json.loads(timing_json.read_text(encoding="utf-8"))
            self.assertEqual(payload["isolation"]["leak_count"], 1)
            leak = payload["isolation"]["leaks"][0]
            self.assertTrue(leak["sys_path_reordered"])
            self.assertEqual(leak["sys_path_added"], [])
            self.assertEqual(leak["sys_path_removed"], [])


if __name__ == "__main__":
    unittest.main()