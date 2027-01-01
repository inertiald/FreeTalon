#!/usr/bin/env python3
"""Pre-gate disk/inode headroom preflight, safe stale-artifact pruner,
and ENOSPC infra-vs-code gate-log classifier.

Pure Python stdlib (no third-party dependencies). Designed for solo and
batch merge-train launchers to prevent ENOSPC clean-room aborts and avoid
false halve-bisection on disk-full infrastructure failures.
"""

from __future__ import annotations

import argparse
import dataclasses
import fnmatch
import json
import os
import re
import shutil
import sys
import time
from pathlib import Path
from typing import Callable, Iterable, Sequence

GIB = 1024 ** 3

DEFAULT_MIN_FREE_GIB = 10.0
DEFAULT_MIN_FREE_INODES = 50_000
DEFAULT_MAX_USED_PCT = 92.0
DEFAULT_MAX_AGE_HOURS = 24.0
DEFAULT_KEEP_NEWEST = 2

SAFE_PRUNE_PATTERNS: tuple[str, ...] = (
    "*-clone",
    "*-clone-*",
    "cleanroom-*",
    "suite-gate-*",
    "freetalon-test-*",
    "pr*-staging*",
    "batch-*-clone*",
)

LOCK_FILENAMES: tuple[str, ...] = (
    ".lock",
    "pid",
    ".pid",
    "active.pid",
    "gate.pid",
)

ENOSPC_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"no space left on device", re.IGNORECASE),
    re.compile(r"\bENOSPC\b"),
    re.compile(r"\[Errno\s+28\]", re.IGNORECASE),
    re.compile(r"database or disk is full", re.IGNORECASE),
    re.compile(r"disk quota exceeded", re.IGNORECASE),
    re.compile(r"cannot create temp file.*no space", re.IGNORECASE),
    re.compile(r"write error:\s*no space", re.IGNORECASE),
)

TRANSIENT_INFRA_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"connection reset by peer", re.IGNORECASE),
    re.compile(r"temporary failure in name resolution", re.IGNORECASE),
    re.compile(r"node unreachable", re.IGNORECASE),
    re.compile(r"ssh:\s+connect to host.*timed out", re.IGNORECASE),
    re.compile(r"kex_exchange_identification", re.IGNORECASE),
)

CODE_FAILURE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^(?:FAIL|ERROR):\s+test_", re.MULTILINE),
    re.compile(r"\bAssertionError\b"),
    re.compile(r"\bFAILED\s+\((?:failures|errors)=\d+", re.IGNORECASE),
    re.compile(r"\bSyntaxError\b"),
    re.compile(r"\bImportError\b"),
    re.compile(r"\bModuleNotFoundError\b"),
)


@dataclasses.dataclass(frozen=True)
class PathHeadroom:
    path: str
    resolved_path: str
    exists: bool
    free_bytes: int
    total_bytes: int
    free_gib: float
    total_gib: float
    used_pct: float
    free_inodes: int
    total_inodes: int
    ok: bool
    reasons: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        return dataclasses.asdict(self)


@dataclasses.dataclass(frozen=True)
class HeadroomReport:
    ok: bool
    min_free_gib: float
    min_free_inodes: int
    max_used_pct: float
    checks: tuple[PathHeadroom, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "min_free_gib": self.min_free_gib,
            "min_free_inodes": self.min_free_inodes,
            "max_used_pct": self.max_used_pct,
            "checks": [c.to_dict() for c in self.checks],
        }


@dataclasses.dataclass(frozen=True)
class PruneCandidate:
    root: str
    path: str
    name: str
    age_hours: float
    size_bytes: int
    prunable: bool
    skip_reason: str | None = None

    def to_dict(self) -> dict[str, object]:
        return dataclasses.asdict(self)


@dataclasses.dataclass(frozen=True)
class PruneReport:
    apply: bool
    candidates: tuple[PruneCandidate, ...]
    deleted_paths: tuple[str, ...]
    reclaimed_bytes: int
    skipped_count: int

    def to_dict(self) -> dict[str, object]:
        return {
            "apply": self.apply,
            "candidates": [c.to_dict() for c in self.candidates],
            "deleted_paths": list(self.deleted_paths),
            "reclaimed_bytes": self.reclaimed_bytes,
            "reclaimed_gib": round(self.reclaimed_bytes / GIB, 4),
            "skipped_count": self.skipped_count,
        }


