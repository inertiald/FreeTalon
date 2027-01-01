"""Runner-layer process-group and cgroup-scope job teardown (B3 orphan fix).

Addresses the 2026-12-29 INTAKE defect ("B3 orphan-`yes` leak"): during B3
live heat proofs, child processes spawned by a job's shell outlived the
parent ``sh`` process when ``sh`` exited or was killed.

This module provides pure-stdlib, standalone-safe process-group isolation
and whole-tree teardown so every fleet job runs in its own session/process
group (``start_new_session=True``) and teardown kills the entire process
group (``SIGTERM`` -> bounded grace -> ``SIGKILL``) plus optional systemd
user scope unit (``systemctl --user kill/stop/reset-failed``), leaving zero
surviving descendants even if the parent shell dies first.
"""

from __future__ import annotations

import argparse
import dataclasses
import errno
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

DEFAULT_GRACE_S = 2.0
DEFAULT_POLL_INTERVAL_S = 0.05
SIGKILL_WAIT_S = 1.0


@dataclasses.dataclass(frozen=True)
class TeardownResult:
    """Structured outcome of tearing down a job's process group / scope."""

    pgid: int
    scope_unit: str | None
    initial_pids: tuple[int, ...]
    sigterm_sent: bool
    sigkill_sent: bool
    survivor_pids: tuple[int, ...]
    scope_stopped: bool
    elapsed_s: float

    @property
    def clean(self) -> bool:
        """True iff zero live processes remain in the job's process group."""
        return len(self.survivor_pids) == 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "pgid": self.pgid,
            "scope_unit": self.scope_unit,
            "initial_pids": list(self.initial_pids),
            "sigterm_sent": self.sigterm_sent,
            "sigkill_sent": self.sigkill_sent,
            "survivor_pids": list(self.survivor_pids),
            "scope_stopped": self.scope_stopped,
            "elapsed_s": round(self.elapsed_s, 4),
            "clean": self.clean,
        }


@dataclasses.dataclass(frozen=True)
class IsolatedJobResult:
    """Outcome of running a job with guaranteed process-group teardown."""

    argv: tuple[str, ...]
    pid: int
    pgid: int
    returncode: int | None
    timed_out: bool
    stdout: str | None
    stderr: str | None
    teardown: TeardownResult

    def to_dict(self) -> dict[str, Any]:
        return {
            "argv": list(self.argv),
            "pid": self.pid,
            "pgid": self.pgid,
            "returncode": self.returncode,
            "timed_out": self.timed_out,
            "teardown": self.teardown.to_dict(),
        }


def _parse_proc_stat(stat_text: str) -> tuple[str, int] | None:
    """Extract ``(state, pgrp)`` from Linux ``/proc/<pid>/stat`` content.

    Handles process names containing spaces or parentheses by splitting on
    the final ``')'``.
    """
    rparen = stat_text.rfind(")")
    if rparen < 0:
        return None
    rest = stat_text[rparen + 1 :].split()
    # After ')': field 0=state, 1=ppid, 2=pgrp
    if len(rest) < 3:
        return None
    try:
        return rest[0], int(rest[2])
    except ValueError:
        return None


def list_pgid_pids(pgid: int, *, proc_root: str | Path = "/proc") -> list[int]:
    """Return sorted live (non-zombie) PIDs belonging to ``pgid``.

    Uses Linux ``/proc/<pid>/stat`` when available, falling back to an
    ``os.killpg(pgid, 0)`` existence check on non-procfs platforms.
    """
    if pgid <= 0:
        return []
    proc_path = Path(proc_root)
    if proc_path.is_dir():
        pids: list[int] = []
        try:
            entries = list(proc_path.iterdir())
        except OSError:
            entries = []
        for entry in entries:
            name = entry.name
            if not name.isdigit():
                continue
            try:
                stat_text = (entry / "stat").read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            parsed = _parse_proc_stat(stat_text)
            if parsed is None:
                continue
            state, proc_pgrp = parsed
            if proc_pgrp == pgid and state != "Z":
                pids.append(int(name))
        pids.sort()
        return pids

    # Non-procfs fallback: probe the process group via signal 0.
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return []
    except PermissionError:
        return [pgid]
    return [pgid]


