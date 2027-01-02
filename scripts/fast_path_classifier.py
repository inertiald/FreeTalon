#!/usr/bin/env python3
"""ASK-4 fast-path PR classifier, scoped-test selector, and coupling auditor.

Pure-stdlib static AST analyzer that operationalizes FreeTalon's ASK-4
fast-path landing policy:
  - Isolated / additive PRs (docs, new leaf modules, standalone scripts,
    hermetic unit tests) classify as ``FAST_PATH_ISOLATED`` and receive the
    exact minimal ``unittest`` command to verify in seconds.
  - Changes touching shared/coupled machinery (or any module reverse-imported
    by shared machinery) classify as ``BATCH_GATE_COUPLED`` with explicit
    reverse-import chains so coupled work rides the batch gate.
  - ``--audit-coupling`` scans tests for shared-state hazards (uncleaned
    ``os.environ`` mutations or hardcoded ``/tmp`` paths) that force full-suite
    runs.
"""

from __future__ import annotations

import argparse
import ast
import json
import pathlib
import subprocess
import sys
from dataclasses import asdict, dataclass, field
from typing import Iterable, Sequence

FAST_PATH_ISOLATED = "FAST_PATH_ISOLATED"
BATCH_GATE_COUPLED = "BATCH_GATE_COUPLED"

# Core shared-machinery paths whose modification requires batch-gate coverage.
SHARED_MACHINERY_PREFIXES: tuple[str, ...] = (
    "freetalon/orchestrator/looping/",
    "freetalon/orchestrator/planning/",
    "freetalon/orchestrator/judging/",
    "freetalon/orchestrator/loop.py",
    "freetalon/orchestrator/planner.py",
    "freetalon/orchestrator/judge.py",
    "freetalon/orchestrator/tool_loop.py",
    "freetalon/orchestrator/fleet_jobs.py",
    "freetalon/orchestrator/contract_clauses.py",
    "freetalon/orchestrator/measure.py",
    "freetalon/orchestrator/intake.py",
    "freetalon/api.py",
    "freetalon/cli.py",
    "freetalon/config.py",
    "freetalon/hive.py",
    "freetalon/inference.py",
    "freetalon/security.py",
    "freetalon/pairing/node_console.py",
    ".github/workflows/",
    "requirements.txt",
    "pyproject.toml",
)

DOC_SUFFIXES: tuple[str, ...] = (".md", ".rst", ".txt")


@dataclass(frozen=True)
class FileVerdict:
    path: str
    classification: str
    reason: str
    reverse_importers_in_shared: tuple[str, ...] = ()


@dataclass(frozen=True)
class ClassificationReport:
    verdict: str
    changed_files: tuple[str, ...]
    added_files: tuple[str, ...]
    file_verdicts: tuple[FileVerdict, ...]
    scoped_test_modules: tuple[str, ...]
    scoped_unittest_command: tuple[str, ...]
    coupling_reasons: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "verdict": self.verdict,
            "changed_files": list(self.changed_files),
            "added_files": list(self.added_files),
            "file_verdicts": [asdict(fv) for fv in self.file_verdicts],
            "scoped_test_modules": list(self.scoped_test_modules),
            "scoped_unittest_command": list(self.scoped_unittest_command),
            "coupling_reasons": list(self.coupling_reasons),
        }


@dataclass(frozen=True)
class CouplingHazard:
    path: str
    line: int
    kind: str
    detail: str


def _norm_rel(path: str) -> str:
    rel = path.replace("\\", "/")
    while rel.startswith("./"):
        rel = rel[2:]
    return rel.lstrip("/")


def is_shared_machinery_path(rel_path: str) -> bool:
    rel = _norm_rel(rel_path)
    for prefix in SHARED_MACHINERY_PREFIXES:
        if prefix.endswith("/"):
            if rel.startswith(prefix):
                return True
        elif rel == prefix:
            return True
    return False


