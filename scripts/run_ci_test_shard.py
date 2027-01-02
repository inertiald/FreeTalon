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
- Optional hermetic shard sandboxing (``--isolate-shard``) gives each shard its
  own ``TMPDIR``/``TEMP``/``TMP``, ``XDG_CACHE_HOME``, ``XDG_CONFIG_HOME``, and
  ``FREETALON_STATE_DB_PATH`` so parallel shards never collide on shared paths.
- Optional per-test state-leak isolation (``--isolate-tests`` /
  ``--fail-on-leak``) snapshots ``os.environ``, ``os.getcwd()``, ``sys.path``,
  and ``sys.modules`` around every test method, records uncleaned leaks
  (including ``sys.modules`` removals, replacements, and ``None`` import-block
  sentinels without flagging legitimate lazy imports), and restores clean state
  before the next test runs.
- Records per-class wall-clock durations and prints the slowest classes/modules
  to support suite-cost profiling.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Sequence

_SANDBOX_ENV_KEYS: tuple[str, ...] = (
    "TMPDIR",
    "TEMP",
    "TMP",
    "XDG_CACHE_HOME",
    "XDG_CONFIG_HOME",
    "FREETALON_STATE_DB_PATH",
)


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


@dataclass(frozen=True)
class TestIsolationLeak:
    """Uncleaned process-global state mutation left behind by a single test."""

    test_id: str
    env_added: tuple[str, ...] = ()
    env_removed: tuple[str, ...] = ()
    env_modified: tuple[str, ...] = ()
    cwd_before: str | None = None
    cwd_after: str | None = None
    sys_path_added: tuple[str, ...] = ()
    sys_path_removed: tuple[str, ...] = ()
    sys_path_reordered: bool = False
    modules_removed: tuple[str, ...] = ()
    modules_replaced: tuple[str, ...] = ()
    modules_poisoned_none: tuple[str, ...] = ()

    @property
    def has_leak(self) -> bool:
        return bool(
            self.env_added
            or self.env_removed
            or self.env_modified
            or (self.cwd_before is not None and self.cwd_before != self.cwd_after)
            or self.sys_path_added
            or self.sys_path_removed
            or self.sys_path_reordered
            or self.modules_removed
            or self.modules_replaced
            or self.modules_poisoned_none
        )

    def summary(self) -> str:
        parts: list[str] = []
        if self.env_added:
            parts.append(f"env+=[{','.join(self.env_added)}]")
        if self.env_removed:
            parts.append(f"env-=[{','.join(self.env_removed)}]")
        if self.env_modified:
            parts.append(f"env~=[{','.join(self.env_modified)}]")
        if self.cwd_before is not None and self.cwd_before != self.cwd_after:
            parts.append(f"cwd:{self.cwd_before!r}->{self.cwd_after!r}")
        if self.sys_path_added:
            parts.append(f"sys.path+=[{','.join(self.sys_path_added)}]")
        if self.sys_path_removed:
            parts.append(f"sys.path-=[{','.join(self.sys_path_removed)}]")
        if self.sys_path_reordered:
            parts.append("sys.path~=reordered")
        if self.modules_removed:
            parts.append(f"sys.modules-=[{','.join(self.modules_removed)}]")
        if self.modules_replaced:
            parts.append(f"sys.modules~=[{','.join(self.modules_replaced)}]")
        if self.modules_poisoned_none:
            parts.append(f"sys.modules:None=[{','.join(self.modules_poisoned_none)}]")
        return f"{self.test_id}: {'; '.join(parts)}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "test_id": self.test_id,
            "env_added": list(self.env_added),
            "env_removed": list(self.env_removed),
            "env_modified": list(self.env_modified),
            "cwd_before": self.cwd_before,
            "cwd_after": self.cwd_after,
            "sys_path_added": list(self.sys_path_added),
            "sys_path_removed": list(self.sys_path_removed),
            "sys_path_reordered": self.sys_path_reordered,
            "modules_removed": list(self.modules_removed),
            "modules_replaced": list(self.modules_replaced),
            "modules_poisoned_none": list(self.modules_poisoned_none),
        }