@dataclasses.dataclass(frozen=True)
class GateFailureClassification:
    category: str  # PASS | INFRA_ENOSPC | INFRA_TRANSIENT | CODE_REGRESSION
    should_bisect: bool
    recommended_action: str
    exit_code: int
    matched_signatures: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        return dataclasses.asdict(self)


def _nearest_existing_parent(path: Path) -> Path:
    cur = path
    while not cur.exists() and cur.parent != cur:
        cur = cur.parent
    return cur


def check_path_headroom(
    path: str | os.PathLike[str],
    *,
    min_free_gib: float = DEFAULT_MIN_FREE_GIB,
    min_free_inodes: int = DEFAULT_MIN_FREE_INODES,
    max_used_pct: float = DEFAULT_MAX_USED_PCT,
    statvfs_fn: Callable[[str], os.statvfs_result] = os.statvfs,
) -> PathHeadroom:
    raw = Path(path)
    exists = raw.exists()
    target = _nearest_existing_parent(raw).resolve()
    st = statvfs_fn(str(target))

    block_size = st.f_frsize or st.f_bsize or 4096
    free_bytes = int(st.f_bavail) * int(block_size)
    total_bytes = int(st.f_blocks) * int(block_size)
    free_gib = round(free_bytes / GIB, 3)
    total_gib = round(total_bytes / GIB, 3)
    used_pct = round(
        ((total_bytes - free_bytes) / total_bytes) * 100.0 if total_bytes > 0 else 0.0,
        2,
    )
    free_inodes = int(st.f_favail)
    total_inodes = int(st.f_files)

    reasons: list[str] = []
    if free_gib < min_free_gib:
        reasons.append(f"free_gib={free_gib:.3f} < floor={min_free_gib:.3f}")
    if total_inodes > 0 and free_inodes < min_free_inodes:
        reasons.append(f"free_inodes={free_inodes} < floor={min_free_inodes}")
    if total_bytes > 0 and used_pct > max_used_pct:
        reasons.append(f"used_pct={used_pct:.2f}% > max={max_used_pct:.2f}%")

    return PathHeadroom(
        path=str(raw),
        resolved_path=str(target),
        exists=exists,
        free_bytes=free_bytes,
        total_bytes=total_bytes,
        free_gib=free_gib,
        total_gib=total_gib,
        used_pct=used_pct,
        free_inodes=free_inodes,
        total_inodes=total_inodes,
        ok=len(reasons) == 0,
        reasons=tuple(reasons),
    )


def check_gate_headroom(
    paths: Sequence[str | os.PathLike[str]],
    *,
    min_free_gib: float = DEFAULT_MIN_FREE_GIB,
    min_free_inodes: int = DEFAULT_MIN_FREE_INODES,
    max_used_pct: float = DEFAULT_MAX_USED_PCT,
    statvfs_fn: Callable[[str], os.statvfs_result] = os.statvfs,
) -> HeadroomReport:
    if not paths:
        paths = (".", "/tmp")
    checks: list[PathHeadroom] = []
    seen: set[str] = set()
    for p in paths:
        key = str(Path(p))
        if key in seen:
            continue
        seen.add(key)
        checks.append(
            check_path_headroom(
                p,
                min_free_gib=min_free_gib,
                min_free_inodes=min_free_inodes,
                max_used_pct=max_used_pct,
                statvfs_fn=statvfs_fn,
            )
        )
    return HeadroomReport(
        ok=all(c.ok for c in checks),
        min_free_gib=min_free_gib,
        min_free_inodes=min_free_inodes,
        max_used_pct=max_used_pct,
        checks=tuple(checks),
    )


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _has_active_lock(
    directory: Path,
    *,
    pid_alive_fn: Callable[[int], bool] = _pid_is_alive,
) -> str | None:
    for name in LOCK_FILENAMES:
        lock_file = directory / name
        if not lock_file.is_file():
            continue
        try:
            text = lock_file.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            return f"unreadable_lock:{name}"
        if not text:
            return f"lock_present:{name}"
        first_token = text.splitlines()[0].strip().split()[0]
        if first_token.isdigit():
            pid = int(first_token)
            if pid_alive_fn(pid):
                return f"active_pid:{pid}({name})"
        else:
            return f"lock_present:{name}"
    return None


def _dir_size_bytes(directory: Path) -> int:
    total = 0
    for root, _dirs, files in os.walk(directory, followlinks=False):
        for fname in files:
            fpath = Path(root) / fname
            try:
                if not fpath.is_symlink():
                    total += fpath.stat().st_size
            except OSError:
                continue
    return total


