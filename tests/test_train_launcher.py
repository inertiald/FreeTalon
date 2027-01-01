"""Hermetic tests for scripts/train_launcher_common.sh and scripts/lint_train_drivers.py."""

from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time
import unittest


REPO_ROOT = Path(__file__).resolve().parent.parent
COMMON_SH = REPO_ROOT / "scripts" / "train_launcher_common.sh"
LINTER_PY = REPO_ROOT / "scripts" / "lint_train_drivers.py"

sys.path.insert(0, str(REPO_ROOT / "scripts"))
import lint_train_drivers  # noqa: E402


def _make_executable(path: Path, body: str) -> Path:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


class TrainLauncherCommonTests(unittest.TestCase):
    def _run_bash(self, script: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        merged = os.environ.copy()
        if env:
            merged.update(env)
        return subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            text=True,
            env=merged,
            check=False,
        )

    def test_syntax_and_idempotent_double_source(self) -> None:
        syntax = subprocess.run(
            ["bash", "-n", str(COMMON_SH)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(syntax.returncode, 0, syntax.stderr)

        res = self._run_bash(
            f'. "{COMMON_SH}" && . "{COMMON_SH}" && type -t train_run_gate_and_finisher'
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stdout.strip(), "function")

    def test_resolve_gate_log_picks_newest_nonempty_and_skips_empty_decoy(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            log_dir = Path(td)
            older = log_dir / "suite-gate-502716d-20270101081500.log"
            newer = log_dir / "suite-gate-502716d-20270101082000.log"
            empty_decoy = log_dir / "suite-gate-502716d-20270101082500.log"
            other_sha = log_dir / "suite-gate-aaaaaaa-20270101083000.log"

            older.write_text("older pass\n", encoding="utf-8")
            newer.write_text("ran=4568/4568 PASS\n", encoding="utf-8")
            empty_decoy.write_text("", encoding="utf-8")
            other_sha.write_text("wrong sha\n", encoding="utf-8")

            now = time.time()
            os.utime(older, (now - 60, now - 60))
            os.utime(newer, (now - 30, now - 30))
            os.utime(empty_decoy, (now - 10, now - 10))
            os.utime(other_sha, (now, now))

            res = self._run_bash(
                f'. "{COMMON_SH}" && train_resolve_gate_log "{log_dir}" "502716d1234567890"'
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(res.stdout.strip(), str(newer))

            # Missing SHA must fail non-zero.
            missing = self._run_bash(
                f'. "{COMMON_SH}" && train_resolve_gate_log "{log_dir}" "deadbeef"'
            )
            self.assertNotEqual(missing.returncode, 0)
            self.assertIn("no non-empty suite-gate-deadbee", missing.stderr)

    def test_run_suite_gate_requires_explicit_expected_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            gate = _make_executable(td_path / "run-suite-gate.sh", "#!/bin/bash\nexit 0\n")
            res = self._run_bash(
                f'. "{COMMON_SH}" && train_run_suite_gate --tip 502716d '
                f'--log-dir "{td_path}" --gate-script "{gate}"'
            )
            self.assertEqual(res.returncode, 2)
            self.assertIn("expected_skipped", res.stderr)

            bad_int = self._run_bash(
                f'. "{COMMON_SH}" && train_run_suite_gate --tip 502716d '
                f'--expected-skipped nope --log-dir "{td_path}" --gate-script "{gate}"'
            )
            self.assertEqual(bad_int.returncode, 2)
            self.assertIn("expected_skipped", bad_int.stderr)

    def test_run_merge_finisher_rejects_wrong_train_flag_and_empty_gate_log(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fin = _make_executable(td_path / "merge-finisher.sh", "#!/bin/bash\nexit 0\n")
            empty_log = td_path / "empty.log"
            empty_log.write_text("", encoding="utf-8")

            wrong_flag = self._run_bash(
                f'. "{COMMON_SH}" && train_run_merge_finisher '
                f'--train dev/ledger-x --expected-main 502716d '
                f'--expected-skipped-fleet 13 --expected-skipped-cleanroom 14 '
                f'--fleet-gate-log "{empty_log}" --finisher-script "{fin}"'
            )
            self.assertEqual(wrong_flag.returncode, 2)
            self.assertIn("--train-branch", wrong_flag.stderr)

            empty_err = self._run_bash(
                f'. "{COMMON_SH}" && train_run_merge_finisher '
                f'--train-branch dev/ledger-x --expected-main 502716d '
                f'--expected-skipped-fleet 13 --expected-skipped-cleanroom 14 '
                f'--fleet-gate-log "{empty_log}" --finisher-script "{fin}"'
            )
            self.assertEqual(empty_err.returncode, 2)
            self.assertIn("missing or empty", empty_err.stderr)

    def test_end_to_end_gate_and_finisher_canonical_args(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            log_dir = td_path / "logs"
            log_dir.mkdir()
            gate_args_out = td_path / "gate_args.txt"
            fin_args_out = td_path / "fin_args.txt"

            gate = _make_executable(
                td_path / "run-suite-gate.sh",
                "#!/bin/bash\n"
                f'printf "%s\\n" "$@" > "{gate_args_out}"\n'
                'tip="$1"\n'
                f'printf "FLEET GATE PASS ran=4568/4568\\n" > "{log_dir}/suite-gate-${{tip:0:7}}-20270101090000.log"\n'
                "exit 0\n",
            )
            fin = _make_executable(
                td_path / "merge-finisher.sh",
                "#!/bin/bash\n"
                f'printf "%s\\n" "$@" > "{fin_args_out}"\n'
                "exit 0\n",
            )

            res = self._run_bash(
                f'. "{COMMON_SH}" && train_run_gate_and_finisher '
                f'--train-branch dev/ledger-pr31 '
                f'--tip d38f96c999 '
                f'--expected-main 502716d '
                f'--expected-dev 60af7e5 '
                f'--expected-skipped-fleet 13 '
                f'--expected-skipped-cleanroom 14 '
                f'--log-dir "{log_dir}" '
                f'--gate-script "{gate}" '
                f'--finisher-script "{fin}"'
            )
            self.assertEqual(res.returncode, 0, res.stderr)

            gate_argv = gate_args_out.read_text(encoding="utf-8").splitlines()
            self.assertEqual(gate_argv, ["d38f96c999", "13"])

            fin_argv = fin_args_out.read_text(encoding="utf-8").splitlines()
            self.assertIn("--train-branch", fin_argv)
            self.assertNotIn("--train", fin_argv)
            self.assertEqual(fin_argv[fin_argv.index("--train-branch") + 1], "dev/ledger-pr31")
            self.assertEqual(fin_argv[fin_argv.index("--expected-main") + 1], "502716d")
            self.assertEqual(fin_argv[fin_argv.index("--expected-dev") + 1], "60af7e5")
            self.assertEqual(fin_argv[fin_argv.index("--expected-skipped-fleet") + 1], "13")
            self.assertEqual(fin_argv[fin_argv.index("--expected-skipped-cleanroom") + 1], "14")
            self.assertEqual(
                fin_argv[fin_argv.index("--fleet-gate-log") + 1],
                str(log_dir / "suite-gate-d38f96c-20270101090000.log"),
            )

    def test_gate_failure_aborts_before_finisher(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            log_dir = td_path / "logs"
            log_dir.mkdir()
            fin_called = td_path / "fin_called"

            gate = _make_executable(td_path / "run-suite-gate.sh", "#!/bin/bash\nexit 1\n")
            fin = _make_executable(
                td_path / "merge-finisher.sh",
                f'#!/bin/bash\ntouch "{fin_called}"\nexit 0\n',
            )

            res = self._run_bash(
                f'. "{COMMON_SH}" && train_run_gate_and_finisher '
                f'--train-branch dev/ledger-pr31 '
                f'--tip d38f96c '
                f'--expected-main 502716d '
                f'--expected-skipped-fleet 13 '
                f'--expected-skipped-cleanroom 14 '
                f'--log-dir "{log_dir}" '
                f'--gate-script "{gate}" '
                f'--finisher-script "{fin}"'
            )
            self.assertEqual(res.returncode, 1)
            self.assertFalse(fin_called.exists())


class TrainDriverLinterTests(unittest.TestCase):
    def test_catches_all_five_hand_rolled_driver_bugs(self) -> None:
        buggy_driver = """#!/bin/bash
set -euo pipefail
git fetch origin
git checkout dev/ledger-pr30
git rebase origin/main
git push origin dev/ledger-pr30
$WS/tools/run-suite-gate.sh "$TIP" > "$WS/logs/pr30-gate.log"
$WS/tools/merge-finisher.sh \\
    --train dev/ledger-pr30 \\
    --expected-main 502716d \\
    --fleet-gate-log "$WS/logs/pr30-gate.log"
"""
        findings = lint_train_drivers.lint_driver_text(buggy_driver, path="tools/pr30-train-driver.sh")
        codes = {f.code for f in findings}
        self.assertEqual(
            codes,
            {
                "WRONG_FINISHER_TRAIN_FLAG",
                "MISSING_EXPECTED_SKIPPED",
                "REDIRECTED_GATE_STDOUT_LOG",
                "STALE_CLONE_CHECKOUT_WITHOUT_RESET",
                "PLAIN_GIT_PUSH_AFTER_REBASE",
            },
        )

    def test_clean_driver_using_shared_launcher_passes(self) -> None:
        clean_driver = """#!/bin/bash
set -euo pipefail
. "$REPO/scripts/train_launcher_common.sh"
git fetch origin
git checkout dev/ledger-pr31
git reset --hard origin/dev/ledger-pr31
git rebase origin/main
git push --force-with-lease origin dev/ledger-pr31
TIP=$(git rev-parse HEAD)
train_run_gate_and_finisher \\
    --train-branch dev/ledger-pr31 \\
    --tip "$TIP" \\
    --expected-main 502716d \\
    --expected-skipped-fleet 13 \\
    --expected-skipped-cleanroom 14
"""
        findings = lint_train_drivers.lint_driver_text(clean_driver, path="tools/pr31-train-driver.sh")
        self.assertEqual(findings, [])

    def test_cli_json_output_and_exit_codes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            bad = td_path / "pr30-train-driver.sh"
            bad.write_text(
                "#!/bin/bash\n$WS/tools/merge-finisher.sh --train dev/x\n",
                encoding="utf-8",
            )
            res = subprocess.run(
                [sys.executable, str(LINTER_PY), "--json", str(td_path)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 1)
            payload = json.loads(res.stdout)
            self.assertFalse(payload["ok"])
            self.assertEqual(payload["count"], 1)
            self.assertEqual(payload["findings"][0]["code"], "WRONG_FINISHER_TRAIN_FLAG")

            good = td_path / "pr31-train-driver.sh"
            good.write_text(
                "#!/bin/bash\n. scripts/train_launcher_common.sh\n",
                encoding="utf-8",
            )
            res_ok = subprocess.run(
                [sys.executable, str(LINTER_PY), "--json", str(good)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res_ok.returncode, 0)
            payload_ok = json.loads(res_ok.stdout)
            self.assertTrue(payload_ok["ok"])
            self.assertEqual(payload_ok["count"], 0)


if __name__ == "__main__":
    unittest.main()