class ShardSandbox:
    """Context manager isolating temp, XDG, and state-DB paths for one shard."""

    def __init__(
        self,
        shard_index: int,
        *,
        base_dir: str | Path | None = None,
        keep: bool = False,
        override_state_db: bool = False,
    ) -> None:
        self.shard_index = int(shard_index)
        self.base_dir = Path(base_dir) if base_dir is not None else None
        self.keep = bool(keep)
        self.override_state_db = bool(override_state_db)
        self.root: Path | None = None
        self.tmp_dir: Path | None = None
        self.xdg_cache_dir: Path | None = None
        self.xdg_config_dir: Path | None = None
        self.state_db_path: Path | None = None
        self._saved_env: dict[str, str | None] = {}
        self._saved_tempdir: str | None = None

    def __enter__(self) -> "ShardSandbox":
        if self.base_dir is not None:
            self.base_dir.mkdir(parents=True, exist_ok=True)
            root = Path(
                tempfile.mkdtemp(
                    prefix=f"ft_shard_{self.shard_index}_",
                    dir=str(self.base_dir),
                )
            )
        else:
            root = Path(tempfile.mkdtemp(prefix=f"ft_shard_{self.shard_index}_"))

        self.root = root
        self.tmp_dir = root / "tmp"
        self.xdg_cache_dir = root / "xdg_cache"
        self.xdg_config_dir = root / "xdg_config"
        state_dir = root / "state"
        for d in (self.tmp_dir, self.xdg_cache_dir, self.xdg_config_dir, state_dir):
            d.mkdir(parents=True, exist_ok=True)
        self.state_db_path = state_dir / f"freetalon_state_shard_{self.shard_index}.db"

        self._saved_env = {k: os.environ.get(k) for k in _SANDBOX_ENV_KEYS}
        self._saved_tempdir = tempfile.tempdir

        os.environ["TMPDIR"] = str(self.tmp_dir)
        os.environ["TEMP"] = str(self.tmp_dir)
        os.environ["TMP"] = str(self.tmp_dir)
        os.environ["XDG_CACHE_HOME"] = str(self.xdg_cache_dir)
        os.environ["XDG_CONFIG_HOME"] = str(self.xdg_config_dir)
        if self.override_state_db or not os.environ.get("FREETALON_STATE_DB_PATH"):
            os.environ["FREETALON_STATE_DB_PATH"] = str(self.state_db_path)

        # Force Python's tempfile cache to resolve the shard's TMPDIR.
        tempfile.tempdir = None
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        for key, prev in self._saved_env.items():
            if prev is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = prev
        tempfile.tempdir = self._saved_tempdir
        if self.root is not None and not self.keep:
            shutil.rmtree(self.root, ignore_errors=True)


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


def _safe_getcwd() -> str | None:
    try:
        return os.getcwd()
    except OSError:
        return None


def _diff_env(
    before: dict[str, str],
    after: dict[str, str],
) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    added = tuple(sorted(k for k in after if k not in before))
    removed = tuple(sorted(k for k in before if k not in after))
    modified = tuple(sorted(k for k in before if k in after and before[k] != after[k]))
    return added, removed, modified


def _diff_sys_path(
    before: list[str],
    after: list[str],
) -> tuple[tuple[str, ...], tuple[str, ...], bool]:
    if before == after:
        return (), (), False
    before_set = set(before)
    after_set = set(after)
    added = tuple(sorted(p for p in after_set if p not in before_set))
    removed = tuple(sorted(p for p in before_set if p not in after_set))
    reordered = not added and not removed
    return added, removed, reordered


def _diff_sys_modules(
    before: dict[str, Any],
    after: dict[str, Any],
) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    removed = tuple(sorted(k for k in before if k not in after))
    replaced = tuple(sorted(k for k in before if k in after and after[k] is not before[k]))
    poisoned_none = tuple(sorted(k for k in after if k not in before and after[k] is None))
    return removed, replaced, poisoned_none


