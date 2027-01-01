"""Hermetic unit tests and live orphan proof for B3 process-group teardown."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from freetalon.fleet.process_group import (
    IsolatedJobProcess,
    list_pgid_pids,
    run_isolated_job,
    run_live_orphan_proof,
    teardown_process_group,
)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # Check /proc/<pid>/stat to exclude un-reaped zombies from live check.
    stat_path = Path(f"/proc/{pid}/stat")
    if stat_path.exists():
        try:
            text = stat_path.read_text(encoding="utf-8", errors="replace")
            rparen = text.rfind(")")
            if rparen >= 0:
                fields = text[rparen + 1 :].split()
                if fields and fields[0] == "Z":
                    return False
        except OSError:
            return False
    return True


class ProcessGroupTeardownTests(unittest.TestCase):
    def test_live_proof_parent_shell_killed_zero_survivors(self) -> None:
        """B3 acceptance proof: kill parent sh, verify orphaned children exist, then reap to 0."""
        with tempfile.TemporaryDirectory(prefix="ft-b3-test-") as tmp:
            pid_file = Path(tmp) / "kids.pids"
            sh_script = (
                f"{sys.executable} -c 'import time; time.sleep(60)' &\n"
                f"echo $! >> {pid_file}\n"
                f"{sys.executable} -c 'import time; time.sleep(60)' &\n"
                f"echo $! >> {pid_file}\n"
                "sleep 60\n"
            )
            job = IsolatedJobProcess(["/bin/sh", "-c", sh_script])
            try:
                deadline = time.monotonic() + 5.0
                child_pids: list[int] = []
                while time.monotonic() < deadline:
                    if pid_file.exists():
                        lines = [
                            ln.strip()
                            for ln in pid_file.read_text(encoding="utf-8").splitlines()
                            if ln.strip()
                        ]
                        if len(lines) >= 2:
                            child_pids = [int(ln) for ln in lines[:2]]
                            break
                    time.sleep(0.02)
                self.assertEqual(len(child_pids), 2, "expected two spawned child PIDs")

                # Kill ONLY the parent shell (exact B3 orphan-yes failure mode).
                os.kill(job.proc.pid, signal.SIGKILL)
                job.proc.wait(timeout=2.0)

                # Confirm the orphaned children actually outlived sh before teardown.
                orphans = list_pgid_pids(job.pgid)
                for cpid in child_pids:
                    self.assertIn(cpid, orphans)
                    self.assertTrue(_pid_alive(cpid))

                # Runner teardown kills the entire process group -> zero survivors.
                res = teardown_process_group(job.pgid, grace_s=0.3)
                self.assertTrue(res.clean)
                self.assertTrue(res.sigterm_sent)
                self.assertEqual(res.survivor_pids, ())
                self.assertEqual(list_pgid_pids(job.pgid), [])
                for cpid in child_pids:
                    self.assertFalse(_pid_alive(cpid), f"orphan pid {cpid} survived teardown")
            finally:
                # Safety net in case an assertion failed before teardown.
                if list_pgid_pids(job.pgid):
                    teardown_process_group(job.pgid, grace_s=0.1)

    def test_live_proof_normal_shell_exit_reaps_background_children(self) -> None:
        """Even when sh exits 0 cleanly, backgrounded children are torn down."""
        with tempfile.TemporaryDirectory(prefix="ft-b3-exit0-") as tmp:
            pid_file = Path(tmp) / "bg.pid"
            sh_script = (
                f"{sys.executable} -c 'import time; time.sleep(60)' &\n"
                f"echo $! > {pid_file}\n"
                "exit 0\n"
            )
            res = run_isolated_job(["/bin/sh", "-c", sh_script], grace_s=0.3)
            self.assertEqual(res.returncode, 0)
            self.assertFalse(res.timed_out)
            self.assertTrue(res.teardown.clean)
            self.assertEqual(res.teardown.survivor_pids, ())
            bg_pid = int(pid_file.read_text(encoding="utf-8").strip())
            self.assertFalse(_pid_alive(bg_pid))

    def test_live_proof_sigterm_ignoring_child_escalates_to_sigkill(self) -> None:
        """A child ignoring SIGTERM is killed via SIGKILL escalation."""
        with tempfile.TemporaryDirectory(prefix="ft-b3-sigkill-") as tmp:
            pid_file = Path(tmp) / "stubborn.pid"
            stubborn = (
                "import os, signal, time\n"
                "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                f"open({str(pid_file)!r}, 'w').write(str(os.getpid()))\n"
                "while True:\n"
                "    time.sleep(0.2)\n"
            )
            job = IsolatedJobProcess([sys.executable, "-c", stubborn])
            try:
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline and not pid_file.exists():
                    time.sleep(0.02)
                self.assertTrue(pid_file.exists())
                # Small pause so SIGTERM handler is installed before teardown.
                time.sleep(0.05)

                td = job.terminate_tree(grace_s=0.15, poll_interval_s=0.02)
                self.assertTrue(td.clean)
                self.assertTrue(td.sigterm_sent)
                self.assertTrue(td.sigkill_sent)
                self.assertEqual(td.survivor_pids, ())
                self.assertFalse(_pid_alive(job.proc.pid))
            finally:
                if list_pgid_pids(job.pgid):
                    teardown_process_group(job.pgid, grace_s=0.05)

    def test_live_proof_timeout_tears_down_entire_tree(self) -> None:
        """A timed-out job reaps both the shell and all spawned children."""
        with tempfile.TemporaryDirectory(prefix="ft-b3-timeout-") as tmp:
            pid_file = Path(tmp) / "kid.pid"
            sh_script = (
                f"{sys.executable} -c 'import time; time.sleep(60)' &\n"
                f"echo $! > {pid_file}\n"
                "sleep 60\n"
            )
            res = run_isolated_job(
                ["/bin/sh", "-c", sh_script],
                timeout_s=0.3,
                grace_s=0.2,
                capture_output=True,
            )
            self.assertTrue(res.timed_out)
            self.assertTrue(res.teardown.clean)
            self.assertEqual(res.teardown.survivor_pids, ())
            self.assertEqual(list_pgid_pids(res.pgid), [])
            if pid_file.exists():
                kid = int(pid_file.read_text(encoding="utf-8").strip())
                self.assertFalse(_pid_alive(kid))

    def test_refuses_unsafe_or_self_pgid(self) -> None:
        for bad in (0, -1, 1, os.getpgrp(), True):
            with self.assertRaises(ValueError):
                teardown_process_group(bad)  # type: ignore[arg-type]

    def test_scope_unit_teardown_invokes_systemctl(self) -> None:
        recorded: list[tuple[str, ...]] = []

        def fake_systemctl(cmd: list[str] | tuple[str, ...]) -> None:
            recorded.append(tuple(cmd))

        # Use a nonexistent high PGID so no real process is touched.
        td = teardown_process_group(
            999_999,
            grace_s=0.05,
            scope_unit="freetalon-job-b3-test.scope",
            systemctl_runner=fake_systemctl,
        )
        self.assertTrue(td.clean)
        self.assertTrue(td.scope_stopped)
        self.assertEqual(
            recorded,
            [
                ("systemctl", "--user", "kill", "--kill-who=all", "--signal=SIGKILL", "freetalon-job-b3-test.scope"),
                ("systemctl", "--user", "stop", "freetalon-job-b3-test.scope"),
                ("systemctl", "--user", "reset-failed", "freetalon-job-b3-test.scope"),
            ],
        )

    def test_run_live_orphan_proof_and_cli(self) -> None:
        report = run_live_orphan_proof(grace_s=0.2)
        self.assertTrue(report["clean"])
        self.assertGreaterEqual(len(report["orphans_before_teardown"]), 2)
        self.assertEqual(report["survivors_after_teardown"], [])
        self.assertTrue(report["teardown"]["sigkill_sent"])

        proc = subprocess.run(
            [sys.executable, "-m", "freetalon.fleet.process_group", "self-proof", "--grace", "0.2"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertTrue(payload["clean"])
        self.assertEqual(payload["survivors_after_teardown"], [])


if __name__ == "__main__":
    unittest.main()
