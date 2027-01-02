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
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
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


if __name__ == "__main__":
    unittest.main()