class _TimingTextTestResult(unittest.TextTestResult):
    """TextTestResult that tracks per-class durations and optional state-leak isolation."""

    def __init__(
        self,
        *args: object,
        isolate_tests: bool = False,
        fail_on_leak: bool = False,
        **kwargs: object,
    ) -> None:
        super().__init__(*args, **kwargs)  # type: ignore[arg-type]
        self._isolate_tests = bool(isolate_tests or fail_on_leak)
        self._fail_on_leak = bool(fail_on_leak)
        self._test_starts: dict[str, float] = {}
        self._env_snapshots: dict[str, dict[str, str]] = {}
        self._cwd_snapshots: dict[str, str | None] = {}
        self._sys_path_snapshots: dict[str, list[str]] = {}
        self._sys_modules_snapshots: dict[str, dict[str, Any]] = {}
        self.class_seconds: dict[str, float] = defaultdict(float)
        self.class_counts: dict[str, int] = defaultdict(int)
        self.isolation_leaks: list[TestIsolationLeak] = []

    def startTest(self, test: unittest.TestCase) -> None:
        tid = test.id()
        self._test_starts[tid] = time.monotonic()
        if self._isolate_tests:
            self._env_snapshots[tid] = dict(os.environ)
            self._cwd_snapshots[tid] = _safe_getcwd()
            self._sys_path_snapshots[tid] = list(sys.path)
            self._sys_modules_snapshots[tid] = dict(sys.modules)
        super().startTest(test)

    def stopTest(self, test: unittest.TestCase) -> None:
        tid = test.id()
        started = self._test_starts.pop(tid, None)
        if started is not None:
            elapsed = max(0.0, time.monotonic() - started)
            cls = test.__class__
            key = f"{getattr(cls, '__module__', 'unknown')}.{getattr(cls, '__qualname__', cls.__name__)}"
            self.class_seconds[key] += elapsed
            self.class_counts[key] += 1

        if self._isolate_tests:
            env_before = self._env_snapshots.pop(tid, None)
            cwd_before = self._cwd_snapshots.pop(tid, None)
            sys_path_before = self._sys_path_snapshots.pop(tid, None)
            sys_modules_before = self._sys_modules_snapshots.pop(tid, None)
            if env_before is not None:
                env_after = dict(os.environ)
                cwd_after = _safe_getcwd()
                added, removed, modified = _diff_env(env_before, env_after)
                cwd_changed = cwd_before is not None and cwd_before != cwd_after
                if sys_path_before is not None:
                    sp_added, sp_removed, sp_reordered = _diff_sys_path(
                        sys_path_before, list(sys.path)
                    )
                else:
                    sp_added, sp_removed, sp_reordered = (), (), False
                if sys_modules_before is not None:
                    mod_removed, mod_replaced, mod_poisoned = _diff_sys_modules(
                        sys_modules_before, dict(sys.modules)
                    )
                else:
                    mod_removed, mod_replaced, mod_poisoned = (), (), ()
                leak = TestIsolationLeak(
                    test_id=tid,
                    env_added=added,
                    env_removed=removed,
                    env_modified=modified,
                    cwd_before=cwd_before if cwd_changed else None,
                    cwd_after=cwd_after if cwd_changed else None,
                    sys_path_added=sp_added,
                    sys_path_removed=sp_removed,
                    sys_path_reordered=sp_reordered,
                    modules_removed=mod_removed,
                    modules_replaced=mod_replaced,
                    modules_poisoned_none=mod_poisoned,
                )
                if leak.has_leak:
                    self.isolation_leaks.append(leak)
                    # Restore clean process state before the next test executes.
                    os.environ.clear()
                    os.environ.update(env_before)
                    if any(k in ("TMPDIR", "TEMP", "TMP") for k in (*added, *removed, *modified)):
                        tempfile.tempdir = None
                    if cwd_changed and cwd_before is not None and os.path.isdir(cwd_before):
                        os.chdir(cwd_before)
                    if sys_path_before is not None and (sp_added or sp_removed or sp_reordered):
                        sys.path[:] = sys_path_before
                    if sys_modules_before is not None:
                        for mod_name in (*mod_removed, *mod_replaced):
                            sys.modules[mod_name] = sys_modules_before[mod_name]
                        for mod_name in mod_poisoned:
                            sys.modules.pop(mod_name, None)
                    if self._fail_on_leak:
                        try:
                            raise AssertionError(
                                f"Uncleaned test state leak detected and reverted: {leak.summary()}"
                            )
                        except AssertionError:
                            self.addFailure(test, sys.exc_info())

        super().stopTest(test)


