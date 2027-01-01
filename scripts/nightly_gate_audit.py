#!/usr/bin/env python3
"""Nightly safety-net gate auditor (timing diff, order/leak audit, worktree check).

Pure Python stdlib (no third-party dependencies). Implements the nightly gate
additions agreed in SYNC #46 Q4:
1. Per-class timing regression diff consuming PR #70 --timing-json shard outputs.
2. Order-independence & ResourceWarning leak audit across unittest modules.
3. Post-gate git worktree cleanliness verification.
"""

from __future__ import annotations

import argparse
import json
import random
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Sequence


@dataclass(frozen=True)
class TimingRegression:
    """One test class whose duration regressed beyond both thresholds."""

    test_class: str
    baseline_s: float
    current_s: float
    delta_s: float
    pct_change: float

    def to_dict(self) -> dict:
        return {
            "test_class": self.test_class,
            "baseline_s": round(self.baseline_s, 4),
            "current_s": round(self.current_s, 4),
            "delta_s": round(self.delta_s, 4),
            "pct_change": round(self.pct_change, 4),
        }


@dataclass(frozen=True)
class TimingDiffReport:
    """Comparison of merged per-class timings against a baseline."""

    ok: bool
    baseline_total_s: float
    current_total_s: float
    delta_total_s: float
    regressions: tuple[TimingRegression, ...]
    new_slow_classes: tuple[dict, ...]

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "baseline_total_s": round(self.baseline_total_s, 4),
            "current_total_s": round(self.current_total_s, 4),
            "delta_total_s": round(self.delta_total_s, 4),
            "regressions": [r.to_dict() for r in self.regressions],
            "new_slow_classes": list(self.new_slow_classes),
        }


@dataclass(frozen=True)
class OrderRunResult:
    """Outcome of executing unittest modules in one deterministic order."""

    label: str
    modules: tuple[str, ...]
    returncode: int
    ok: bool
    stderr_tail: str

    def to_dict(self) -> dict:
        return {
            "label": self.label,
            "modules": list(self.modules),
            "returncode": self.returncode,
            "ok": self.ok,
            "stderr_tail": self.stderr_tail,
        }


@dataclass(frozen=True)
class OrderAuditReport:
    """Combined outcome of forward + seeded-shuffled unittest executions."""

    ok: bool
    seed: int
    resource_warnings_as_errors: bool
    runs: tuple[OrderRunResult, ...]

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "seed": self.seed,
            "resource_warnings_as_errors": self.resource_warnings_as_errors,
            "runs": [r.to_dict() for r in self.runs],
        }


@dataclass(frozen=True)
class WorktreeCheckReport:
    """Post-gate git worktree cleanliness status."""

    ok: bool
    repo_root: str
    dirty_entries: tuple[str, ...]

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "repo_root": self.repo_root,
            "dirty_entries": list(self.dirty_entries),
        }


def _extract_timing_map(payload: object) -> dict[str, float]:
    """Normalize supported timing JSON shapes into ``{class_name: seconds}``."""
    out: dict[str, float] = {}
    if isinstance(payload, dict):
        for key in ("class_timings", "classes"):
            sub = payload.get(key)
            if isinstance(sub, dict):
                for name, sec in sub.items():
                    out[str(name)] = float(sec)
                return out
        timings = payload.get("timings")
        if isinstance(timings, list):
            for entry in timings:
                if isinstance(entry, dict):
                    name = entry.get("class") or entry.get("test_class") or entry.get("name")
                    sec = entry.get("seconds", entry.get("duration_s", entry.get("elapsed_s")))
                    if name is not None and sec is not None:
                        out[str(name)] = float(sec)
            return out
        if all(isinstance(v, (int, float)) for v in payload.values()):
            return {str(k): float(v) for k, v in payload.items()}
    return out


