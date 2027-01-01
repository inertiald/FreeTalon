#!/usr/bin/env python3
"""Test-structure & suite-cost profiler, heavy-test classifier, and cut-ledger auditor.

Pure Python stdlib (zero external dependencies, INTAKE #21 layer-rule compliant).
Supports:
  1. `static-scan`: fast AST inventory of test modules/classes and boundary signals
     (subprocess, network/socket, sleep, sqlite, tempdir, hardware/GPU refs, mock/patch).
  2. `profile`: live unittest timing OR ingestion of shard `--timing-json` files
     (compatible with `scripts/run_ci_test_shard.py`), combining measured wall times
     with fixed harness overhead (clone, deps, shard distribution) and AST signals.
  3. `validate-cuts`: enforces the no-silent-coverage-loss contract on a Cut Ledger
     before any test deletion or boundary-fake cut is applied.
"""

from __future__ import annotations

import argparse
import ast
import dataclasses
import json
import os
import re
import sys
import time
import unittest
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

# ---------------------------------------------------------------------------
# Deterministic classification taxonomy
# ---------------------------------------------------------------------------

CATEGORY_MACHINERY_SUBJECT = "MACHINERY_SUBJECT"
CATEGORY_INTEGRATION_IN_UNIT_CLOTHES = "INTEGRATION_IN_UNIT_CLOTHES"
CATEGORY_DUPLICATED_CANDIDATE = "DUPLICATED_CANDIDATE"
CATEGORY_CEREMONY_SCHEMA_ONLY = "CEREMONY_SCHEMA_ONLY"
CATEGORY_FAST_HERMETIC_UNIT = "FAST_HERMETIC_UNIT"

VALID_CATEGORIES = frozenset(
    {
        CATEGORY_MACHINERY_SUBJECT,
        CATEGORY_INTEGRATION_IN_UNIT_CLOTHES,
        CATEGORY_DUPLICATED_CANDIDATE,
        CATEGORY_CEREMONY_SCHEMA_ONLY,
        CATEGORY_FAST_HERMETIC_UNIT,
    }
)

VALID_CUT_ACTIONS = frozenset(
    {
        "delete",
        "shrink",
        "fake_boundary",
        "isolate_lane",
    }
)

# Naming patterns for historical regression suites that are primary duplication-audit targets.
_HISTORICAL_DUPLICATE_RE = re.compile(
    r"^(test_campaign_build\d+|test_backlog_\d+)(?:\.py)?$"
)

# Real-machinery indicators in module names or code literals.
_MACHINERY_NAME_TOKENS = (
    "gpu",
    "ollama",
    "worktree",
    "clean_install",
    "survival",
    "pgroup",
    "orphan",
    "reap",
    "dropped_claim",
    "chirp",
    "thermal",
    "fan_readback",
    "llama_cpp",
)

_HARDWARE_STRING_TOKENS = (
    "nvidia-smi",
    "nvidia-settings",
    "ollama",
    "/dev/fb",
    "/proc/",
    "systemctl",
    "sigkill",
)

_SUBPROCESS_ATTRS = frozenset(
    {"run", "Popen", "call", "check_call", "check_output", "system", "popen"}
)
_NETWORK_MODULES = frozenset(
    {"socket", "http.server", "http.client", "urllib.request", "ssl", "asyncio"}
)
_NETWORK_CALL_NAMES = frozenset(
    {
        "ThreadingHTTPServer",
        "HTTPServer",
        "TCPServer",
        "create_connection",
        "socket",
        "urlopen",
        "HTTPConnection",
    }
)
_MOCK_ATTRS = frozenset(
    {"patch", "MagicMock", "Mock", "AsyncMock", "PropertyMock", "call"}
)
_CEREMONY_ASSERT_ATTRS = frozenset(
    {
        "assert_called",
        "assert_called_once",
        "assert_called_with",
        "assert_called_once_with",
        "assert_any_call",
        "assert_has_calls",
        "assert_not_called",
    }
)


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class BoundarySignals:
    subprocess_calls: int = 0
    network_socket_calls: int = 0
    sleep_calls: int = 0
    sqlite_calls: int = 0
    tempdir_calls: int = 0
    hardware_gpu_refs: int = 0
    mock_patch_calls: int = 0
    mock_call_asserts: int = 0
    total_asserts: int = 0

    def to_dict(self) -> dict[str, int]:
        return dataclasses.asdict(self)