def path_to_module(rel_path: str) -> str | None:
    rel = _norm_rel(rel_path)
    if not rel.endswith(".py"):
        return None
    if rel.endswith("/__init__.py"):
        rel = rel[: -len("/__init__.py")]
    else:
        rel = rel[:-3]
    if not rel:
        return None
    return rel.replace("/", ".")


def _extract_imported_modules(py_path: pathlib.Path, current_module: str | None) -> set[str]:
    try:
        source = py_path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(py_path))
    except (OSError, SyntaxError, UnicodeDecodeError):
        return set()

    imported: set[str] = set()
    pkg_parts = current_module.split(".")[:-1] if current_module else []

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name:
                    imported.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            base: str | None = None
            if node.level and pkg_parts:
                up = max(0, len(pkg_parts) - (node.level - 1))
                prefix_parts = pkg_parts[:up]
                if node.module:
                    base = ".".join(prefix_parts + [node.module])
                elif prefix_parts:
                    base = ".".join(prefix_parts)
            elif node.module:
                base = node.module

            if base:
                imported.add(base)
                for alias in node.names:
                    if alias.name and alias.name != "*":
                        imported.add(f"{base}.{alias.name}")
    return imported


@dataclass
class RepoImportGraph:
    module_to_path: dict[str, str] = field(default_factory=dict)
    path_to_imports: dict[str, set[str]] = field(default_factory=dict)
    reverse_imports: dict[str, set[str]] = field(default_factory=dict)

    @classmethod
    def build(cls, repo_root: pathlib.Path, scan_dirs: Sequence[str] = ("freetalon", "scripts", "tests")) -> "RepoImportGraph":
        graph = cls()
        py_files: list[tuple[str, pathlib.Path]] = []
        for d in scan_dirs:
            base = repo_root / d
            if not base.exists():
                continue
            for p in sorted(base.rglob("*.py")):
                if "__pycache__" in p.parts:
                    continue
                rel = _norm_rel(str(p.relative_to(repo_root)))
                py_files.append((rel, p))
                mod = path_to_module(rel)
                if mod:
                    graph.module_to_path[mod] = rel

        for rel, p in py_files:
            cur_mod = path_to_module(rel)
            raw_imports = _extract_imported_modules(p, cur_mod)
            resolved: set[str] = set()
            for imp in raw_imports:
                if imp in graph.module_to_path:
                    resolved.add(graph.module_to_path[imp])
                    continue
                # Match parent package/module when importing a symbol from a module.
                parts = imp.split(".")
                while len(parts) > 1:
                    parts.pop()
                    candidate = ".".join(parts)
                    if candidate in graph.module_to_path:
                        resolved.add(graph.module_to_path[candidate])
                        break
            resolved.discard(rel)
            graph.path_to_imports[rel] = resolved
            for target in resolved:
                graph.reverse_imports.setdefault(target, set()).add(rel)

        return graph

    def transitive_reverse_importers(self, rel_path: str, max_depth: int = 4) -> set[str]:
        seen: set[str] = set()
        frontier: set[str] = {_norm_rel(rel_path)}
        for _ in range(max_depth):
            next_frontier: set[str] = set()
            for cur in frontier:
                for rev in self.reverse_imports.get(cur, ()):
                    if rev not in seen and rev != _norm_rel(rel_path):
                        seen.add(rev)
                        next_frontier.add(rev)
            if not next_frontier:
                break
            frontier = next_frontier
        return seen