def load_timing_shards(paths: Sequence[Path]) -> dict[str, float]:
    """Merge per-class timing maps across one or more shard JSON files."""
    merged: dict[str, float] = {}
    for path in paths:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        for name, sec in _extract_timing_map(data).items():
            merged[name] = merged.get(name, 0.0) + float(sec)
    return merged


def diff_timings(
    baseline: Mapping[str, float],
    current: Mapping[str, float],
    *,
    pct_threshold: float = 0.25,
    min_delta_s: float = 1.0,
    new_slow_threshold_s: float | None = None,
) -> TimingDiffReport:
    """Detect per-class timing regressions and newly introduced slow classes."""
    slow_bar = new_slow_threshold_s if new_slow_threshold_s is not None else min_delta_s * 5.0
    regressions: list[TimingRegression] = []
    new_slow: list[dict] = []

    for name in sorted(current):
        cur = float(current[name])
        if name not in baseline:
            if cur >= slow_bar:
                new_slow.append({"test_class": name, "current_s": round(cur, 4)})
            continue
        base = float(baseline[name])
        delta = cur - base
        pct = delta / max(base, 1e-9)
        if delta >= min_delta_s and pct >= pct_threshold:
            regressions.append(
                TimingRegression(
                    test_class=name,
                    baseline_s=base,
                    current_s=cur,
                    delta_s=delta,
                    pct_change=pct,
                )
            )

    base_total = sum(float(v) for v in baseline.values())
    cur_total = sum(float(v) for v in current.values())
    regressions.sort(key=lambda r: (-r.delta_s, r.test_class))
    return TimingDiffReport(
        ok=(len(regressions) == 0 and len(new_slow) == 0),
        baseline_total_s=base_total,
        current_total_s=cur_total,
        delta_total_s=cur_total - base_total,
        regressions=tuple(regressions),
        new_slow_classes=tuple(new_slow),
    )


def _run_unittest_order(
    label: str,
    modules: Sequence[str],
    *,
    python_exe: str,
    cwd: Path | None,
    resource_warnings_as_errors: bool,
    timeout_s: float,
) -> OrderRunResult:
    cmd = [python_exe]
    if resource_warnings_as_errors:
        cmd.extend(["-W", "error::ResourceWarning"])
    cmd.extend(["-m", "unittest", *modules])
    proc = subprocess.run(
        cmd,
        cwd=str(cwd) if cwd is not None else None,
        capture_output=True,
        text=True,
        timeout=timeout_s,
    )
    combined_err = proc.stderr or ""
    has_resource_warning = resource_warnings_as_errors and ("ResourceWarning" in combined_err)
    tail_lines = (combined_err or proc.stdout or "").splitlines()[-15:]
    return OrderRunResult(
        label=label,
        modules=tuple(modules),
        returncode=proc.returncode,
        ok=(proc.returncode == 0 and not has_resource_warning),
        stderr_tail="\n".join(tail_lines),
    )


def run_order_independence_audit(
    modules: Sequence[str],
    *,
    seed: int = 1,
    python_exe: str = sys.executable,
    cwd: Path | None = None,
    resource_warnings_as_errors: bool = True,
    timeout_s: float = 300.0,
) -> OrderAuditReport:
    """Run ``modules`` in forward order and deterministic reversed/shuffled order."""
    forward = tuple(modules)
    if not forward:
        raise ValueError("modules must be non-empty")

    shuffled_list = list(forward)
    if len(shuffled_list) == 2:
        shuffled_list.reverse()
    elif len(shuffled_list) > 2:
        rng = random.Random(seed)
        rng.shuffle(shuffled_list)
        if tuple(shuffled_list) == forward:
            shuffled_list.reverse()
    shuffled = tuple(shuffled_list)

    r_fwd = _run_unittest_order(
        "forward",
        forward,
        python_exe=python_exe,
        cwd=cwd,
        resource_warnings_as_errors=resource_warnings_as_errors,
        timeout_s=timeout_s,
    )
    r_shuf = _run_unittest_order(
        f"shuffled(seed={seed})",
        shuffled,
        python_exe=python_exe,
        cwd=cwd,
        resource_warnings_as_errors=resource_warnings_as_errors,
        timeout_s=timeout_s,
    )
    runs = (r_fwd, r_shuf)
    return OrderAuditReport(
        ok=all(r.ok for r in runs),
        seed=seed,
        resource_warnings_as_errors=resource_warnings_as_errors,
        runs=runs,
    )