@dataclasses.dataclass(frozen=True)
class ModuleAuditRecord:
    module: str
    path: str
    size_bytes: int
    line_count: int
    test_class_count: int
    test_method_count: int
    signals: BoundarySignals
    duration_s: float | None
    category: str
    reasons: tuple[str, ...]
    priority_score: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "module": self.module,
            "path": self.path,
            "size_bytes": self.size_bytes,
            "line_count": self.line_count,
            "test_class_count": self.test_class_count,
            "test_method_count": self.test_method_count,
            "signals": self.signals.to_dict(),
            "duration_s": (
                round(self.duration_s, 6) if self.duration_s is not None else None
            ),
            "category": self.category,
            "reasons": list(self.reasons),
            "priority_score": round(self.priority_score, 3),
        }


@dataclasses.dataclass(frozen=True)
class HarnessOverhead:
    clone_s: float = 0.0
    deps_s: float = 0.0
    shard_dist_s: float = 0.0
    test_exec_s: float = 0.0

    @property
    def fixed_overhead_s(self) -> float:
        return self.clone_s + self.deps_s + self.shard_dist_s

    @property
    def total_gate_s(self) -> float:
        return self.fixed_overhead_s + self.test_exec_s

    @property
    def fixed_overhead_pct(self) -> float:
        total = self.total_gate_s
        if total <= 0.0:
            return 0.0
        return (self.fixed_overhead_s / total) * 100.0

    def to_dict(self) -> dict[str, float]:
        return {
            "clone_s": round(self.clone_s, 3),
            "deps_s": round(self.deps_s, 3),
            "shard_dist_s": round(self.shard_dist_s, 3),
            "fixed_overhead_s": round(self.fixed_overhead_s, 3),
            "test_exec_s": round(self.test_exec_s, 3),
            "total_gate_s": round(self.total_gate_s, 3),
            "fixed_overhead_pct": round(self.fixed_overhead_pct, 2),
        }


# ---------------------------------------------------------------------------
# AST Static Scanner & Classifier
# ---------------------------------------------------------------------------


def _dotted_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        parent = _dotted_name(node.value)
        return f"{parent}.{node.attr}" if parent else node.attr
    return ""


def _is_testcase_class(node: ast.ClassDef) -> bool:
    for base in node.bases:
        name = _dotted_name(base)
        if name.endswith("TestCase") or name.endswith("IsolatedAsyncioTestCase"):
            return True
    return any(
        isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
        and item.name.startswith("test_")
        for item in node.body
    )


