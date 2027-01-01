"""Hermetic tests for INTAKE #31 child-reaping guards in screening_driver_common.sh."""
from __future__ import annotations

import os
import shutil
import signal
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
COMMON = REPO_ROOT / "scripts" / "screening_driver_common.sh"


def _pid_exists(pid: int) -> bool:
    """Return True if pid is alive and not a zombie."""
    stat_path = Path(f"/proc/{pid}/stat")
    if stat_path.exists():
        try:
            text = stat_path.read_text(encoding="utf-8", errors="replace")
            after_comm = text.rsplit(") ", 1)[-1]
            state = after_comm.split()[0]
            return state not in ("Z", "X")
        except OSError:
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _cleanup_pid(pid: int) -> None:
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass


class ScreeningDriverReapTests(unittest.TestCase):
    def test_bash_syntax_and_double_source_idempotent(self) -> None:
        syntax = subprocess.run(
            ["bash", "-n", str(COMMON)],
            capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(syntax.returncode, 0, syntax.stderr)

        res = subprocess.run(
            ["bash", "-c", f'. "{COMMON}"; . "{COMMON}"; type -t screening_reap_children'],
            capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stdout.strip(), "function")

    def test_reap_children_terminates_nested_descendants(self) -> None:
        script = f"""
set -eu
. "{COMMON}"
bash -c 'sleep 60 & echo GRANDCHILD=$!; sleep 60' &
child=$!
echo CHILD=$child
sleep 0.3
desc="$(screening_list_descendants "$$")"
echo "DESC_COUNT=$(printf '%s\\n' "$desc" | grep -c '^[0-9]\\+$' || true)"
screening_reap_children "$$" 1
rc=$?
echo "REAP_RC=$rc"
"""
        out = subprocess.run(
            ["bash", "-c", script],
            capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(out.returncode, 0, out.stderr + out.stdout)
        kv = dict(
            line.split("=", 1) for line in out.stdout.splitlines() if "=" in line
        )
        child_pid = int(kv["CHILD"])
        grandchild_pid = int(kv["GRANDCHILD"])
        try:
            self.assertGreaterEqual(int(kv["DESC_COUNT"]), 2)
            self.assertEqual(kv["REAP_RC"], "0")
            self.assertFalse(_pid_exists(child_pid))
            self.assertFalse(_pid_exists(grandchild_pid))
        finally:
            _cleanup_pid(child_pid)
            _cleanup_pid(grandchild_pid)

    def test_reap_children_escalates_sigkill_on_sigterm_ignoring_child(self) -> None:
        script = f"""
set -eu
. "{COMMON}"
bash -c 'trap "" TERM; while true; do sleep 0.2; done' &
stubborn=$!
echo STUBBORN=$stubborn
sleep 0.2
screening_reap_children "$$" 0.3
echo "REAP_RC=$?"
"""
        out = subprocess.run(
            ["bash", "-c", script],
            capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(out.returncode, 0, out.stderr + out.stdout)
        kv = dict(
            line.split("=", 1) for line in out.stdout.splitlines() if "=" in line
        )
        stubborn_pid = int(kv["STUBBORN"])
        try:
            self.assertEqual(kv["REAP_RC"], "0")
            self.assertFalse(_pid_exists(stubborn_pid))
        finally:
            _cleanup_pid(stubborn_pid)

    def test_reap_children_refuses_unsafe_pids(self) -> None:
        for bad in ("0", "1", "notapid"):
            out = subprocess.run(
                ["bash", "-c", f'. "{COMMON}"; screening_reap_children "{bad}" 0.1'],
                capture_output=True, text=True, timeout=15,
            )
            self.assertNotEqual(out.returncode, 0)
            self.assertIn("refusing unsafe root_pid", out.stderr)

    def test_reap_dir_orphans_catches_deleted_worktree_sleeper(self) -> None:
        if not Path("/proc").is_dir():
            self.skipTest("/proc not available")

        tmp = Path(tempfile.mkdtemp(prefix="ft-intake31-"))
        worktree = tmp / "b-cdb64a53-run1"
        worktree.mkdir()
        sleeper = subprocess.Popen(
            ["sleep", "60"],
            cwd=str(worktree),
            start_new_session=True,
        )
        try:
            # Remove the worktree while the sleeper is still inside it (INTAKE #31).
            shutil.rmtree(worktree)
            self.assertFalse(worktree.exists())
            self.assertTrue(_pid_exists(sleeper.pid))

            found = subprocess.run(
                [
                    "bash", "-c",
                    f'. "{COMMON}"; screening_list_dir_orphans "{worktree}"',
                ],
                capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(found.returncode, 0, found.stderr)
            found_pids = {int(x) for x in found.stdout.split() if x.isdigit()}
            self.assertIn(sleeper.pid, found_pids)

            reaped = subprocess.run(
                [
                    "bash", "-c",
                    f'. "{COMMON}"; screening_reap_dir_orphans "{worktree}" 0.5',
                ],
                capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(reaped.returncode, 0, reaped.stderr)
            sleeper.wait(timeout=5)
            self.assertFalse(_pid_exists(sleeper.pid))
        finally:
            _cleanup_pid(sleeper.pid)
            try:
                sleeper.wait(timeout=2)
            except Exception:
                pass
            shutil.rmtree(tmp, ignore_errors=True)

    def test_reap_dir_orphans_refuses_root_and_empty(self) -> None:
        for bad in ("", "/"):
            out = subprocess.run(
                ["bash", "-c", f'. "{COMMON}"; screening_reap_dir_orphans "{bad}" 0.1'],
                capture_output=True, text=True, timeout=15,
            )
            self.assertNotEqual(out.returncode, 0)
            self.assertIn("refusing empty or root dir_path", out.stderr)

    def test_install_reap_trap_reaps_on_exit_and_preserves_exit_code(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pid_file = Path(tmp) / "child.pid"
            driver = Path(tmp) / "driver.sh"
            driver.write_text(
                f'#!/bin/bash\n'
                f'set -u\n'
                f'. "{COMMON}"\n'
                f'screening_install_reap_trap 0.5\n'
                f'sleep 60 &\n'
                f'echo $! > "{pid_file}"\n'
                f'exit 42\n',
                encoding="utf-8",
            )
            out = subprocess.run(
                ["bash", str(driver)],
                capture_output=True, text=True, timeout=20,
            )
            self.assertEqual(out.returncode, 42, out.stderr)
            child_pid = int(pid_file.read_text(encoding="utf-8").strip())
            try:
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and _pid_exists(child_pid):
                    time.sleep(0.05)
                self.assertFalse(_pid_exists(child_pid))
            finally:
                _cleanup_pid(child_pid)


if __name__ == "__main__":
    unittest.main()