def _matches_any_pattern(name: str, patterns: Sequence[str]) -> bool:
    return any(fnmatch.fnmatch(name, pat) for pat in patterns)


def find_prunable_artifacts(
    roots: Sequence[str | os.PathLike[str]],
    *,
    max_age_hours: float = DEFAULT_MAX_AGE_HOURS,
    keep_newest: int = DEFAULT_KEEP_NEWEST,
    patterns: Sequence[str] = SAFE_PRUNE_PATTERNS,
    protected_names: Iterable[str] = (),
    now: float | None = None,
    pid_alive_fn: Callable[[int], bool] = _pid_is_alive,
) -> tuple[PruneCandidate, ...]:
    current_ts = time.time() if now is None else now
    protected = set(protected_names)
    all_candidates: list[PruneCandidate] = []

    for root_raw in roots:
        root = Path(root_raw).resolve()
        if not root.is_dir():
            continue
        matched_entries: list[tuple[float, Path]] = []
        try:
            entries = list(root.iterdir())
        except OSError:
            continue

        for entry in entries:
            if not _matches_any_pattern(entry.name, patterns):
                continue
            if entry.is_symlink():
                all_candidates.append(
                    PruneCandidate(
                        root=str(root),
                        path=str(entry),
                        name=entry.name,
                        age_hours=0.0,
                        size_bytes=0,
                        prunable=False,
                        skip_reason="symlink_skipped",
                    )
                )
                continue
            if not entry.is_dir():
                continue
            try:
                mtime = entry.stat().st_mtime
            except OSError:
                continue
            matched_entries.append((mtime, entry))

        # Sort newest first so keep_newest always protects the most recent N dirs.
        matched_entries.sort(key=lambda item: item[0], reverse=True)

        for idx, (mtime, entry) in enumerate(matched_entries):
            age_hours = round(max(0.0, (current_ts - mtime) / 3600.0), 3)
            size_bytes = _dir_size_bytes(entry)
            skip_reason: str | None = None

            if entry.name in protected:
                skip_reason = "protected_name"
            elif idx < keep_newest:
                skip_reason = f"within_keep_newest({keep_newest})"
            elif age_hours < max_age_hours:
                skip_reason = f"newer_than_max_age({age_hours:.2f}h<{max_age_hours:.2f}h)"
            else:
                lock_reason = _has_active_lock(entry, pid_alive_fn=pid_alive_fn)
                if lock_reason is not None:
                    skip_reason = lock_reason

            all_candidates.append(
                PruneCandidate(
                    root=str(root),
                    path=str(entry),
                    name=entry.name,
                    age_hours=age_hours,
                    size_bytes=size_bytes,
                    prunable=skip_reason is None,
                    skip_reason=skip_reason,
                )
            )

    return tuple(all_candidates)


def prune_artifacts(
    candidates: Sequence[PruneCandidate],
    *,
    apply: bool = False,
) -> PruneReport:
    deleted: list[str] = []
    reclaimed = 0
    skipped = 0

    for cand in candidates:
        if not cand.prunable:
            skipped += 1
            continue
        target = Path(cand.path)
        root = Path(cand.root).resolve()
        # Defense-in-depth: never delete symlinks or paths outside their declared root.
        if target.is_symlink():
            skipped += 1
            continue
        try:
            resolved = target.resolve()
            resolved.relative_to(root)
        except (OSError, ValueError):
            skipped += 1
            continue
        if resolved == root:
            skipped += 1
            continue

        if apply:
            if resolved.is_dir():
                shutil.rmtree(resolved)
                deleted.append(str(resolved))
                reclaimed += cand.size_bytes
        else:
            reclaimed += cand.size_bytes

    return PruneReport(
        apply=apply,
        candidates=tuple(candidates),
        deleted_paths=tuple(deleted),
        reclaimed_bytes=reclaimed,
        skipped_count=skipped,
    )