def extract_boundary_signals(source: str) -> tuple[int, int, BoundarySignals]:
    """Parse Python test source via AST and return (classes, methods, BoundarySignals)."""
    tree = ast.parse(source)
    test_class_count = 0
    test_method_count = 0

    subprocess_calls = 0
    network_socket_calls = 0
    sleep_calls = 0
    sqlite_calls = 0
    tempdir_calls = 0
    hardware_gpu_refs = 0
    mock_patch_calls = 0
    mock_call_asserts = 0
    total_asserts = 0

    imported_roots: set[str] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_roots.add(alias.name)
                if alias.name == "sqlite3":
                    sqlite_calls += 1
                if alias.name in _NETWORK_MODULES:
                    network_socket_calls += 1
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            imported_roots.add(mod)
            if mod == "sqlite3" or mod.startswith("sqlite3."):
                sqlite_calls += 1
            if mod in _NETWORK_MODULES or any(
                mod.startswith(m + ".") for m in _NETWORK_MODULES
            ):
                network_socket_calls += 1
        elif isinstance(node, ast.ClassDef):
            if _is_testcase_class(node):
                test_class_count += 1
                for item in node.body:
                    if isinstance(
                        item, (ast.FunctionDef, ast.AsyncFunctionDef)
                    ) and item.name.startswith("test_"):
                        test_method_count += 1
        elif isinstance(node, ast.Assert):
            total_asserts += 1
        elif isinstance(node, ast.Call):
            dotted = _dotted_name(node.func)
            leaf = dotted.rsplit(".", 1)[-1] if dotted else ""

            if dotted.startswith("subprocess.") or (
                dotted.startswith("os.") and leaf in {"system", "popen", "killpg"}
            ):
                if leaf in _SUBPROCESS_ATTRS or leaf == "killpg":
                    subprocess_calls += 1

            if leaf in _NETWORK_CALL_NAMES or dotted.startswith("socket."):
                network_socket_calls += 1

            if dotted == "time.sleep" or leaf == "sleep":
                sleep_calls += 1

            if dotted.startswith("sqlite3.") or leaf == "connect" and "sqlite3" in imported_roots:
                sqlite_calls += 1

            if dotted.startswith("tempfile.") or leaf in {
                "TemporaryDirectory",
                "mkdtemp",
                "NamedTemporaryFile",
            }:
                tempdir_calls += 1

            if leaf in _MOCK_ATTRS or dotted.startswith("mock.") or "unittest.mock" in dotted:
                mock_patch_calls += 1

            if leaf in _CEREMONY_ASSERT_ATTRS:
                mock_call_asserts += 1
                total_asserts += 1
            elif leaf.startswith("assert"):
                total_asserts += 1
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            low = node.value.lower()
            if any(tok in low for tok in _HARDWARE_STRING_TOKENS):
                hardware_gpu_refs += 1

    return (
        test_class_count,
        test_method_count,
        BoundarySignals(
            subprocess_calls=subprocess_calls,
            network_socket_calls=network_socket_calls,
            sleep_calls=sleep_calls,
            sqlite_calls=sqlite_calls,
            tempdir_calls=tempdir_calls,
            hardware_gpu_refs=hardware_gpu_refs,
            mock_patch_calls=mock_patch_calls,
            mock_call_asserts=mock_call_asserts,
            total_asserts=total_asserts,
        ),
    )