def select_scoped_tests(
    repo_root: pathlib.Path,
    changed_files: Iterable[str],
    graph: RepoImportGraph,
) -> tuple[str, ...]:
    test_paths: set[str] = set()
    all_test_files = sorted(
        _norm_rel(str(p.relative_to(repo_root)))
        for p in (repo_root / "tests").rglob("test_*.py")
        if "__pycache__" not in p.parts
    ) if (repo_root / "tests").exists() else []

    for raw in changed_files:
        rel = _norm_rel(raw)
        if rel.startswith("tests/") and rel.endswith(".py") and pathlib.Path(rel).name.startswith("test_"):
            test_paths.add(rel)
            continue

        for rev in graph.transitive_reverse_importers(rel):
            if rev.startswith("tests/") and pathlib.Path(rev).name.startswith("test_"):
                test_paths.add(rev)

        stem = pathlib.Path(rel).stem
        if stem and stem != "__init__":
            expected_name = f"test_{stem}.py"
            for tf in all_test_files:
                if pathlib.Path(tf).name == expected_name:
                    test_paths.add(tf)

    modules = sorted(m for p in test_paths if (m := path_to_module(p)) is not None)
    return tuple(modules)


def classify_change(
    repo_root: pathlib.Path,
    changed_files: Sequence[str],
    added_files: Sequence[str] = (),
    graph: RepoImportGraph | None = None,
) -> ClassificationReport:
    norm_changed = tuple(sorted({_norm_rel(p) for p in changed_files if p.strip()}))
    norm_added = tuple(sorted({_norm_rel(p) for p in added_files if p.strip()}))
    added_set = set(norm_added)

    if graph is None:
        graph = RepoImportGraph.build(repo_root)

    file_verdicts: list[FileVerdict] = []
    coupling_reasons: list[str] = []

    for rel in norm_changed:
        if is_shared_machinery_path(rel):
            reason = f"touches shared/coupled machinery ({rel})"
            file_verdicts.append(FileVerdict(rel, BATCH_GATE_COUPLED, reason))
            coupling_reasons.append(reason)
            continue

        if rel.startswith("docs/") or rel.endswith(DOC_SUFFIXES):
            file_verdicts.append(FileVerdict(rel, FAST_PATH_ISOLATED, "documentation-only file"))
            continue

        if rel.startswith("tests/"):
            file_verdicts.append(FileVerdict(rel, FAST_PATH_ISOLATED, "test file"))
            continue

        rev_all = graph.transitive_reverse_importers(rel)
        rev_shared = tuple(sorted(r for r in rev_all if is_shared_machinery_path(r)))
        if rev_shared:
            reason = f"{rel} is reverse-imported by shared machinery: {', '.join(rev_shared[:3])}"
            file_verdicts.append(
                FileVerdict(rel, BATCH_GATE_COUPLED, reason, reverse_importers_in_shared=rev_shared)
            )
            coupling_reasons.append(reason)
            continue

        if rel in added_set:
            file_verdicts.append(FileVerdict(rel, FAST_PATH_ISOLATED, "new additive module with zero shared reverse-importers"))
        else:
            file_verdicts.append(FileVerdict(rel, FAST_PATH_ISOLATED, "isolated leaf module with zero shared reverse-importers"))

    overall = BATCH_GATE_COUPLED if coupling_reasons else FAST_PATH_ISOLATED
    scoped_tests = select_scoped_tests(repo_root, norm_changed, graph)
    cmd = ("python3", "-W", "error", "-m", "unittest", *scoped_tests) if scoped_tests else ()

    return ClassificationReport(
        verdict=overall,
        changed_files=norm_changed,
        added_files=norm_added,
        file_verdicts=tuple(file_verdicts),
        scoped_test_modules=scoped_tests,
        scoped_unittest_command=cmd,
        coupling_reasons=tuple(coupling_reasons),
    )


