"""Deterministic class-level LPT sharded unittest runner for FreeTalon CI.

Splits ``tests/test_*.py`` across N parallel GitHub Actions matrix shards
without external dependencies:

- Discovers all tests via ``unittest.TestLoader().discover()``.
- Groups test methods by ``(module_name, class_qualname)`` so ``setUpClass`` /
  ``tearDownClass`` execute once per class on a single shard.
- Assigns classes to shards using Longest Processing Time first (LPT) greedy
  bin-packing weighted by method count (with deterministic lexicographic
  tie-breaking). This automatically spreads large multi-class test files
  (such as ``test_orchestrator_llm.py`` and ``test_tool_loop.py``) across all
  shards rather than stranding them on one runner.
- Records per-class wall-clock durations and prints the slowest classes/modules
  to support suite-cost profiling.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import unittest
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Sequence


@dataclass(frozen=True)
class ClassBucket:
    """All discovered test cases belonging to a single TestCase class."""

    key: str
    module: str
    qualname: str
    tests: tuple[unittest.TestCase, ...]

    @property
    def count(self) -> int:
        return len(self.tests)


def _iter_test_cases(suite: unittest.TestSuite) -> Iterable[unittest.TestCase]:
    """Recursively flatten a unittest.TestSuite into individual TestCase items."""
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from _iter_test_cases(item)
        else:
            yield item


def discover_class_buckets(
    start_dir: str = "tests",
    pattern: str = "test_*.py",
    top_level_dir: str | None = None,
) -> list[ClassBucket]:
    """Discover tests and group them deterministically by (module, class)."""
    loader = unittest.TestLoader()
    suite = loader.discover(
        start_dir=start_dir,
        pattern=pattern,
        top_level_dir=top_level_dir,
    )
    grouped: dict[tuple[str, str], list[unittest.TestCase]] = defaultdict(list)
    for test in _iter_test_cases(suite):
        cls = test.__class__
        mod = getattr(cls, "__module__", "unknown")
        qname = getattr(cls, "__qualname__", cls.__name__)
        grouped[(mod, qname)].append(test)

    buckets: list[ClassBucket] = []
    for (mod, qname), tests in sorted(grouped.items()):
        # Sort methods deterministically by test id within each class.
        ordered = tuple(sorted(tests, key=lambda t: t.id()))
        buckets.append(
            ClassBucket(
                key=f"{mod}.{qname}",
                module=mod,
                qualname=qname,
                tests=ordered,
            )
        )
    return buckets


def assign_shards_lpt(
    buckets: Sequence[ClassBucket],
    shard_count: int,
) -> list[list[ClassBucket]]:
    """Partition class buckets across ``shard_count`` shards via LPT packing.

    Guarantees:
    - Deterministic across runs/platforms (sorted by ``(-count, key)``).
    - Every bucket appears in exactly one shard (100% coverage, zero overlap).
    - Within each shard, buckets are returned in sorted ``key`` order for
      readable, reproducible execution order.
    """
    if shard_count < 1:
        raise ValueError(f"shard_count must be >= 1, got {shard_count}")

    shards: list[list[ClassBucket]] = [[] for _ in range(shard_count)]
    loads = [0] * shard_count

    for bucket in sorted(buckets, key=lambda b: (-b.count, b.key)):
        # Pick the lightest shard; break ties by lowest shard index.
        target = min(range(shard_count), key=lambda idx: (loads[idx], idx))
        shards[target].append(bucket)
        loads[target] += bucket.count

    for shard in shards:
        shard.sort(key=lambda b: b.key)
    return shards


class _TimingTextTestResult(unittest.TextTestResult):
    """TextTestResult that tracks per-class wall-clock durations."""

    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)  # type: ignore[arg-type]
        self._test_starts: dict[str, float] = {}
        self.class_seconds: dict[str, float] = defaultdict(float)
        self.class_counts: dict[str, int] = defaultdict(int)

    def startTest(self, test: unittest.TestCase) -> None:
        self._test_starts[test.id()] = time.monotonic()
        super().startTest(test)

    def stopTest(self, test: unittest.TestCase) -> None:
        started = self._test_starts.pop(test.id(), None)
        if started is not None:
            elapsed = max(0.0, time.monotonic() - started)
            cls = test.__class__
            key = f"{getattr(cls, '__module__', 'unknown')}.{getattr(cls, '__qualname__', cls.__name__)}"
            self.class_seconds[key] += elapsed
            self.class_counts[key] += 1
        super().stopTest(test)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run a deterministic LPT-balanced shard of the unittest suite."
    )
    parser.add_argument(
        "--shard-index",
        type=int,
        required=True,
        help="0-based index of the shard to execute.",
    )
    parser.add_argument(
        "--shard-count",
        type=int,
        required=True,
        help="Total number of shards (>= 1).",
    )
    parser.add_argument(
        "--start-dir",
        default="tests",
        help="Directory passed to unittest discovery (default: tests).",
    )
    parser.add_argument(
        "--pattern",
        default="test_*.py",
        help="Filename pattern for unittest discovery (default: test_*.py).",
    )
    parser.add_argument(
        "--top-level-dir",
        default=None,
        help="Optional top-level directory for unittest discovery.",
    )
    parser.add_argument(
        "--top-slowest",
        type=int,
        default=15,
        help="Number of slowest TestCase classes to print after the run (default: 15).",
    )
    parser.add_argument(
        "--timing-json",
        default=None,
        help="Optional path to write per-class timing summary JSON.",
    )
    parser.add_argument(
        "--list-only",
        action="store_true",
        help="Print shard assignment summary without running tests.",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Enable verbose unittest output (verbosity=2).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.shard_count < 1:
        parser.error("--shard-count must be >= 1")
    if not (0 <= args.shard_index < args.shard_count):
        parser.error(
            f"--shard-index must be in [0, {args.shard_count - 1}], got {args.shard_index}"
        )

    buckets = discover_class_buckets(
        start_dir=args.start_dir,
        pattern=args.pattern,
        top_level_dir=args.top_level_dir,
    )
    shards = assign_shards_lpt(buckets, args.shard_count)
    selected = shards[args.shard_index]

    total_tests = sum(b.count for b in buckets)
    shard_tests = sum(b.count for b in selected)
    print(
        f"[ci-shard {args.shard_index}/{args.shard_count}] "
        f"selected {len(selected)}/{len(buckets)} classes, "
        f"{shard_tests}/{total_tests} tests",
        flush=True,
    )

    if args.list_only:
        for b in selected:
            print(f"  {b.count:4d}  {b.key}")
        return 0

    suite = unittest.TestSuite()
    for bucket in selected:
        suite.addTests(bucket.tests)

    t0 = time.monotonic()
    runner = unittest.TextTestRunner(
        verbosity=2 if args.verbose else 1,
        resultclass=_TimingTextTestResult,
    )
    result = runner.run(suite)
    wall_s = max(0.0, time.monotonic() - t0)

    assert isinstance(result, _TimingTextTestResult)
    ranked = sorted(
        result.class_seconds.items(),
        key=lambda kv: (-kv[1], kv[0]),
    )
    if args.top_slowest > 0 and ranked:
        print(
            f"\n[ci-shard {args.shard_index}/{args.shard_count}] "
            f"wall={wall_s:.2f}s — top {min(args.top_slowest, len(ranked))} slowest classes:",
            flush=True,
        )
        for key, secs in ranked[: args.top_slowest]:
            cnt = result.class_counts.get(key, 0)
            print(f"  {secs:7.3f}s  ({cnt:3d} tests)  {key}", flush=True)

    if args.timing_json:
        out_path = Path(args.timing_json)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "shard_index": args.shard_index,
            "shard_count": args.shard_count,
            "total_classes": len(buckets),
            "shard_classes": len(selected),
            "total_tests": total_tests,
            "shard_tests": shard_tests,
            "wall_seconds": round(wall_s, 4),
            "was_successful": result.wasSuccessful(),
            "classes": [
                {
                    "class": key,
                    "tests": result.class_counts.get(key, 0),
                    "seconds": round(secs, 4),
                }
                for key, secs in ranked
            ],
        }
        out_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