def classify_module(
    module: str,
    size_bytes: int,
    test_method_count: int,
    signals: BoundarySignals,
    duration_s: float | None = None,
    *,
    slow_threshold_s: float = 1.0,
    large_file_bytes: int = 40_000,
) -> tuple[str, tuple[str, ...], float]:
    """Deterministically classify a test module into one of the 5 audit categories."""
    reasons: list[str] = []
    short_name = module.rsplit(".", 1)[-1]
    low_name = short_name.lower()

    is_slow = duration_s is not None and duration_s >= slow_threshold_s
    is_large = size_bytes >= large_file_bytes
    has_machinery_name = any(tok in low_name for tok in _MACHINERY_NAME_TOKENS)
    has_real_machinery = (
        (
            signals.hardware_gpu_refs > 0
            and (
                signals.subprocess_calls > 0
                or signals.network_socket_calls > 0
                or has_machinery_name
            )
        )
        or (
            has_machinery_name
            and (signals.subprocess_calls > 0 or signals.network_socket_calls > 0)
        )
    )

    # Compute priority score (higher = bigger payoff from auditing first)
    dur_component = (duration_s * 10.0) if duration_s is not None else 0.0
    size_component = size_bytes / 10_000.0
    boundary_component = (
        signals.sleep_calls * 4.0
        + signals.subprocess_calls * 2.5
        + signals.sqlite_calls * 1.5
        + signals.network_socket_calls * 1.5
        + signals.tempdir_calls * 0.5
    )
    priority_score = dur_component + size_component + boundary_component

    # 1. Historical regression suites -> DUPLICATED_CANDIDATE
    if _HISTORICAL_DUPLICATE_RE.match(short_name):
        reasons.append("historical campaign/backlog regression file")
        if is_slow:
            reasons.append(f"measured {duration_s:.2f}s >= {slow_threshold_s:.2f}s")
        if signals.sleep_calls > 0:
            reasons.append(f"{signals.sleep_calls} sleep call(s)")
        return CATEGORY_DUPLICATED_CANDIDATE, tuple(reasons), priority_score

    # 2. Machinery-is-the-subject -> MACHINERY_SUBJECT
    if has_real_machinery:
        if signals.hardware_gpu_refs > 0:
            reasons.append(f"{signals.hardware_gpu_refs} hardware/system boundary ref(s)")
        if signals.subprocess_calls > 0:
            reasons.append(f"{signals.subprocess_calls} real subprocess call(s)")
        if signals.network_socket_calls > 0:
            reasons.append(f"{signals.network_socket_calls} real socket/HTTP boundary call(s)")
        return CATEGORY_MACHINERY_SUBJECT, tuple(reasons), priority_score

    # 3. Ceremony / mock-call-only assertions with no heavy real boundary
    if (
        signals.mock_patch_calls >= 3
        and signals.mock_call_asserts >= 2
        and signals.total_asserts > 0
        and (signals.mock_call_asserts / signals.total_asserts) >= 0.5
        and signals.subprocess_calls == 0
        and signals.network_socket_calls == 0
    ):
        reasons.append(
            f"mock-call assertions dominate ({signals.mock_call_asserts}/{signals.total_asserts} asserts)"
        )
        reasons.append(f"{signals.mock_patch_calls} mock/patch references")
        return CATEGORY_CEREMONY_SCHEMA_ONLY, tuple(reasons), priority_score

    # 4. Integration-in-unit-clothes -> slow/large or sleep-padded / heavy multi-boundary
    heavy_unit_signals = (
        signals.sleep_calls > 0
        or (signals.sqlite_calls > 0 and signals.tempdir_calls > 0)
        or signals.subprocess_calls > 0
        or signals.network_socket_calls > 0
    )
    if is_slow or (is_large and (heavy_unit_signals or test_method_count >= 25)) or signals.sleep_calls >= 2:
        if is_slow:
            reasons.append(f"slow wall time ({duration_s:.2f}s >= {slow_threshold_s:.2f}s)")
        if is_large:
            reasons.append(f"large test module ({size_bytes:,} bytes)")
        if signals.sleep_calls > 0:
            reasons.append(f"{signals.sleep_calls} sleep call(s) — convert to fake clock/event")
        if signals.sqlite_calls > 0:
            reasons.append(f"{signals.sqlite_calls} sqlite boundary ref(s)")
        if signals.subprocess_calls > 0:
            reasons.append(f"{signals.subprocess_calls} subprocess call(s)")
        if signals.network_socket_calls > 0:
            reasons.append(f"{signals.network_socket_calls} socket/HTTP ref(s)")
        if not reasons:
            reasons.append("heavy test module footprint")
        return CATEGORY_INTEGRATION_IN_UNIT_CLOTHES, tuple(reasons), priority_score

    # 5. Otherwise fast hermetic unit test
    reasons.append("fast hermetic unit test")
    return CATEGORY_FAST_HERMETIC_UNIT, tuple(reasons), priority_score