def _make_result_class(isolate_tests: bool, fail_on_leak: bool) -> type[_TimingTextTestResult]:
    class _ConfiguredTimingResult(_TimingTextTestResult):
        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(
                *args,
                isolate_tests=isolate_tests,
                fail_on_leak=fail_on_leak,
                **kwargs,
            )

    return _ConfiguredTimingResult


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
        "--isolate-shard",
        action="store_true",
        help=(
            "Run the shard inside a dedicated temporary sandbox with isolated "
            "TMPDIR/TEMP/TMP, XDG_CACHE_HOME, XDG_CONFIG_HOME, and "
            "FREETALON_STATE_DB_PATH."
        ),
    )
    parser.add_argument(
        "--sandbox-base",
        default=None,
        help="Optional parent directory for --isolate-shard sandboxes.",
    )
    parser.add_argument(
        "--keep-sandbox",
        action="store_true",
        help="Preserve the --isolate-shard sandbox directory after exit.",
    )
    parser.add_argument(
        "--isolate-tests",
        action="store_true",
        help=(
            "Snapshot os.environ, os.getcwd(), sys.path, and sys.modules around "
            "each test, record any uncleaned leaks, and restore clean state "
            "before the next test."
        ),
    )
    parser.add_argument(
        "--fail-on-leak",
        action="store_true",
        help=(
            "Fail any test that leaves behind uncleaned os.environ, cwd, "
            "sys.path, or sys.modules mutations (implies --isolate-tests)."
        ),
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Enable verbose unittest output (verbosity=2).",
    )
    return parser


def _execute_suite(
    suite: unittest.TestSuite,
    *,
    verbose: bool,
    isolate_tests: bool,
    fail_on_leak: bool,
) -> tuple[_TimingTextTestResult, float]:
    t0 = time.monotonic()
    result_cls = _make_result_class(
        isolate_tests=isolate_tests,
        fail_on_leak=fail_on_leak,
    )
    runner = unittest.TextTestRunner(
        verbosity=2 if verbose else 1,
        resultclass=result_cls,
    )
    result = runner.run(suite)
    wall_s = max(0.0, time.monotonic() - t0)
    assert isinstance(result, _TimingTextTestResult)
    return result, wall_s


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

    tests_isolated = bool(args.isolate_tests or args.fail_on_leak)
    if args.isolate_shard:
        with ShardSandbox(
            args.shard_index,
            base_dir=args.sandbox_base,
            keep=args.keep_sandbox,
        ):
            result, wall_s = _execute_suite(
                suite,
                verbose=args.verbose,
                isolate_tests=tests_isolated,
                fail_on_leak=args.fail_on_leak,
            )
    else:
        result, wall_s = _execute_suite(
            suite,
            verbose=args.verbose,
            isolate_tests=tests_isolated,
            fail_on_leak=args.fail_on_leak,
        )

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

    if result.isolation_leaks:
        print(
            f"\n[ci-shard {args.shard_index}/{args.shard_count}] "
            f"detected & reverted {len(result.isolation_leaks)} test isolation leak(s):",
            flush=True,
        )
        for leak in result.isolation_leaks:
            print(f"  LEAK  {leak.summary()}", flush=True)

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
            "isolation": {
                "shard_isolated": bool(args.isolate_shard),
                "tests_isolated": tests_isolated,
                "fail_on_leak": bool(args.fail_on_leak),
                "leak_count": len(result.isolation_leaks),
                "leaks": [leak.to_dict() for leak in result.isolation_leaks],
            },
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