def _send_pgid_signal(pgid: int, sig: int) -> bool:
    """Send ``sig`` to process group ``pgid``. Returns True if delivered."""
    try:
        os.killpg(pgid, sig)
        return True
    except ProcessLookupError:
        return False
    except OSError as exc:
        if exc.errno == errno.ESRCH:
            return False
        raise


def _default_systemctl_runner(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(argv),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=5.0,
        check=False,
    )


def _teardown_scope_unit(
    scope_unit: str,
    systemctl_runner: Callable[[Sequence[str]], Any] | None = None,
) -> bool:
    """Best-effort teardown of a systemd user scope unit for a fleet job."""
    runner = systemctl_runner or _default_systemctl_runner
    commands = (
        ("systemctl", "--user", "kill", "--kill-who=all", "--signal=SIGKILL", scope_unit),
        ("systemctl", "--user", "stop", scope_unit),
        ("systemctl", "--user", "reset-failed", scope_unit),
    )
    ran_any = False
    for cmd in commands:
        try:
            runner(cmd)
            ran_any = True
        except (FileNotFoundError, OSError, subprocess.TimeoutExpired):
            return False
    return ran_any


def _validate_target_pgid(pgid: int) -> None:
    if isinstance(pgid, bool) or not isinstance(pgid, int) or pgid <= 1:
        raise ValueError(f"refusing unsafe target pgid: {pgid!r}")
    if pgid == os.getpgrp():
        raise ValueError(
            f"refusing to tear down caller's own process group ({pgid})"
        )


def teardown_process_group(
    pgid: int,
    *,
    grace_s: float = DEFAULT_GRACE_S,
    poll_interval_s: float = DEFAULT_POLL_INTERVAL_S,
    scope_unit: str | None = None,
    systemctl_runner: Callable[[Sequence[str]], Any] | None = None,
    proc_root: str | Path = "/proc",
) -> TeardownResult:
    """Kill every process in ``pgid`` (and optional systemd user scope).

    Sends ``SIGTERM`` to ``-pgid``, waits up to ``grace_s`` for all members to
    exit, then escalates to ``SIGKILL`` on ``-pgid`` if any member survives.
    Safe to call even after the parent shell has already exited or been killed.
    """
    _validate_target_pgid(pgid)
    if grace_s < 0:
        raise ValueError(f"grace_s must be >= 0, got {grace_s!r}")
    if poll_interval_s <= 0:
        raise ValueError(f"poll_interval_s must be > 0, got {poll_interval_s!r}")

    start = time.monotonic()
    initial = tuple(list_pgid_pids(pgid, proc_root=proc_root))
    sigterm_sent = False
    sigkill_sent = False

    if initial or _send_pgid_signal(pgid, 0):
        sigterm_sent = _send_pgid_signal(pgid, signal.SIGTERM)
        deadline = time.monotonic() + grace_s
        while True:
            alive = list_pgid_pids(pgid, proc_root=proc_root)
            if not alive:
                break
            now = time.monotonic()
            if now >= deadline:
                break
            time.sleep(min(poll_interval_s, deadline - now))

        if list_pgid_pids(pgid, proc_root=proc_root):
            sigkill_sent = _send_pgid_signal(pgid, signal.SIGKILL)
            kill_deadline = time.monotonic() + SIGKILL_WAIT_S
            while True:
                alive = list_pgid_pids(pgid, proc_root=proc_root)
                if not alive or time.monotonic() >= kill_deadline:
                    break
                time.sleep(min(poll_interval_s, max(0.005, kill_deadline - time.monotonic())))

    scope_stopped = False
    if scope_unit:
        scope_stopped = _teardown_scope_unit(scope_unit, systemctl_runner=systemctl_runner)

    survivors = tuple(list_pgid_pids(pgid, proc_root=proc_root))
    return TeardownResult(
        pgid=pgid,
        scope_unit=scope_unit,
        initial_pids=initial,
        sigterm_sent=sigterm_sent,
        sigkill_sent=sigkill_sent,
        survivor_pids=survivors,
        scope_stopped=scope_stopped,
        elapsed_s=time.monotonic() - start,
    )