def static_scan_file(
    path: Path,
    *,
    tests_root: Path | None = None,
    duration_s: float | None = None,
    slow_threshold_s: float = 1.0,
) -> ModuleAuditRecord:
    source = path.read_text(encoding="utf-8", errors="replace")
    size_bytes = len(source.encode("utf-8"))
    line_count = source.count("\n") + (1 if source and not source.endswith("\n") else 0)
    if tests_root is not None:
        rel = path.relative_to(tests_root.parent)
    else:
        rel = path
    module = ".".join(rel.with_suffix("").parts)
    try:
        cls_cnt, method_cnt, signals = extract_boundary_signals(source)
    except SyntaxError as exc:
        return ModuleAuditRecord(
            module=module,
            path=str(rel),
            size_bytes=size_bytes,
            line_count=line_count,
            test_class_count=0,
            test_method_count=0,
            signals=BoundarySignals(),
            duration_s=duration_s,
            category=CATEGORY_FAST_HERMETIC_UNIT,
            reasons=(f"syntax_error: {exc.msg}",),
            priority_score=0.0,
        )

    category, reasons, score = classify_module(
        module=module,
        size_bytes=size_bytes,
        test_method_count=method_cnt,
        signals=signals,
        duration_s=duration_s,
        slow_threshold_s=slow_threshold_s,
    )
    return ModuleAuditRecord(
        module=module,
        path=str(rel),
        size_bytes=size_bytes,
        line_count=line_count,
        test_class_count=cls_cnt,
        test_method_count=method_cnt,
        signals=signals,
        duration_s=duration_s,
        category=category,
        reasons=reasons,
        priority_score=score,
    )


def static_scan_dir(
    tests_dir: Path,
    *,
    pattern: str = "test_*.py",
    timings_by_module: Mapping[str, float] | None = None,
    slow_threshold_s: float = 1.0,
) -> list[ModuleAuditRecord]:
    timings = timings_by_module or {}
    records: list[ModuleAuditRecord] = []
    for path in sorted(tests_dir.glob(pattern)):
        if not path.is_file():
            continue
        rel = path.relative_to(tests_dir.parent)
        mod = ".".join(rel.with_suffix("").parts)
        short = path.stem
        dur = timings.get(mod)
        if dur is None:
            dur = timings.get(short)
        records.append(
            static_scan_file(
                path,
                tests_root=tests_dir,
                duration_s=dur,
                slow_threshold_s=slow_threshold_s,
            )
        )
    records.sort(key=lambda r: (-r.priority_score, r.module))
    return records


# ---------------------------------------------------------------------------
# Timing ingestion (PR #70 shard JSONs) & live unittest profiler
# ---------------------------------------------------------------------------


def merge_shard_timing_jsons(paths: Sequence[Path]) -> dict[str, float]:
    """Merge one or more `--timing-json` files emitted by `scripts/run_ci_test_shard.py`.

    Accepts either:
      - `{"class_timings": [{"class_id": "tests.test_foo.Bar", "elapsed_s": 0.42}, ...]}`
      - `{"timings": {"tests.test_foo.Bar": 0.42, ...}}`
      - `{"modules": {"tests.test_foo": 1.23, ...}}`
    Aggregates class timings up to the parent module name (`tests.test_foo`).
    """
    totals: dict[str, float] = {}
    for p in paths:
        payload = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(payload.get("modules"), dict):
            for mod, sec in payload["modules"].items():
                totals[str(mod)] = totals.get(str(mod), 0.0) + float(sec)
        if isinstance(payload.get("class_timings"), list):
            for row in payload["class_timings"]:
                cid = str(row.get("class_id", ""))
                sec = float(row.get("elapsed_s", 0.0))
                mod = cid.rsplit(".", 1)[0] if "." in cid else cid
                if mod:
                    totals[mod] = totals.get(mod, 0.0) + sec
        if isinstance(payload.get("timings"), dict):
            for cid, sec in payload["timings"].items():
                mod = str(cid).rsplit(".", 1)[0] if "." in str(cid) else str(cid)
                if mod:
                    totals[mod] = totals.get(mod, 0.0) + float(sec)
    return totals


def _iter_test_cases(suite: unittest.TestSuite) -> Iterable[unittest.TestCase]:
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from _iter_test_cases(item)
        else:
            yield item