def audit_test_coupling(repo_root: pathlib.Path) -> tuple[CouplingHazard, ...]:
    """Scan tests/ for common shared-state hazards that break test isolation."""
    tests_dir = repo_root / "tests"
    if not tests_dir.exists():
        return ()

    hazards: list[CouplingHazard] = []
    for py_path in sorted(tests_dir.rglob("test_*.py")):
        if "__pycache__" in py_path.parts:
            continue
        rel = _norm_rel(str(py_path.relative_to(repo_root)))
        try:
            source = py_path.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=str(py_path))
        except (OSError, SyntaxError, UnicodeDecodeError):
            continue

        has_cleanup_guard = any(
            token in source
            for token in ("patch.dict", "addCleanup", "tearDown", "monkeypatch")
        )

        for node in ast.walk(tree):
            # Flag direct os.environ[...] = ... mutations when no cleanup guard exists.
            if (
                isinstance(node, ast.Assign)
                and not has_cleanup_guard
                and any(
                    isinstance(t, ast.Subscript)
                    and isinstance(t.value, ast.Attribute)
                    and isinstance(t.value.value, ast.Name)
                    and t.value.value.id == "os"
                    and t.value.attr == "environ"
                    for t in node.targets
                )
            ):
                hazards.append(
                    CouplingHazard(
                        path=rel,
                        line=node.lineno,
                        kind="uncleaned_env_mutation",
                        detail="Direct os.environ[...] assignment without patch.dict/addCleanup/tearDown",
                    )
                )
            # Flag hardcoded /tmp/<fixed> string literals in tests.
            elif (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and node.value.startswith("/tmp/")
                and len(node.value) > 5
            ):
                hazards.append(
                    CouplingHazard(
                        path=rel,
                        line=node.lineno,
                        kind="hardcoded_tmp_path",
                        detail=f"Hardcoded shared /tmp path literal: {node.value!r}",
                    )
                )

    return tuple(hazards)


def _git_diff_files(repo_root: pathlib.Path, diff_spec: str) -> tuple[list[str], list[str]]:
    proc = subprocess.run(
        ["git", "diff", "--name-status", diff_spec],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        check=True,
    )
    changed: list[str] = []
    added: list[str] = []
    for line in proc.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        status = parts[0].strip()
        path = parts[-1].strip()
        if not path:
            continue
        changed.append(path)
        if status.startswith("A"):
            added.append(path)
    return changed, added


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="ASK-4 fast-path PR classifier, scoped-test selector, and coupling auditor."
    )
    parser.add_argument("--repo-root", default=".", help="Repository root directory (default: .)")
    parser.add_argument("--files", nargs="*", default=[], help="Changed file paths relative to repo root")
    parser.add_argument("--added-files", nargs="*", default=[], help="Newly added file paths")
    parser.add_argument("--git-diff", default="", help="Optional git diff range (e.g. origin/main...HEAD)")
    parser.add_argument("--audit-coupling", action="store_true", help="Scan tests/ for shared-state hazards")
    parser.add_argument("--enforce-fast-path", action="store_true", help="Exit 2 if verdict is BATCH_GATE_COUPLED")
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    repo_root = pathlib.Path(args.repo_root).resolve()

    changed = list(args.files)
    added = list(args.added_files)
    if args.git_diff:
        diff_changed, diff_added = _git_diff_files(repo_root, args.git_diff)
        changed.extend(diff_changed)
        added.extend(diff_added)

    payload: dict[str, object] = {}
    verdict = FAST_PATH_ISOLATED

    if changed:
        report = classify_change(repo_root, changed, added_files=added)
        verdict = report.verdict
        payload["classification"] = report.to_dict()

    if args.audit_coupling:
        hazards = audit_test_coupling(repo_root)
        payload["coupling_hazards"] = [asdict(h) for h in hazards]

    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        if "classification" in payload:
            cls = payload["classification"]
            print(f"VERDICT: {cls['verdict']}")
            if cls["scoped_unittest_command"]:
                print("SCOPED_CMD:", " ".join(cls["scoped_unittest_command"]))
            for reason in cls["coupling_reasons"]:
                print(f"COUPLING: {reason}")
        if "coupling_hazards" in payload:
            hz = payload["coupling_hazards"]
            print(f"COUPLING_HAZARDS: {len(hz)}")
            for h in hz:
                print(f"  {h['path']}:{h['line']} [{h['kind']}] {h['detail']}")

    if args.enforce_fast_path and verdict == BATCH_GATE_COUPLED:
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