class IsolatedJobProcess:
    """Subprocess wrapper that runs a job in its own process group and reaps the tree."""

    def __init__(
        self,
        argv: Sequence[str],
        *,
        cwd: str | Path | None = None,
        env: Mapping[str, str] | None = None,
        scope_unit: str | None = None,
        capture_output: bool = False,
        systemctl_runner: Callable[[Sequence[str]], Any] | None = None,
    ) -> None:
        if not argv:
            raise ValueError("argv must be non-empty")
        self.argv = tuple(str(a) for a in argv)
        self.scope_unit = scope_unit
        self._systemctl_runner = systemctl_runner
        pipe = subprocess.PIPE if capture_output else None
        self.proc: subprocess.Popen[str] = subprocess.Popen(
            list(self.argv),
            cwd=str(cwd) if cwd is not None else None,
            env=dict(env) if env is not None else None,
            stdout=pipe,
            stderr=pipe,
            text=True,
            start_new_session=True,
        )
        # With start_new_session=True, the child is the session & process-group leader.
        self.pgid: int = self.proc.pid

    def terminate_tree(
        self,
        *,
        grace_s: float = DEFAULT_GRACE_S,
        poll_interval_s: float = DEFAULT_POLL_INTERVAL_S,
    ) -> TeardownResult:
        """Tear down the entire job process group and reap the leader process."""
        result = teardown_process_group(
            self.pgid,
            grace_s=grace_s,
            poll_interval_s=poll_interval_s,
            scope_unit=self.scope_unit,
            systemctl_runner=self._systemctl_runner,
        )
        try:
            self.proc.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            pass
        return result

    def wait_and_teardown(
        self,
        *,
        timeout_s: float | None = None,
        grace_s: float = DEFAULT_GRACE_S,
        poll_interval_s: float = DEFAULT_POLL_INTERVAL_S,
    ) -> IsolatedJobResult:
        """Wait for the job leader (or timeout), then unconditionally reap the whole group."""
        timed_out = False
        stdout: str | None = None
        stderr: str | None = None
        try:
            stdout, stderr = self.proc.communicate(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            timed_out = True
            teardown = self.terminate_tree(grace_s=grace_s, poll_interval_s=poll_interval_s)
            try:
                stdout, stderr = self.proc.communicate(timeout=1.0)
            except subprocess.TimeoutExpired:
                pass
            return IsolatedJobResult(
                argv=self.argv,
                pid=self.proc.pid,
                pgid=self.pgid,
                returncode=self.proc.returncode,
                timed_out=True,
                stdout=stdout,
                stderr=stderr,
                teardown=teardown,
            )

        # Even when the parent shell exits normally or crashes early, reap any
        # orphaned children/grandchildren still alive in the process group.
        teardown = teardown_process_group(
            self.pgid,
            grace_s=grace_s,
            poll_interval_s=poll_interval_s,
            scope_unit=self.scope_unit,
            systemctl_runner=self._systemctl_runner,
        )
        return IsolatedJobResult(
            argv=self.argv,
            pid=self.proc.pid,
            pgid=self.pgid,
            returncode=self.proc.returncode,
            timed_out=timed_out,
            stdout=stdout,
            stderr=stderr,
            teardown=teardown,
        )

    def __enter__(self) -> IsolatedJobProcess:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.terminate_tree()


def run_isolated_job(
    argv: Sequence[str],
    *,
    timeout_s: float | None = None,
    grace_s: float = DEFAULT_GRACE_S,
    poll_interval_s: float = DEFAULT_POLL_INTERVAL_S,
    cwd: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    scope_unit: str | None = None,
    capture_output: bool = False,
    systemctl_runner: Callable[[Sequence[str]], Any] | None = None,
) -> IsolatedJobResult:
    """Run ``argv`` in an isolated process group with guaranteed zero-orphan teardown."""
    job = IsolatedJobProcess(
        argv,
        cwd=cwd,
        env=env,
        scope_unit=scope_unit,
        capture_output=capture_output,
        systemctl_runner=systemctl_runner,
    )
    return job.wait_and_teardown(
        timeout_s=timeout_s,
        grace_s=grace_s,
        poll_interval_s=poll_interval_s,
    )


def run_live_orphan_proof(*, grace_s: float = 0.25) -> dict[str, Any]:
    """Execute the B3 live proof: spawn child-spawning sh, kill sh, assert 0 survivors."""
    with tempfile.TemporaryDirectory(prefix="freetalon-b3-proof-") as tmp:
        pid_file = Path(tmp) / "children.pids"
        ready_file = Path(tmp) / "stubborn.ready"
        stubborn_py = Path(tmp) / "stubborn.py"
        stubborn_py.write_text(
            "import os, signal, time\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            f"open({str(ready_file)!r}, 'w').write(str(os.getpid()))\n"
            "while True:\n"
            "    time.sleep(0.2)\n",
            encoding="utf-8",
        )
        shell_cmd = (
            f"{sys.executable} -c 'import time; time.sleep(60)' &\n"
            f"echo $! >> {pid_file}\n"
            f"{sys.executable} {stubborn_py} &\n"
            f"echo $! >> {pid_file}\n"
            "sleep 60\n"
        )
        job = IsolatedJobProcess(["/bin/sh", "-c", shell_cmd])
        # Wait until both children record PIDs and the stubborn child arms SIG_IGN.
        deadline = time.monotonic() + 5.0
        child_pids: list[int] = []
        while time.monotonic() < deadline:
            if pid_file.exists() and ready_file.exists():
                lines = [
                    ln.strip()
                    for ln in pid_file.read_text(encoding="utf-8").splitlines()
                    if ln.strip()
                ]
                if len(lines) >= 2:
                    child_pids = [int(ln) for ln in lines[:2]]
                    break
            time.sleep(0.02)

        # Kill ONLY the parent shell (simulating B3 sh exit while children live).
        os.kill(job.proc.pid, signal.SIGKILL)
        job.proc.wait(timeout=2.0)

        orphans_before = list_pgid_pids(job.pgid)
        teardown = teardown_process_group(job.pgid, grace_s=grace_s)
        survivors_after = list_pgid_pids(job.pgid)

        return {
            "parent_pid": job.proc.pid,
            "pgid": job.pgid,
            "spawned_child_pids": child_pids,
            "orphans_before_teardown": orphans_before,
            "teardown": teardown.to_dict(),
            "survivors_after_teardown": survivors_after,
            "clean": teardown.clean and len(survivors_after) == 0 and len(orphans_before) >= 2,
        }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python3 -m freetalon.fleet.process_group",
        description="Process-group isolated job runner and teardown utility (B3 orphan fix).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run", help="Run a command in an isolated process group.")
    p_run.add_argument("--timeout", type=float, default=None, help="Wall-clock timeout in seconds.")
    p_run.add_argument("--grace", type=float, default=DEFAULT_GRACE_S, help="SIGTERM grace seconds before SIGKILL.")
    p_run.add_argument("--scope", type=str, default=None, help="Optional systemd user scope unit name.")
    p_run.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON result summary.")
    p_run.add_argument("argv", nargs=argparse.REMAINDER, help="Command to execute (prefix with --).")

    p_td = sub.add_parser("teardown", help="Tear down a job process group by PGID.")
    p_td.add_argument("--pgid", type=int, required=True, help="Target process group ID.")
    p_td.add_argument("--grace", type=float, default=DEFAULT_GRACE_S, help="SIGTERM grace seconds before SIGKILL.")
    p_td.add_argument("--scope", type=str, default=None, help="Optional systemd user scope unit name.")

    p_proof = sub.add_parser("self-proof", help="Run the live B3 parent-kill zero-survivor proof.")
    p_proof.add_argument("--grace", type=float, default=0.25, help="SIGTERM grace seconds for the proof.")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.command == "run":
        cmd = list(args.argv)
        if cmd and cmd[0] == "--":
            cmd = cmd[1:]
        if not cmd:
            print("error: missing command after --", file=sys.stderr)
            return 2
        res = run_isolated_job(
            cmd,
            timeout_s=args.timeout,
            grace_s=args.grace,
            scope_unit=args.scope,
            capture_output=args.as_json,
        )
        if args.as_json:
            print(json.dumps(res.to_dict(), indent=2))
        if res.timed_out:
            return 124
        return int(res.returncode or 0)

    if args.command == "teardown":
        res = teardown_process_group(args.pgid, grace_s=args.grace, scope_unit=args.scope)
        print(json.dumps(res.to_dict(), indent=2))
        return 0 if res.clean else 1

    if args.command == "self-proof":
        report = run_live_orphan_proof(grace_s=args.grace)
        print(json.dumps(report, indent=2))
        return 0 if report["clean"] else 1

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