def profile_tests_dir(
    tests_dir: Path,
    *,
    pattern: str = "test_*.py",
    limit_modules: int | None = None,
) -> tuple[dict[str, float], int, int]:
    """Run unittest discovery on `tests_dir` and return (module_durations, ran, failures)."""
    top_level = str(tests_dir.parent.resolve())
    added_sys_path = False
    if top_level not in sys.path:
        sys.path.insert(0, top_level)
        added_sys_path = True

    try:
        loader = unittest.TestLoader()
        discovered = loader.discover(
            start_dir=str(tests_dir.resolve()),
            pattern=pattern,
            top_level_dir=top_level,
        )
        by_module: dict[str, list[unittest.TestCase]] = {}
        for tc in _iter_test_cases(discovered):
            mod = tc.__class__.__module__
            by_module.setdefault(mod, []).append(tc)

        module_names = sorted(by_module.keys())
        if limit_modules is not None:
            module_names = module_names[:limit_modules]

        durations: dict[str, float] = {}
        total_ran = 0
        total_failures = 0

        for mod in module_names:
            sub_suite = unittest.TestSuite(by_module[mod])
            result = unittest.TestResult()
            t0 = time.monotonic()
            sub_suite.run(result)
            elapsed = time.monotonic() - t0
            durations[mod] = elapsed
            total_ran += result.testsRun
            total_failures += len(result.failures) + len(result.errors)

        return durations, total_ran, total_failures
    finally:
        if added_sys_path and top_level in sys.path:
            sys.path.remove(top_level)


# ---------------------------------------------------------------------------
# Cut-Ledger Validator (Zero Silent Coverage Loss)
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class CutValidationResult:
    valid: bool
    total_cuts: int
    errors: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid": self.valid,
            "total_cuts": self.total_cuts,
            "errors": list(self.errors),
        }


def validate_cut_ledger(
    ledger: Mapping[str, Any],
    *,
    require_planted_defect: bool = False,
) -> CutValidationResult:
    """Validate a cut ledger dict against the no-silent-coverage-loss contract."""
    errors: list[str] = []
    cuts = ledger.get("cuts")
    if not isinstance(cuts, list):
        return CutValidationResult(
            valid=False,
            total_cuts=0,
            errors=("ledger must contain a 'cuts' list",),
        )

    seen_targets: set[str] = set()
    for idx, entry in enumerate(cuts):
        prefix = f"cuts[{idx}]"
        if not isinstance(entry, dict):
            errors.append(f"{prefix}: entry must be an object")
            continue

        target = str(entry.get("target", "")).strip()
        category = str(entry.get("category", "")).strip()
        action = str(entry.get("action", "")).strip()
        rationale = str(entry.get("rationale", "")).strip()
        removed_coverage = str(entry.get("removed_coverage", "")).strip()
        canonical_coverage = str(entry.get("canonical_coverage", "")).strip()
        override_reason = str(entry.get("override_reason", "")).strip()
        planted_ok = entry.get("planted_defect_verified")

        if not target:
            errors.append(f"{prefix}: missing non-empty 'target'")
        elif target in seen_targets:
            errors.append(f"{prefix}: duplicate target '{target}'")
        else:
            seen_targets.add(target)

        if category not in VALID_CATEGORIES:
            errors.append(
                f"{prefix} ({target}): invalid category '{category}' "
                f"(expected one of {sorted(VALID_CATEGORIES)})"
            )
        if action not in VALID_CUT_ACTIONS:
            errors.append(
                f"{prefix} ({target}): invalid action '{action}' "
                f"(expected one of {sorted(VALID_CUT_ACTIONS)})"
            )
        if not rationale:
            errors.append(f"{prefix} ({target}): missing 'rationale'")
        if not removed_coverage:
            errors.append(
                f"{prefix} ({target}): missing 'removed_coverage' "
                "(no silent coverage loss allowed)"
            )

        if (
            category == CATEGORY_DUPLICATED_CANDIDATE or action == "fake_boundary"
        ) and not canonical_coverage:
            errors.append(
                f"{prefix} ({target}): '{category}'/'{action}' requires non-empty 'canonical_coverage'"
            )

        if category == CATEGORY_MACHINERY_SUBJECT and action == "delete" and not override_reason:
            errors.append(
                f"{prefix} ({target}): deleting a MACHINERY_SUBJECT test requires explicit 'override_reason'"
            )

        if require_planted_defect and planted_ok is not True:
            errors.append(
                f"{prefix} ({target}): planted_defect_verified must be true under --require-planted-defect"
            )

    return CutValidationResult(
        valid=len(errors) == 0,
        total_cuts=len(cuts),
        errors=tuple(errors),
    )