def classify_gate_failure(
    log_text: str,
    *,
    exit_code: int = 1,
) -> GateFailureClassification:
    enospc_hits = [p.pattern for p in ENOSPC_PATTERNS if p.search(log_text)]
    if enospc_hits:
        return GateFailureClassification(
            category="INFRA_ENOSPC",
            should_bisect=False,
            recommended_action="prune_and_retry_gate",
            exit_code=exit_code,
            matched_signatures=tuple(enospc_hits),
        )

    transient_hits = [p.pattern for p in TRANSIENT_INFRA_PATTERNS if p.search(log_text)]
    if transient_hits and exit_code != 0:
        return GateFailureClassification(
            category="INFRA_TRANSIENT",
            should_bisect=False,
            recommended_action="verify_fleet_and_retry_gate",
            exit_code=exit_code,
            matched_signatures=tuple(transient_hits),
        )

    code_hits = [p.pattern for p in CODE_FAILURE_PATTERNS if p.search(log_text)]
    if exit_code == 0 and not code_hits:
        return GateFailureClassification(
            category="PASS",
            should_bisect=False,
            recommended_action="proceed_to_land",
            exit_code=0,
            matched_signatures=(),
        )

    return GateFailureClassification(
        category="CODE_REGRESSION",
        should_bisect=True,
        recommended_action="run_halve_bisect",
        exit_code=exit_code,
        matched_signatures=tuple(code_hits),
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Gate disk-headroom preflight, safe artifact pruner, and ENOSPC log classifier."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_check = sub.add_parser("check", help="Check free disk space and inodes on target paths.")
    p_check.add_argument("paths", nargs="*", default=[".", "/tmp"])
    p_check.add_argument("--min-free-gib", type=float, default=DEFAULT_MIN_FREE_GIB)
    p_check.add_argument("--min-free-inodes", type=int, default=DEFAULT_MIN_FREE_INODES)
    p_check.add_argument("--max-used-pct", type=float, default=DEFAULT_MAX_USED_PCT)
    p_check.add_argument("--json", action="store_true")

    p_prune = sub.add_parser("prune", help="Find or prune stale gate/cleanroom staging directories.")
    p_prune.add_argument("--root", action="append", required=True, help="Root directory to scan (repeatable).")
    p_prune.add_argument("--max-age-hours", type=float, default=DEFAULT_MAX_AGE_HOURS)
    p_prune.add_argument("--keep-newest", type=int, default=DEFAULT_KEEP_NEWEST)
    p_prune.add_argument("--protect", action="append", default=[], help="Directory name to never prune.")
    p_prune.add_argument("--apply", action="store_true", help="Actually delete prunable directories (default dry-run).")
    p_prune.add_argument("--json", action="store_true")

    p_cls = sub.add_parser("classify-log", help="Classify a gate log as PASS, INFRA_ENOSPC, INFRA_TRANSIENT, or CODE_REGRESSION.")
    p_cls.add_argument("--log", default="-", help="Path to gate log file, or '-' for stdin.")
    p_cls.add_argument("--exit-code", type=int, default=1)
    p_cls.add_argument("--json", action="store_true")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)

    if args.command == "check":
        report = check_gate_headroom(
            args.paths,
            min_free_gib=args.min_free_gib,
            min_free_inodes=args.min_free_inodes,
            max_used_pct=args.max_used_pct,
        )
        if args.json:
            print(json.dumps(report.to_dict(), indent=2))
        else:
            status = "PASS" if report.ok else "FAIL"
            print(f"HEADROOM {status}")
            for c in report.checks:
                detail = "; ".join(c.reasons) if c.reasons else "ok"
                print(
                    f"  {c.path}: free={c.free_gib:.2f}/{c.total_gib:.2f} GiB "
                    f"({c.used_pct:.1f}% used), inodes={c.free_inodes} -> {detail}"
                )
        return 0 if report.ok else 2

    if args.command == "prune":
        cands = find_prunable_artifacts(
            args.root,
            max_age_hours=args.max_age_hours,
            keep_newest=args.keep_newest,
            protected_names=args.protect,
        )
        report = prune_artifacts(cands, apply=args.apply)
        if args.json:
            print(json.dumps(report.to_dict(), indent=2))
        else:
            mode = "APPLIED" if report.apply else "DRY-RUN"
            print(
                f"PRUNE {mode}: candidates={len(report.candidates)} "
                f"deleted={len(report.deleted_paths)} skipped={report.skipped_count} "
                f"reclaimed={report.reclaimed_bytes}B"
            )
        return 0

    if args.command == "classify-log":
        if args.log == "-":
            log_text = sys.stdin.read()
        else:
            log_text = Path(args.log).read_text(encoding="utf-8", errors="replace")
        res = classify_gate_failure(log_text, exit_code=args.exit_code)
        if args.json:
            print(json.dumps(res.to_dict(), indent=2))
        else:
            print(
                f"CLASSIFICATION={res.category} should_bisect={res.should_bisect} "
                f"action={res.recommended_action}"
            )
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