def check_worktree_clean(repo_root: Path) -> WorktreeCheckReport:
    """Verify ``git status --porcelain`` is empty in ``repo_root``."""
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "status", "--porcelain"],
        capture_output=True,
        text=True,
        check=True,
    )
    dirty = tuple(line for line in proc.stdout.splitlines() if line.strip())
    return WorktreeCheckReport(
        ok=(len(dirty) == 0),
        repo_root=str(repo_root),
        dirty_entries=dirty,
    )


def _cmd_timing_diff(args: argparse.Namespace) -> int:
    baseline = load_timing_shards([Path(args.baseline)])
    current = load_timing_shards([Path(p) for p in args.current])
    report = diff_timings(
        baseline,
        current,
        pct_threshold=args.pct_threshold,
        min_delta_s=args.min_delta_s,
    )
    if args.json:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        status = "PASS" if report.ok else "FAIL"
        print(
            f"timing-diff {status}: total {report.baseline_total_s:.2f}s -> "
            f"{report.current_total_s:.2f}s ({report.delta_total_s:+.2f}s), "
            f"regressions={len(report.regressions)}, new_slow={len(report.new_slow_classes)}"
        )
    return 0 if report.ok else 1


def _cmd_order_audit(args: argparse.Namespace) -> int:
    report = run_order_independence_audit(
        args.modules,
        seed=args.seed,
        cwd=Path(args.cwd) if args.cwd else None,
        resource_warnings_as_errors=not args.allow_resource_warnings,
    )
    if args.json:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        status = "PASS" if report.ok else "FAIL"
        print(f"order-audit {status} (seed={report.seed})")
    return 0 if report.ok else 1


def _cmd_worktree_check(args: argparse.Namespace) -> int:
    report = check_worktree_clean(Path(args.repo))
    if args.json:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        status = "CLEAN" if report.ok else f"DIRTY ({len(report.dirty_entries)} entries)"
        print(f"worktree-check: {status}")
    return 0 if report.ok else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Nightly safety-net gate auditor (timing diff, order/leak audit, worktree check)."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_td = sub.add_parser("timing-diff", help="Diff current shard timings against baseline.")
    p_td.add_argument("--baseline", required=True, help="Baseline timing JSON file.")
    p_td.add_argument("--current", nargs="+", required=True, help="One or more current shard JSONs.")
    p_td.add_argument("--pct-threshold", type=float, default=0.25)
    p_td.add_argument("--min-delta-s", type=float, default=1.0)
    p_td.add_argument("--json", action="store_true")
    p_td.set_defaults(func=_cmd_timing_diff)

    p_oa = sub.add_parser("order-audit", help="Run unittest modules in forward + shuffled order.")
    p_oa.add_argument("--modules", nargs="+", required=True, help="Dotted unittest module names.")
    p_oa.add_argument("--seed", type=int, default=1)
    p_oa.add_argument("--cwd", default=None)
    p_oa.add_argument("--allow-resource-warnings", action="store_true")
    p_oa.add_argument("--json", action="store_true")
    p_oa.set_defaults(func=_cmd_order_audit)

    p_wt = sub.add_parser("worktree-check", help="Verify git worktree is clean after a gate run.")
    p_wt.add_argument("--repo", default=".")
    p_wt.add_argument("--json", action="store_true")
    p_wt.set_defaults(func=_cmd_worktree_check)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