# ---------------------------------------------------------------------------
# Report Builders (JSON & Markdown)
# ---------------------------------------------------------------------------


def summarize_records(
    records: Sequence[ModuleAuditRecord],
    overhead: HarnessOverhead | None = None,
) -> dict[str, Any]:
    by_cat: dict[str, int] = {c: 0 for c in sorted(VALID_CATEGORIES)}
    total_methods = 0
    total_bytes = 0
    total_measured_s = 0.0
    measured_count = 0

    for r in records:
        by_cat[r.category] = by_cat.get(r.category, 0) + 1
        total_methods += r.test_method_count
        total_bytes += r.size_bytes
        if r.duration_s is not None:
            total_measured_s += r.duration_s
            measured_count += 1

    eff_overhead = overhead
    if eff_overhead is None and measured_count > 0:
        eff_overhead = HarnessOverhead(test_exec_s=total_measured_s)

    return {
        "module_count": len(records),
        "test_method_count": total_methods,
        "total_bytes": total_bytes,
        "measured_module_count": measured_count,
        "measured_test_exec_s": round(total_measured_s, 3),
        "category_counts": by_cat,
        "harness_overhead": eff_overhead.to_dict() if eff_overhead else None,
        "records": [r.to_dict() for r in records],
    }


def render_markdown_report(summary: Mapping[str, Any], *, top_n: int = 25) -> str:
    lines: list[str] = [
        "# Test-Suite Cost & Classification Audit",
        "",
        f"- **Modules scanned:** {summary['module_count']}",
        f"- **Test methods discovered (AST):** {summary['test_method_count']}",
        f"- **Total test source size:** {summary['total_bytes']:,} bytes",
    ]
    if summary.get("measured_module_count", 0) > 0:
        lines.append(
            f"- **Measured modules:** {summary['measured_module_count']} "
            f"(total test exec: {summary['measured_test_exec_s']:.3f}s)"
        )
    oh = summary.get("harness_overhead")
    if isinstance(oh, dict) and oh.get("total_gate_s", 0) > 0:
        lines.append(
            f"- **Harness overhead:** fixed={oh['fixed_overhead_s']:.2f}s "
            f"(clone={oh['clone_s']:.2f}s, deps={oh['deps_s']:.2f}s, "
            f"shard_dist={oh['shard_dist_s']:.2f}s) vs "
            f"test_exec={oh['test_exec_s']:.2f}s "
            f"({oh['fixed_overhead_pct']:.1f}% fixed)"
        )

    lines.extend(["", "## Category Summary", "", "| Category | Modules |", "|---|---:|"])
    for cat, cnt in sorted(summary["category_counts"].items()):
        lines.append(f"| `{cat}` | {cnt} |")

    lines.extend(
        [
            "",
            f"## Top {top_n} Audit Targets (by Priority Score)",
            "",
            "| Module | Category | Methods | Size (KB) | Time (s) | Signals | Reasons |",
            "|---|---|---:|---:|---:|---|---|",
        ]
    )
    for row in summary["records"][:top_n]:
        sig = row["signals"]
        sig_parts = []
        for k, label in (
            ("subprocess_calls", "subproc"),
            ("network_socket_calls", "net"),
            ("sleep_calls", "sleep"),
            ("sqlite_calls", "sqlite"),
            ("hardware_gpu_refs", "hw"),
            ("mock_patch_calls", "mock"),
        ):
            if sig.get(k, 0):
                sig_parts.append(f"{label}={sig[k]}")
        sig_str = ", ".join(sig_parts) if sig_parts else "-"
        dur_str = f"{row['duration_s']:.3f}" if row["duration_s"] is not None else "-"
        reasons_str = "; ".join(row["reasons"])
        lines.append(
            f"| `{row['module']}` | `{row['category']}` | {row['test_method_count']} | "
            f"{row['size_bytes'] / 1024:.1f} | {dur_str} | {sig_str} | {reasons_str} |"
        )
    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------


