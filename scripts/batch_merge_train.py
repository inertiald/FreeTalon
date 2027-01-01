#!/usr/bin/env python3
"""Batch merge-train planner and deterministic halve-bisect engine.

Pure Python stdlib (no third-party dependencies). Implements:
- 3-class solo-gate classification (SYNC #46 Q3)
- Disjoint-file batch packing with overlap deferral (SYNC #46 Q2)
- Deterministic halve-bisect isolation on red batches (SYNC #43 / #46)
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Sequence


_CORE_ENGINE_PREFIXES = (
    "freetalon/orchestrator/planning/",
    "freetalon/orchestrator/judging/",
    "freetalon/orchestrator/looping/",
)
_CORE_ENGINE_FILES = frozenset(
    {
        "freetalon/orchestrator/tool_loop.py",
        "freetalon/orchestrator/executor.py",
        "freetalon/orchestrator/planner.py",
        "freetalon/orchestrator/judge.py",
        "freetalon/orchestrator/loop.py",
    }
)
_GATE_TRAIN_PREFIXES = (
    ".github/workflows/",
    "tools/cleanroom-",
    "tools/merge-finisher",
)
_GATE_TRAIN_FILES = frozenset(
    {
        "scripts/run_ci_test_shard.py",
        "scripts/batch_merge_train.py",
        "scripts/nightly_gate_audit.py",
        "scripts/train_launcher_common.sh",
        "scripts/clean_install_gate.py",
        "scripts/survival_proof_gate.py",
    }
)
_HARDWARE_THERMAL_PREFIXES = ("freetalon/screening/",)
_HARDWARE_THERMAL_FILES = frozenset(
    {
        "scripts/screening_thermal.sh",
        "scripts/screening_driver_common.sh",
    }
)


@dataclass(frozen=True)
class PrEntry:
    """Metadata for one accepted PR waiting in the merge queue."""

    number: int
    branch: str
    files: tuple[str, ...]
    title: str = ""

    @classmethod
    def from_dict(cls, raw: dict) -> "PrEntry":
        files = tuple(sorted({_norm_path(p) for p in raw.get("files", ())}))
        return cls(
            number=int(raw["number"]),
            branch=str(raw.get("branch", "")),
            files=files,
            title=str(raw.get("title", "")),
        )


@dataclass(frozen=True)
class PlannedBatch:
    """One scheduled train unit: either a solo-gated PR or a disjoint batch."""

    index: int
    kind: str  # "solo" or "batch"
    prs: tuple[PrEntry, ...]
    solo_reasons: tuple[str, ...] = ()

    def to_dict(self) -> dict:
        return {
            "index": self.index,
            "kind": self.kind,
            "pr_numbers": [p.number for p in self.prs],
            "branches": [p.branch for p in self.prs],
            "file_count": sum(len(p.files) for p in self.prs),
            "solo_reasons": list(self.solo_reasons),
        }


@dataclass(frozen=True)
class BisectStep:
    """Record of one gate evaluation during halve-bisect."""

    pr_numbers: tuple[int, ...]
    verdict: str  # "PASS" or "FAIL"

    def to_dict(self) -> dict:
        return {"pr_numbers": list(self.pr_numbers), "verdict": self.verdict}


@dataclass(frozen=True)
class BisectResult:
    """Outcome of running deterministic halve-bisect over a batch."""

    batch: tuple[int, ...]
    clean: tuple[int, ...]
    offenders: tuple[int, ...]
    steps: tuple[BisectStep, ...]

    def to_dict(self) -> dict:
        return {
            "batch": list(self.batch),
            "clean": list(self.clean),
            "offenders": list(self.offenders),
            "gate_runs": len(self.steps),
            "steps": [s.to_dict() for s in self.steps],
        }


def _norm_path(path: str) -> str:
    p = str(path).strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p


def classify_solo_gate_reasons(files: Sequence[str]) -> tuple[str, ...]:
    """Return sorted solo-gate class names triggered by ``files`` (empty if batchable)."""
    reasons: set[str] = set()
    for raw in files:
        p = _norm_path(raw)
        if p in _CORE_ENGINE_FILES or any(p.startswith(pfx) for pfx in _CORE_ENGINE_PREFIXES):
            reasons.add("CORE_EXECUTION_ENGINE")
        if p in _GATE_TRAIN_FILES or any(p.startswith(pfx) for pfx in _GATE_TRAIN_PREFIXES):
            reasons.add("GATE_AND_TRAIN_MACHINERY")
        if p in _HARDWARE_THERMAL_FILES or any(
            p.startswith(pfx) for pfx in _HARDWARE_THERMAL_PREFIXES
        ):
            reasons.add("LIVE_HARDWARE_THERMAL_DRIVER")
    return tuple(sorted(reasons))


def plan_batches(
    prs: Sequence[PrEntry],
    *,
    batch_size: int = 6,
) -> list[PlannedBatch]:
    """Partition queued PRs into solo-gated units and disjoint batches.

    - Any PR triggering the 3-class solo-gate rule becomes its own ``solo`` unit.
    - Remaining PRs are packed greedily in queue order into disjoint ``batch``
      units of up to ``batch_size`` PRs.
    - If a PR shares any touched file with a PR already in the open batch, it
      is deferred cleanly to the next batch so textual overlap never enters a
      single combined rebase.
    """
    if batch_size < 1:
        raise ValueError("batch_size must be >= 1")

    result: list[PlannedBatch] = []
    remaining: list[PrEntry] = []

    for pr in prs:
        reasons = classify_solo_gate_reasons(pr.files)
        if reasons:
            result.append(
                PlannedBatch(
                    index=len(result) + 1,
                    kind="solo",
                    prs=(pr,),
                    solo_reasons=reasons,
                )
            )
        else:
            remaining.append(pr)

    while remaining:
        current: list[PrEntry] = []
        used_files: set[str] = set()
        deferred: list[PrEntry] = []
        for pr in remaining:
            pr_files = set(pr.files)
            if len(current) < batch_size and not (used_files & pr_files):
                current.append(pr)
                used_files.update(pr_files)
            else:
                deferred.append(pr)
        result.append(
            PlannedBatch(
                index=len(result) + 1,
                kind="batch",
                prs=tuple(current),
            )
        )
        remaining = deferred

    return result


def split_batch(pr_numbers: Sequence[int]) -> tuple[tuple[int, ...], tuple[int, ...]]:
    """Split a non-empty sequence of PR numbers into deterministic left/right halves."""
    nums = tuple(int(x) for x in pr_numbers)
    if len(nums) < 2:
        return nums, ()
    mid = len(nums) // 2
    return nums[:mid], nums[mid:]


def run_halve_bisect(
    pr_numbers: Sequence[int],
    gate_fn: Callable[[tuple[int, ...]], bool],
    *,
    initial_failed: bool = False,
) -> BisectResult:
    """Isolate failing PR(s) in ``pr_numbers`` via deterministic halve-bisect.

    ``gate_fn(subset)`` returns ``True`` for PASS and ``False`` for FAIL.
    Set ``initial_failed=True`` when the full batch has already failed its
    combined gate so the root slice is not re-gated redundantly.
    """
    batch = tuple(int(x) for x in pr_numbers)
    if not batch:
        return BisectResult(batch=(), clean=(), offenders=(), steps=())

    steps: list[BisectStep] = []
    clean: list[int] = []
    offenders: list[int] = []

    def _probe(subset: tuple[int, ...], known_failed: bool = False) -> None:
        if not subset:
            return
        if known_failed:
            passed = False
        else:
            passed = bool(gate_fn(subset))
            steps.append(BisectStep(pr_numbers=subset, verdict="PASS" if passed else "FAIL"))
        if passed:
            clean.extend(subset)
            return
        if len(subset) == 1:
            offenders.append(subset[0])
            return
        left, right = split_batch(subset)
        _probe(left, known_failed=False)
        _probe(right, known_failed=False)

    _probe(batch, known_failed=initial_failed)
    return BisectResult(
        batch=batch,
        clean=tuple(clean),
        offenders=tuple(offenders),
        steps=tuple(steps),
    )


def _cmd_plan(args: argparse.Namespace) -> int:
    raw = json.loads(Path(args.input).read_text(encoding="utf-8"))
    entries = [PrEntry.from_dict(item) for item in raw]
    planned = plan_batches(entries, batch_size=args.batch_size)
    payload = {
        "batch_size": args.batch_size,
        "total_prs": len(entries),
        "total_units": len(planned),
        "solo_units": sum(1 for b in planned if b.kind == "solo"),
        "batch_units": sum(1 for b in planned if b.kind == "batch"),
        "units": [b.to_dict() for b in planned],
    }
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        for b in planned:
            nums = ",".join(f"#{p.number}" for p in b.prs)
            extra = f" reasons={','.join(b.solo_reasons)}" if b.solo_reasons else ""
            print(f"Unit {b.index:02d} [{b.kind}]: {nums}{extra}")
    return 0


def _cmd_bisect(args: argparse.Namespace) -> int:
    nums = tuple(int(tok.strip().lstrip("#")) for tok in args.batch.split(",") if tok.strip())
    verdict = args.verdict.upper()
    if verdict == "PASS":
        payload = {
            "batch": list(nums),
            "verdict": "PASS",
            "action": "LAND_BATCH",
            "clean": list(nums),
            "next_splits": [],
        }
    elif len(nums) <= 1:
        payload = {
            "batch": list(nums),
            "verdict": "FAIL",
            "action": "ISOLATED_OFFENDER",
            "offenders": list(nums),
            "next_splits": [],
        }
    else:
        left, right = split_batch(nums)
        payload = {
            "batch": list(nums),
            "verdict": "FAIL",
            "action": "HALVE_BISECT",
            "next_splits": [list(left), list(right)],
        }
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        print(f"Action: {payload['action']} | splits={payload['next_splits']}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Plan disjoint merge-train batches and compute halve-bisect splits."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_plan = sub.add_parser("plan", help="Partition queued PRs into solo and disjoint batches.")
    p_plan.add_argument("--input", required=True, help="JSON file containing list of PR dicts.")
    p_plan.add_argument("--batch-size", type=int, default=6, help="Max PRs per disjoint batch.")
    p_plan.add_argument("--json", action="store_true", help="Emit structured JSON output.")
    p_plan.set_defaults(func=_cmd_plan)

    p_bisect = sub.add_parser("bisect", help="Compute deterministic halve-bisect step.")
    p_bisect.add_argument("--batch", required=True, help="Comma-separated PR numbers.")
    p_bisect.add_argument("--verdict", choices=("PASS", "FAIL"), required=True)
    p_bisect.add_argument("--json", action="store_true", help="Emit structured JSON output.")
    p_bisect.set_defaults(func=_cmd_bisect)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
