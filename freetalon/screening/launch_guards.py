"""Launch guards and preflight primitives for screening/train drivers.

Addresses three recurring 2026-12-31 operational machinery defects:

1. **Stale train-clone force-push guard**: train drivers that reuse a
   persistent clone and run ``git fetch`` + ``git checkout <branch>``
   without resetting to ``origin/<branch>`` can rebase a stale local tip
   and force-push a branch backward over newer commits.
   :func:`sync_train_clone` always fast-forwards/resets the local branch
   to ``<remote>/<branch>`` before any rebase, and
   :func:`assert_not_backward_push` verifies that a candidate push tip
   never drops commits on ``<remote>/<branch>``.
2. **Holdout sequencer non-root & writability preflight**: launching a
   holdout sequencer as ``root`` poisons driver log/pid/exit files and
   ``.grading/`` directories with root ownership so subsequent
   non-root runs fail with ``PermissionError``.
   :func:`check_sequencer_launch_discipline` asserts non-root execution,
   optional expected user match, and non-root writable artifact paths
   before the caller touches the serving pool.
3. **Sequential screening-batch preflight wait**: sequential chunks in a
   batch wrapper previously aborted immediately on residual heat from
   the previous chunk (``>= 58 C``) or on the previous chunk's own model
   still resident in Ollama ``/api/ps``.
   :func:`wait_for_batch_preflight` performs a bounded poll until both
   temperature is strictly below ``max_temp_c`` and Ollama reports zero
   resident models.

Stdlib-only; zero external dependencies.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Optional, Sequence


DEFAULT_COOLDOWN_MAX_C = 58.0
DEFAULT_WAIT_TIMEOUT_S = 600.0
DEFAULT_POLL_INTERVAL_S = 5.0


class LaunchGuardError(RuntimeError):
    """Raised when a git or preflight guard check fails unexpectedly."""


@dataclass(frozen=True)
class TrainCloneSyncResult:
    ok: bool
    repo_dir: str
    remote: str
    branch: str
    before_sha: Optional[str]
    remote_sha: str
    after_sha: str
    was_stale: bool
    detail: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class BackwardPushCheckResult:
    ok: bool
    remote_ref: str
    remote_sha: str
    target_sha: str
    is_ancestor: bool
    detail: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class LaunchDisciplineViolation:
    path: str
    code: str
    detail: str

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class LaunchDisciplineResult:
    ok: bool
    uid: int
    user: str
    expected_user: Optional[str]
    checked_paths: tuple[str, ...]
    violations: tuple[LaunchDisciplineViolation, ...] = ()

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "uid": self.uid,
            "user": self.user,
            "expected_user": self.expected_user,
            "checked_paths": list(self.checked_paths),
            "violations": [v.to_dict() for v in self.violations],
        }


@dataclass(frozen=True)
class BatchPreflightResult:
    ok: bool
    elapsed_s: float
    polls: int
    max_temp_c: float
    last_temp_c: Optional[float]
    last_models: tuple[str, ...] = field(default_factory=tuple)
    reason: str = ""

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "elapsed_s": round(self.elapsed_s, 3),
            "polls": self.polls,
            "max_temp_c": self.max_temp_c,
            "last_temp_c": self.last_temp_c,
            "last_models": list(self.last_models),
            "reason": self.reason,
        }


def _default_git_runner(
    args: Sequence[str],
    cwd: Path,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=False,
    )


def _git_rev_parse(
    repo_dir: Path,
    ref: str,
    runner: Callable[[Sequence[str], Path], subprocess.CompletedProcess[str]],
) -> Optional[str]:
    proc = runner(["rev-parse", "--verify", ref], repo_dir)
    if proc.returncode != 0:
        return None
    return proc.stdout.strip() or None


def sync_train_clone(
    repo_dir: str | Path,
    branch: str,
    *,
    remote: str = "origin",
    runner: Callable[[Sequence[str], Path], subprocess.CompletedProcess[str]] = _default_git_runner,
) -> TrainCloneSyncResult:
    """Fetch ``remote/branch`` and reset local ``branch`` hard to match it.

    Prevents stale persistent train-clone checkouts from rebasing an
    outdated local branch tip and force-pushing a branch backward.
    """
    repo = Path(repo_dir)
    remote_ref = f"{remote}/{branch}"

    fetch = runner(["fetch", remote, branch], repo)
    if fetch.returncode != 0:
        raise LaunchGuardError(
            f"git fetch {remote} {branch} failed (rc={fetch.returncode}): {fetch.stderr.strip()}"
        )

    remote_sha = _git_rev_parse(repo, remote_ref, runner)
    if not remote_sha:
        raise LaunchGuardError(f"remote ref {remote_ref!r} not found after fetch")

    before_sha = _git_rev_parse(repo, f"refs/heads/{branch}", runner)
    was_stale = before_sha is not None and before_sha != remote_sha

    if before_sha is None:
        co = runner(["checkout", "-B", branch, remote_ref], repo)
    else:
        co = runner(["checkout", branch], repo)
    if co.returncode != 0:
        raise LaunchGuardError(
            f"git checkout {branch} failed (rc={co.returncode}): {co.stderr.strip()}"
        )

    reset = runner(["reset", "--hard", remote_ref], repo)
    if reset.returncode != 0:
        raise LaunchGuardError(
            f"git reset --hard {remote_ref} failed (rc={reset.returncode}): {reset.stderr.strip()}"
        )

    after_sha = _git_rev_parse(repo, "HEAD", runner) or ""
    if after_sha != remote_sha:
        raise LaunchGuardError(
            f"post-reset HEAD {after_sha!r} != {remote_ref} {remote_sha!r}"
        )

    detail = (
        f"reset stale local {branch} {before_sha[:7]} -> {after_sha[:7]}"
        if was_stale and before_sha
        else f"synced {branch} at {after_sha[:7]}"
    )
    return TrainCloneSyncResult(
        ok=True,
        repo_dir=str(repo),
        remote=remote,
        branch=branch,
        before_sha=before_sha,
        remote_sha=remote_sha,
        after_sha=after_sha,
        was_stale=was_stale,
        detail=detail,
    )


def assert_not_backward_push(
    repo_dir: str | Path,
    branch: str,
    target_sha: str = "HEAD",
    *,
    remote: str = "origin",
    runner: Callable[[Sequence[str], Path], subprocess.CompletedProcess[str]] = _default_git_runner,
) -> BackwardPushCheckResult:
    """Verify ``remote/branch`` is an ancestor of ``target_sha``.

    Returns ``ok=False`` if pushing ``target_sha`` to ``branch`` would
    drop commits already present on ``remote/branch`` (backward push).
    """
    repo = Path(repo_dir)
    remote_ref = f"{remote}/{branch}"

    remote_sha = _git_rev_parse(repo, remote_ref, runner)
    if not remote_sha:
        raise LaunchGuardError(f"remote ref {remote_ref!r} not found")
    resolved_target = _git_rev_parse(repo, target_sha, runner)
    if not resolved_target:
        raise LaunchGuardError(f"target ref {target_sha!r} not found")

    anc = runner(["merge-base", "--is-ancestor", remote_sha, resolved_target], repo)
    if anc.returncode == 0:
        return BackwardPushCheckResult(
            ok=True,
            remote_ref=remote_ref,
            remote_sha=remote_sha,
            target_sha=resolved_target,
            is_ancestor=True,
            detail=f"{remote_ref} ({remote_sha[:7]}) is ancestor of {resolved_target[:7]}",
        )
    if anc.returncode == 1:
        return BackwardPushCheckResult(
            ok=False,
            remote_ref=remote_ref,
            remote_sha=remote_sha,
            target_sha=resolved_target,
            is_ancestor=False,
            detail=(
                f"REFUSED: pushing {resolved_target[:7]} would move {remote_ref} "
                f"backward or drop {remote_sha[:7]}"
            ),
        )
    raise LaunchGuardError(
        f"git merge-base failed (rc={anc.returncode}): {anc.stderr.strip()}"
    )


def _nearest_existing_parent(path: Path) -> Optional[Path]:
    cur = path.parent
    while True:
        if cur.exists():
            return cur
        if cur.parent == cur:
            return None
        cur = cur.parent


def check_sequencer_launch_discipline(
    paths: Iterable[str | Path],
    *,
    expected_user: Optional[str] = "seeker",
    current_uid: Optional[int] = None,
    current_user: Optional[str] = None,
    check_children: bool = True,
    stat_fn: Callable[[Path], os.stat_result] = os.stat,
    writable_fn: Callable[[Path], bool] = lambda p: os.access(p, os.W_OK),
) -> LaunchDisciplineResult:
    """Assert non-root execution and writable, non-root-owned artifact paths.

    Designed to run at the top of holdout sequencers before stopping the
    serving pool so root launches or stale root-owned ``.grading/`` or
    driver log/pid/exit artifacts fail fast without poisoning exam state.
    """
    uid = os.geteuid() if current_uid is None else int(current_uid)
    user = getpass.getuser() if current_user is None else str(current_user)
    violations: list[LaunchDisciplineViolation] = []
    checked: list[str] = []

    if uid == 0:
        violations.append(
            LaunchDisciplineViolation(
                path="<process>",
                code="root_launch_forbidden",
                detail=f"sequencer must not run as root (uid=0, user={user})",
            )
        )
    if expected_user and user != expected_user:
        violations.append(
            LaunchDisciplineViolation(
                path="<process>",
                code="unexpected_user",
                detail=f"expected user {expected_user!r}, got {user!r} (uid={uid})",
            )
        )

    def _inspect_existing(target: Path) -> None:
        checked.append(str(target))
        try:
            st = stat_fn(target)
        except OSError as exc:
            violations.append(
                LaunchDisciplineViolation(
                    path=str(target),
                    code="stat_error",
                    detail=f"cannot stat path: {exc}",
                )
            )
            return
        if st.st_uid == 0:
            violations.append(
                LaunchDisciplineViolation(
                    path=str(target),
                    code="root_owned_artifact",
                    detail=f"path is owned by root (uid=0); chown or remove before launch",
                )
            )
        if not writable_fn(target):
            violations.append(
                LaunchDisciplineViolation(
                    path=str(target),
                    code="not_writable",
                    detail=f"path is not writable by uid={uid} ({user})",
                )
            )

    for raw in paths:
        p = Path(raw)
        if p.exists():
            _inspect_existing(p)
            if check_children and p.is_dir():
                try:
                    children = sorted(p.iterdir(), key=lambda c: c.name)
                except OSError as exc:
                    violations.append(
                        LaunchDisciplineViolation(
                            path=str(p),
                            code="dir_unreadable",
                            detail=f"cannot list directory: {exc}",
                        )
                    )
                    continue
                for child in children:
                    _inspect_existing(child)
        else:
            parent = _nearest_existing_parent(p)
            if parent is None:
                checked.append(str(p))
                violations.append(
                    LaunchDisciplineViolation(
                        path=str(p),
                        code="missing_parent",
                        detail="no existing parent directory found",
                    )
                )
            else:
                _inspect_existing(parent)

    return LaunchDisciplineResult(
        ok=len(violations) == 0,
        uid=uid,
        user=user,
        expected_user=expected_user,
        checked_paths=tuple(checked),
        violations=tuple(violations),
    )


def fetch_ollama_resident_models(
    ollama_base: str,
    *,
    timeout_s: float = 5.0,
) -> list[str]:
    """Query ``<ollama_base>/api/ps`` and return names of resident models."""
    url = ollama_base.rstrip("/") + "/api/ps"
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
        raise LaunchGuardError(f"ollama /api/ps probe failed ({url}): {exc}") from exc
    models = payload.get("models") if isinstance(payload, dict) else None
    if not isinstance(models, list):
        return []
    names: list[str] = []
    for item in models:
        if isinstance(item, dict):
            name = item.get("name") or item.get("model") or ""
            if name:
                names.append(str(name))
        elif isinstance(item, str) and item:
            names.append(item)
    return names


def wait_for_batch_preflight(
    read_temp_c: Optional[Callable[[], Optional[float]]] = None,
    read_ollama_models: Optional[Callable[[], Sequence[str]]] = None,
    *,
    max_temp_c: float = DEFAULT_COOLDOWN_MAX_C,
    timeout_s: float = DEFAULT_WAIT_TIMEOUT_S,
    poll_interval_s: float = DEFAULT_POLL_INTERVAL_S,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock_fn: Callable[[], float] = time.monotonic,
) -> BatchPreflightResult:
    """Bounded poll until temperature < ``max_temp_c`` and Ollama is empty.

    Both checks are optional: omit ``read_temp_c`` to skip cooldown wait,
    or omit ``read_ollama_models`` to skip Ollama residency wait.
    """
    start = clock_fn()
    polls = 0
    last_temp: Optional[float] = None
    last_models: tuple[str, ...] = ()

    while True:
        polls += 1
        temp_ok = True
        if read_temp_c is not None:
            last_temp = read_temp_c()
            temp_ok = last_temp is not None and last_temp < max_temp_c

        ollama_ok = True
        if read_ollama_models is not None:
            last_models = tuple(str(m) for m in read_ollama_models())
            ollama_ok = len(last_models) == 0

        elapsed = max(0.0, clock_fn() - start)
        if temp_ok and ollama_ok:
            return BatchPreflightResult(
                ok=True,
                elapsed_s=elapsed,
                polls=polls,
                max_temp_c=max_temp_c,
                last_temp_c=last_temp,
                last_models=last_models,
                reason="preflight_ready",
            )

        if elapsed >= timeout_s:
            reasons: list[str] = []
            if not temp_ok:
                reasons.append(f"temp={last_temp}C (need <{max_temp_c}C)")
            if not ollama_ok:
                reasons.append(f"ollama_resident={list(last_models)}")
            return BatchPreflightResult(
                ok=False,
                elapsed_s=elapsed,
                polls=polls,
                max_temp_c=max_temp_c,
                last_temp_c=last_temp,
                last_models=last_models,
                reason="timeout: " + "; ".join(reasons),
            )

        remaining = timeout_s - elapsed
        sleep_fn(min(poll_interval_s, max(0.0, remaining)))


def _probe_nvidia_temp_c() -> Optional[float]:
    proc = subprocess.run(
        ["nvidia-smi", "--query-gpu=temperature.gpu", "--format=csv,noheader,nounits"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return None
    for line in proc.stdout.splitlines():
        line = line.strip()
        if line:
            try:
                return float(line)
            except ValueError:
                return None
    return None


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python3 -m freetalon.screening.launch_guards",
        description="Launch guards for FreeTalon train drivers, holdout sequencers, and batch wrappers.",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_sync = sub.add_parser("sync-clone", help="Fetch and hard-reset a train clone to origin/<branch>.")
    p_sync.add_argument("--repo", required=True, help="Path to the train-clone git repository.")
    p_sync.add_argument("--branch", required=True, help="Branch name to sync.")
    p_sync.add_argument("--remote", default="origin", help="Remote name (default: origin).")
    p_sync.add_argument("--json", action="store_true", dest="as_json")

    p_seq = sub.add_parser("check-sequencer", help="Assert non-root launch and writable artifact paths.")
    p_seq.add_argument("--expected-user", default="seeker", help="Expected username (empty string disables).")
    p_seq.add_argument("--path", action="append", default=[], help="Artifact file or directory to check.")
    p_seq.add_argument("--no-children", action="store_true", help="Do not inspect immediate directory children.")
    p_seq.add_argument("--json", action="store_true", dest="as_json")

    p_wait = sub.add_parser("wait-batch", help="Wait for GPU cooldown and empty Ollama /api/ps.")
    p_wait.add_argument("--max-temp-c", type=float, default=DEFAULT_COOLDOWN_MAX_C)
    p_wait.add_argument("--ollama-base", default=os.environ.get("FREETALON_OLLAMA_BASE", ""))
    p_wait.add_argument("--skip-temp", action="store_true")
    p_wait.add_argument("--timeout-s", type=float, default=DEFAULT_WAIT_TIMEOUT_S)
    p_wait.add_argument("--poll-s", type=float, default=DEFAULT_POLL_INTERVAL_S)
    p_wait.add_argument("--json", action="store_true", dest="as_json")

    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.cmd == "sync-clone":
        try:
            res = sync_train_clone(args.repo, args.branch, remote=args.remote)
        except LaunchGuardError as exc:
            if args.as_json:
                print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
            else:
                print(f"ERROR: {exc}", file=sys.stderr)
            return 1
        if args.as_json:
            print(json.dumps(res.to_dict(), indent=2))
        else:
            print(res.detail)
        return 0 if res.ok else 1

    if args.cmd == "check-sequencer":
        expected = args.expected_user or None
        res = check_sequencer_launch_discipline(
            args.path,
            expected_user=expected,
            check_children=not args.no_children,
        )
        if args.as_json:
            print(json.dumps(res.to_dict(), indent=2))
        else:
            if res.ok:
                print(f"OK: user={res.user} uid={res.uid} checked={len(res.checked_paths)}")
            else:
                for v in res.violations:
                    print(f"FAIL [{v.code}] {v.path}: {v.detail}", file=sys.stderr)
        return 0 if res.ok else 1

    if args.cmd == "wait-batch":
        temp_fn = None if args.skip_temp else _probe_nvidia_temp_c
        ollama_fn = (
            (lambda: fetch_ollama_resident_models(args.ollama_base))
            if args.ollama_base
            else None
        )
        res = wait_for_batch_preflight(
            read_temp_c=temp_fn,
            read_ollama_models=ollama_fn,
            max_temp_c=args.max_temp_c,
            timeout_s=args.timeout_s,
            poll_interval_s=args.poll_s,
        )
        if args.as_json:
            print(json.dumps(res.to_dict(), indent=2))
        else:
            print(f"{'OK' if res.ok else 'FAIL'}: {res.reason} (polls={res.polls}, elapsed={res.elapsed_s:.1f}s)")
        return 0 if res.ok else 1

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