def _emit_output(text: str, out_path: str | None) -> None:
    if out_path:
        p = Path(out_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)
        if not text.endswith("\n"):
            sys.stdout.write("\n")


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="FreeTalon test-structure & suite-cost auditor (profile, classify, validate cuts)."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_static = sub.add_parser("static-scan", help="AST-scan tests/ without executing tests.")
    p_static.add_argument("--tests-dir", default="tests")
    p_static.add_argument("--pattern", default="test_*.py")
    p_static.add_argument("--format", choices=("json", "markdown"), default="markdown")
    p_static.add_argument("--top", type=int, default=25)
    p_static.add_argument("--out", default=None)

    p_prof = sub.add_parser(
        "profile",
        help="Combine live unittest timings or PR #70 --timing-json files with AST classification.",
    )
    p_prof.add_argument("--tests-dir", default="tests")
    p_prof.add_argument("--pattern", default="test_*.py")
    p_prof.add_argument("--timing-json", nargs="*", default=[])
    p_prof.add_argument("--limit-modules", type=int, default=None)
    p_prof.add_argument("--slow-threshold-s", type=float, default=1.0)
    p_prof.add_argument("--clone-s", type=float, default=0.0)
    p_prof.add_argument("--deps-s", type=float, default=0.0)
    p_prof.add_argument("--shard-dist-s", type=float, default=0.0)
    p_prof.add_argument("--format", choices=("json", "markdown"), default="markdown")
    p_prof.add_argument("--top", type=int, default=25)
    p_prof.add_argument("--out", default=None)

    p_cuts = sub.add_parser(
        "validate-cuts",
        help="Validate a Cut Ledger JSON against the no-silent-coverage-loss contract.",
    )
    p_cuts.add_argument("--ledger", required=True)
    p_cuts.add_argument("--require-planted-defect", action="store_true")
    p_cuts.add_argument("--format", choices=("json", "markdown"), default="json")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if args.command == "static-scan":
        records = static_scan_dir(Path(args.tests_dir), pattern=args.pattern)
        summary = summarize_records(records)
        out = (
            json.dumps(summary, indent=2)
            if args.format == "json"
            else render_markdown_report(summary, top_n=args.top)
        )
        _emit_output(out, args.out)
        return 0

    if args.command == "profile":
        tests_dir = Path(args.tests_dir)
        if args.timing_json:
            timings = merge_shard_timing_jsons([Path(p) for p in args.timing_json])
        else:
            timings, _ran, _fails = profile_tests_dir(
                tests_dir,
                pattern=args.pattern,
                limit_modules=args.limit_modules,
            )
        records = static_scan_dir(
            tests_dir,
            pattern=args.pattern,
            timings_by_module=timings,
            slow_threshold_s=args.slow_threshold_s,
        )
        test_exec_s = sum(timings.values())
        overhead = HarnessOverhead(
            clone_s=args.clone_s,
            deps_s=args.deps_s,
            shard_dist_s=args.shard_dist_s,
            test_exec_s=test_exec_s,
        )
        summary = summarize_records(records, overhead=overhead)
        out = (
            json.dumps(summary, indent=2)
            if args.format == "json"
            else render_markdown_report(summary, top_n=args.top)
        )
        _emit_output(out, args.out)
        return 0

    if args.command == "validate-cuts":
        payload = json.loads(Path(args.ledger).read_text(encoding="utf-8"))
        res = validate_cut_ledger(
            payload, require_planted_defect=args.require_planted_defect
        )
        if args.format == "json":
            _emit_output(json.dumps(res.to_dict(), indent=2), None)
        else:
            status = "PASS" if res.valid else "FAIL"
            lines = [f"# Cut Ledger Validation: {status}", f"- Cuts checked: {res.total_cuts}"]
            for err in res.errors:
                lines.append(f"- ERROR: {err}")
            _emit_output("\n".join(lines), None)
        return 0 if res.valid else 2

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
