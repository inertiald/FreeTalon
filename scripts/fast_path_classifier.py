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

# Shared dispatcher entrypoints whose function-local lazy imports of a leaf
# subcommand module do not couple that leaf module into BATCH_GATE_COUPLED
# (the dispatcher's own tests are still pulled into scoped_test_modules).
LAZY_DISPATCHER_SHARED_PATHS: tuple[str, ...] = (
    "freetalon/cli.py",
)

DOC_SUFFIXES: tuple[str, ...] = (".md", ".rst", ".txt")


@dataclass(frozen=True)
class FileVerdict:
    path: str
    classification: str
    reason: str
    reverse_importers_in_shared: tuple[str, ...] = ()
    lazy_dispatcher_importers: tuple[str, ...] = ()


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
    severity: str = "high"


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


def _collect_import_names(node: ast.AST, pkg_parts: list[str], target: set[str]) -> None:
    if isinstance(node, ast.Import):
        for alias in node.names:
            if alias.name:
                target.add(alias.name)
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
            target.add(base)
            for alias in node.names:
                if alias.name and alias.name != "*":
                    target.add(f"{base}.{alias.name}")


def _extract_imported_modules_split(
    py_path: pathlib.Path, current_module: str | None
) -> tuple[set[str], set[str]]:
    """Return ``(eager_imports, lazy_imports)`` for a Python module.

    Imports inside ``def`` / ``async def`` bodies are classified as lazy;
    all module-level (and class-body) imports are classified as eager.
    """
    try:
        source = py_path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(py_path))
    except (OSError, SyntaxError, UnicodeDecodeError):
        return set(), set()

    eager: set[str] = set()
    lazy: set[str] = set()
    pkg_parts = current_module.split(".")[:-1] if current_module else []

    def _walk(node: ast.AST, in_func: bool) -> None:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            _collect_import_names(node, pkg_parts, lazy if in_func else eager)
            return
        next_in_func = in_func or isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        for child in ast.iter_child_nodes(node):
            _walk(child, next_in_func)

    _walk(tree, False)
    return eager, lazy


def _extract_imported_modules(py_path: pathlib.Path, current_module: str | None) -> set[str]:
    eager, lazy = _extract_imported_modules_split(py_path, current_module)
    return eager | lazy


def _is_lazy_dispatcher_path(rel_path: str) -> bool:
    rel = _norm_rel(rel_path)
    return rel in LAZY_DISPATCHER_SHARED_PATHS


@dataclass
class RepoImportGraph:
    module_to_path: dict[str, str] = field(default_factory=dict)
    path_to_imports: dict[str, set[str]] = field(default_factory=dict)
    reverse_imports: dict[str, set[str]] = field(default_factory=dict)
    path_to_eager_imports: dict[str, set[str]] = field(default_factory=dict)
    eager_reverse_imports: dict[str, set[str]] = field(default_factory=dict)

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

        def _resolve(raw_imports: set[str], self_rel: str) -> set[str]:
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
            resolved.discard(self_rel)
            return resolved

        for rel, p in py_files:
            cur_mod = path_to_module(rel)
            raw_eager, raw_lazy = _extract_imported_modules_split(p, cur_mod)
            resolved_eager = _resolve(raw_eager, rel)
            resolved_all = resolved_eager | _resolve(raw_lazy, rel)
            graph.path_to_eager_imports[rel] = resolved_eager
            graph.path_to_imports[rel] = resolved_all
            for target in resolved_all:
                graph.reverse_imports.setdefault(target, set()).add(rel)
            for target in resolved_eager:
                graph.eager_reverse_imports.setdefault(target, set()).add(rel)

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

    def transitive_coupling_reverse_importers(
        self, rel_path: str, max_depth: int = 4
    ) -> tuple[set[str], set[str]]:
        """Return ``(coupled_importers, lazy_dispatcher_importers)``.

        Skips edges whose target is in ``LAZY_DISPATCHER_SHARED_PATHS`` and
        only imports the source lazily inside a function body (e.g.
        ``freetalon/cli.py`` lazily dispatching ``freetalon/fleet/ops_cli.py``
        inside ``cmd_ops``). All other shared-machinery importers—and any eager
        import from a dispatcher—still propagate as coupled.
        """
        norm = _norm_rel(rel_path)
        seen: set[str] = set()
        lazy_dispatchers: set[str] = set()
        frontier: set[str] = {norm}
        for _ in range(max_depth):
            next_frontier: set[str] = set()
            for cur in frontier:
                eager_revs = self.eager_reverse_imports.get(cur, ())
                for rev in self.reverse_imports.get(cur, ()):
                    if rev == norm:
                        continue
                    if _is_lazy_dispatcher_path(rev) and rev not in eager_revs:
                        lazy_dispatchers.add(rev)
                        continue
                    if rev not in seen:
                        seen.add(rev)
                        next_frontier.add(rev)
            if not next_frontier:
                break
            frontier = next_frontier
        lazy_dispatchers.difference_update(seen)
        return seen, lazy_dispatchers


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

        rev_coupled, rev_lazy_dispatchers = graph.transitive_coupling_reverse_importers(rel)
        rev_shared = tuple(sorted(r for r in rev_coupled if is_shared_machinery_path(r)))
        lazy_disp = tuple(sorted(rev_lazy_dispatchers))
        if rev_shared:
            reason = f"{rel} is reverse-imported by shared machinery: {', '.join(rev_shared[:3])}"
            file_verdicts.append(
                FileVerdict(
                    rel,
                    BATCH_GATE_COUPLED,
                    reason,
                    reverse_importers_in_shared=rev_shared,
                    lazy_dispatcher_importers=lazy_disp,
                )
            )
            coupling_reasons.append(reason)
            continue

        if lazy_disp:
            disp_str = ", ".join(lazy_disp[:3])
            reason = f"isolated leaf module (lazy-dispatched by {disp_str}; scoped tests cover dispatcher)"
            file_verdicts.append(
                FileVerdict(
                    rel,
                    FAST_PATH_ISOLATED,
                    reason,
                    lazy_dispatcher_importers=lazy_disp,
                )
            )
        elif rel in added_set:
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


_FS_IO_CALL_NAMES: frozenset[str] = frozenset(
    {
        "open",
        "Path",
        "PosixPath",
        "WindowsPath",
    }
)

_FS_IO_ATTR_CALLS: frozenset[tuple[str, str]] = frozenset(
    {
        ("os", "makedirs"),
        ("os", "mkdir"),
        ("os", "remove"),
        ("os", "unlink"),
        ("os", "rename"),
        ("os", "replace"),
        ("os", "chmod"),
        ("shutil", "rmtree"),
        ("shutil", "copy"),
        ("shutil", "copy2"),
        ("shutil", "copyfile"),
        ("shutil", "copytree"),
        ("shutil", "move"),
        ("sqlite3", "connect"),
        ("pathlib", "Path"),
    }
)

_SEVERITY_ORDER: dict[str, int] = {"low": 0, "high": 1}

_NET_BIND_CALL_NAMES: frozenset[str] = frozenset(
    {
        "GossipService",
        "HTTPServer",
        "ThreadingHTTPServer",
        "TCPServer",
        "UDPServer",
        "NodeConsole",
        "start_server",
        "create_server",
        "run_server",
        "serve_forever",
    }
)

_ADDR_TUPLE_SERVER_NAMES: frozenset[str] = frozenset(
    {
        "HTTPServer",
        "ThreadingHTTPServer",
        "TCPServer",
        "UDPServer",
    }
)

_PORT_KW_NAMES: frozenset[str] = frozenset(
    {
        "port",
        "listen_port",
        "udp_port",
        "tcp_port",
        "bind_port",
    }
)


def _static_port_value(node: ast.AST) -> int | None:
    if isinstance(node, ast.Constant) and type(node.value) is int and 1024 <= node.value <= 65535:
        return node.value
    return None


def _addr_tuple_static_port(node: ast.AST) -> int | None:
    if isinstance(node, (ast.Tuple, ast.List)) and len(node.elts) == 2:
        return _static_port_value(node.elts[1])
    return None


def _extract_static_port_from_call(call: ast.Call) -> tuple[str, int] | None:
    """Return ``(call_label, port)`` if ``call`` binds a hardcoded non-zero port."""
    fn = call.func
    if isinstance(fn, ast.Attribute):
        name = fn.attr
    elif isinstance(fn, ast.Name):
        name = fn.id
    else:
        return None

    if name == "bind" and call.args:
        port = _addr_tuple_static_port(call.args[0])
        if port is not None:
            return "bind", port

    if name in _NET_BIND_CALL_NAMES:
        if name in _ADDR_TUPLE_SERVER_NAMES and call.args:
            port = _addr_tuple_static_port(call.args[0])
            if port is not None:
                return name, port
        for kw in call.keywords:
            if kw.arg in _PORT_KW_NAMES:
                port = _static_port_value(kw.value)
                if port is not None:
                    return f"{name}({kw.arg}=...)", port
    return None


def _is_attr_pair(node: ast.AST, obj_name: str, attr_name: str) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == obj_name
        and node.attr == attr_name
    )


def _is_os_environ_subscript(node: ast.AST) -> bool:
    return isinstance(node, ast.Subscript) and _is_attr_pair(node.value, "os", "environ")


_SYS_PATH_MUTATORS: frozenset[str] = frozenset(
    {"insert", "append", "extend", "pop", "remove", "clear", "reverse", "sort"}
)


def _is_sys_modules_subscript(node: ast.AST) -> bool:
    return isinstance(node, ast.Subscript) and _is_attr_pair(node.value, "sys", "modules")


def _is_sys_path_subscript(node: ast.AST) -> bool:
    return isinstance(node, ast.Subscript) and _is_attr_pair(node.value, "sys", "path")


def _is_sys_path_mutator_call(call: ast.Call) -> str | None:
    fn = call.func
    if (
        isinstance(fn, ast.Attribute)
        and fn.attr in _SYS_PATH_MUTATORS
        and _is_attr_pair(fn.value, "sys", "path")
    ):
        return fn.attr
    return None


def _is_urlopen_func(fn: ast.AST) -> bool:
    if isinstance(fn, ast.Name) and fn.id == "urlopen":
        return True
    if isinstance(fn, ast.Attribute) and fn.attr == "urlopen":
        val = fn.value
        if isinstance(val, ast.Name) and val.id == "request":
            return True
        if _is_attr_pair(val, "urllib", "request"):
            return True
    return False


def _is_unbounded_urlopen_call(call: ast.Call) -> bool:
    """Return True if call is urlopen(...) without a non-None timeout."""
    if not _is_urlopen_func(call.func):
        return False
    # Conservatively allow dynamic **kwargs wrappers.
    if any(kw.arg is None for kw in call.keywords):
        return False
    for kw in call.keywords:
        if kw.arg == "timeout":
            return isinstance(kw.value, ast.Constant) and kw.value.value is None
    if len(call.args) >= 3:
        third = call.args[2]
        return isinstance(third, ast.Constant) and third.value is None
    return True


def _patch_dict_target(item: ast.withitem) -> str | None:
    """Return 'env', 'sys_modules', or 'sys_path' if withitem scopes that global."""
    ctx = item.context_expr
    if not isinstance(ctx, ast.Call):
        return None
    func = ctx.func
    is_patch_dict = (
        isinstance(func, ast.Attribute) and func.attr == "dict"
    ) or (isinstance(func, ast.Name) and func.id == "patch_dict")
    if is_patch_dict and ctx.args:
        first = ctx.args[0]
        if _is_attr_pair(first, "os", "environ"):
            return "env"
        if _is_attr_pair(first, "sys", "modules"):
            return "sys_modules"
        if isinstance(first, ast.Constant) and isinstance(first.value, str):
            if first.value == "os.environ":
                return "env"
            if first.value == "sys.modules":
                return "sys_modules"
        return None

    # Recognize mock.patch.object(sys, "path", ...) and mock.patch("sys.path", ...)
    is_patch_object = isinstance(func, ast.Attribute) and func.attr == "object"
    if (
        is_patch_object
        and len(ctx.args) >= 2
        and isinstance(ctx.args[0], ast.Name)
        and ctx.args[0].id == "sys"
        and isinstance(ctx.args[1], ast.Constant)
        and ctx.args[1].value == "path"
    ):
        return "sys_path"
    is_patch_call = (
        (isinstance(func, ast.Attribute) and func.attr == "patch")
        or (isinstance(func, ast.Name) and func.id == "patch")
    )
    if (
        is_patch_call
        and ctx.args
        and isinstance(ctx.args[0], ast.Constant)
        and ctx.args[0].value == "sys.path"
    ):
        return "sys_path"
    return None


def _is_fs_io_call(call: ast.Call) -> bool:
    func = call.func
    if isinstance(func, ast.Name) and func.id in _FS_IO_CALL_NAMES:
        return True
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
        return (func.value.id, func.attr) in _FS_IO_ATTR_CALLS
    return False


def _func_has_local_guards(func_node: ast.FunctionDef | ast.AsyncFunctionDef) -> tuple[bool, bool]:
    """Return (has_cleanup_or_monkeypatch, has_rmtree) within a single function body."""
    arg_names = {
        a.arg
        for a in (
            list(func_node.args.posonlyargs)
            + list(func_node.args.args)
            + list(func_node.args.kwonlyargs)
        )
    }
    has_cleanup = "monkeypatch" in arg_names
    has_rmtree = False
    for child in ast.walk(func_node):
        if isinstance(child, ast.Call):
            fn = child.func
            if isinstance(fn, ast.Attribute):
                if fn.attr == "addCleanup":
                    has_cleanup = True
                elif fn.attr == "rmtree":
                    has_rmtree = True
            elif isinstance(fn, ast.Name):
                if fn.id == "addCleanup":
                    has_cleanup = True
                elif fn.id == "rmtree":
                    has_rmtree = True
    return has_cleanup, has_rmtree


class _TestCouplingVisitor(ast.NodeVisitor):
    """Scope-aware AST scanner for shared-state hazards in test modules."""

    def __init__(self, rel_path: str, module_has_teardown: bool) -> None:
        self.rel_path = rel_path
        self.module_has_teardown = module_has_teardown
        self.hazards: list[CouplingHazard] = []
        self._class_teardown_stack: list[bool] = []
        self._func_guard_stack: list[tuple[bool, bool]] = []
        self._patch_env_depth = 0
        self._patch_sys_modules_depth = 0
        self._patch_sys_path_depth = 0
        self._try_finally_depth = 0
        self._fs_io_depth = 0

    def _class_has_teardown(self) -> bool:
        return bool(self._class_teardown_stack and self._class_teardown_stack[-1])

    def _in_func(self) -> bool:
        return bool(self._func_guard_stack)

    def _func_has_cleanup(self) -> bool:
        return bool(self._func_guard_stack and self._func_guard_stack[-1][0])

    def _func_has_rmtree(self) -> bool:
        return bool(self._func_guard_stack and self._func_guard_stack[-1][1])

    def _env_guarded(self) -> bool:
        return (
            self._patch_env_depth > 0
            or self._try_finally_depth > 0
            or self._func_has_cleanup()
            or self._class_has_teardown()
            or (self.module_has_teardown and not self._class_teardown_stack)
        )

    def _sys_modules_guarded(self) -> bool:
        return (
            self._patch_sys_modules_depth > 0
            or self._try_finally_depth > 0
            or self._func_has_cleanup()
            or self._class_has_teardown()
            or self.module_has_teardown
        )

    def _sys_path_guarded(self) -> bool:
        return (
            self._patch_sys_path_depth > 0
            or self._try_finally_depth > 0
            or self._func_has_cleanup()
            or self._class_has_teardown()
            or self.module_has_teardown
        )

    def _mkdtemp_guarded(self) -> bool:
        return (
            self._try_finally_depth > 0
            or self._func_has_cleanup()
            or self._func_has_rmtree()
            or self._class_has_teardown()
            or self.module_has_teardown
        )

    def _chdir_guarded(self) -> bool:
        return (
            self._try_finally_depth > 0
            or self._func_has_cleanup()
            or self._class_has_teardown()
        )

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        has_td = any(
            isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef))
            and stmt.name in ("tearDown", "tearDownClass")
            for stmt in node.body
        )
        self._class_teardown_stack.append(has_td)
        self.generic_visit(node)
        self._class_teardown_stack.pop()

    def _visit_func(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        guards = _func_has_local_guards(node)
        self._func_guard_stack.append(guards)
        self.generic_visit(node)
        self._func_guard_stack.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_func(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_func(node)

    def visit_With(self, node: ast.With) -> None:
        env_inc = 0
        sys_inc = 0
        sys_path_inc = 0
        for item in node.items:
            self.visit(item)
            target = _patch_dict_target(item)
            if target == "env":
                env_inc += 1
            elif target == "sys_modules":
                sys_inc += 1
            elif target == "sys_path":
                sys_path_inc += 1
        self._patch_env_depth += env_inc
        self._patch_sys_modules_depth += sys_inc
        self._patch_sys_path_depth += sys_path_inc
        try:
            for stmt in node.body:
                self.visit(stmt)
        finally:
            self._patch_env_depth -= env_inc
            self._patch_sys_modules_depth -= sys_inc
            self._patch_sys_path_depth -= sys_path_inc

    def visit_Try(self, node: ast.Try) -> None:
        has_finally = bool(node.finalbody)
        if has_finally:
            self._try_finally_depth += 1
        try:
            for stmt in node.body:
                self.visit(stmt)
            for handler in node.handlers:
                self.visit(handler)
            for stmt in node.orelse:
                self.visit(stmt)
            for stmt in node.finalbody:
                self.visit(stmt)
        finally:
            if has_finally:
                self._try_finally_depth -= 1

    def visit_Assign(self, node: ast.Assign) -> None:
        if not self._env_guarded() and any(_is_os_environ_subscript(t) for t in node.targets):
            self.hazards.append(
                CouplingHazard(
                    path=self.rel_path,
                    line=node.lineno,
                    kind="uncleaned_env_mutation",
                    detail="Direct os.environ[...] assignment without scoped patch.dict/try-finally/addCleanup/tearDown",
                    severity="high",
                )
            )
        if not self._sys_modules_guarded() and any(_is_sys_modules_subscript(t) for t in node.targets):
            self.hazards.append(
                CouplingHazard(
                    path=self.rel_path,
                    line=node.lineno,
                    kind="uncleaned_sys_modules",
                    detail="Direct sys.modules[...] assignment without scoped patch.dict/try-finally/addCleanup/tearDown",
                    severity="high",
                )
            )
        if (
            self._in_func()
            and not self._sys_path_guarded()
            and any(_is_sys_path_subscript(t) for t in node.targets)
        ):
            self.hazards.append(
                CouplingHazard(
                    path=self.rel_path,
                    line=node.lineno,
                    kind="uncleaned_sys_path",
                    detail="Direct sys.path[...] assignment inside function without scoped patch.object/try-finally/addCleanup/tearDown",
                    severity="high",
                )
            )
        self.generic_visit(node)

    def visit_Delete(self, node: ast.Delete) -> None:
        if not self._env_guarded() and any(_is_os_environ_subscript(t) for t in node.targets):
            self.hazards.append(
                CouplingHazard(
                    path=self.rel_path,
                    line=node.lineno,
                    kind="uncleaned_env_mutation",
                    detail="Direct del os.environ[...] without scoped patch.dict/try-finally/addCleanup/tearDown",
                    severity="high",
                )
            )
        if (
            self._in_func()
            and not self._sys_path_guarded()
            and any(_is_sys_path_subscript(t) for t in node.targets)
        ):
            self.hazards.append(
                CouplingHazard(
                    path=self.rel_path,
                    line=node.lineno,
                    kind="uncleaned_sys_path",
                    detail="Direct del sys.path[...] inside function without scoped patch.object/try-finally/addCleanup/tearDown",
                    severity="high",
                )
            )
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        fn = node.func
        sys_path_mut = _is_sys_path_mutator_call(node)
        if (
            not self._env_guarded()
            and isinstance(fn, ast.Attribute)
            and fn.attr in ("setdefault", "update", "clear")
            and _is_attr_pair(fn.value, "os", "environ")
        ):
            self.hazards.append(
                CouplingHazard(
                    path=self.rel_path,
                    line=node.lineno,
                    kind="uncleaned_env_mutation",
                    detail=f"Direct os.environ.{fn.attr}(...) without scoped patch.dict/try-finally/addCleanup/tearDown",
                    severity="high",
                )
            )
        elif (
            sys_path_mut is not None
            and self._in_func()
            and not self._sys_path_guarded()
        ):
            self.hazards.append(
                CouplingHazard(
                    path=self.rel_path,
                    line=node.lineno,
                    kind="uncleaned_sys_path",
                    detail=f"Direct sys.path.{sys_path_mut}(...) inside function without scoped patch.object/try-finally/addCleanup/tearDown",
                    severity="high",
                )
            )
        elif not self._mkdtemp_guarded() and (
            _is_attr_pair(fn, "tempfile", "mkdtemp")
            or (isinstance(fn, ast.Name) and fn.id == "mkdtemp")
        ):
            self.hazards.append(
                CouplingHazard(
                    path=self.rel_path,
                    line=node.lineno,
                    kind="uncleaned_mkdtemp",
                    detail="tempfile.mkdtemp() without rmtree/try-finally/addCleanup/tearDown (use TemporaryDirectory)",
                    severity="high",
                )
            )
        elif not self._chdir_guarded() and _is_attr_pair(fn, "os", "chdir"):
            self.hazards.append(
                CouplingHazard(
                    path=self.rel_path,
                    line=node.lineno,
                    kind="uncleaned_chdir",
                    detail="os.chdir(...) without scoped try-finally/addCleanup/tearDown restoration",
                    severity="high",
                )
            )

        static_port = _extract_static_port_from_call(node)
        if static_port is not None:
            call_label, port_num = static_port
            self.hazards.append(
                CouplingHazard(
                    path=self.rel_path,
                    line=node.lineno,
                    kind="hardcoded_static_port",
                    detail=f"Hardcoded static port {port_num} in {call_label}; use ephemeral port 0 or free-port helper",
                    severity="high",
                )
            )

        if _is_unbounded_urlopen_call(node):
            self.hazards.append(
                CouplingHazard(
                    path=self.rel_path,
                    line=node.lineno,
                    kind="unbounded_urlopen",
                    detail="urlopen(...) without explicit non-None timeout=; pass timeout=<seconds> to prevent CI hangs",
                    severity="high",
                )
            )

        is_io = _is_fs_io_call(node)
        if is_io:
            self._fs_io_depth += 1
        try:
            self.generic_visit(node)
        finally:
            if is_io:
                self._fs_io_depth -= 1

    def visit_Constant(self, node: ast.Constant) -> None:
        if (
            isinstance(node.value, str)
            and node.value.startswith("/tmp/")
            and len(node.value) > 5
        ):
            sev = "high" if self._fs_io_depth > 0 else "low"
            detail = (
                f"Hardcoded shared /tmp path in filesystem I/O call: {node.value!r}"
                if sev == "high"
                else f"Hardcoded shared /tmp path literal: {node.value!r}"
            )
            self.hazards.append(
                CouplingHazard(
                    path=self.rel_path,
                    line=node.lineno,
                    kind="hardcoded_tmp_path",
                    detail=detail,
                    severity=sev,
                )
            )


def audit_test_coupling(
    repo_root: pathlib.Path,
    paths: Sequence[str] | None = None,
    min_severity: str = "low",
) -> tuple[CouplingHazard, ...]:
    """Scan tests/ (or explicit test file paths) for shared-state isolation hazards."""
    if min_severity not in _SEVERITY_ORDER:
        raise ValueError(f"Unsupported min_severity {min_severity!r}; expected 'low' or 'high'")
    threshold = _SEVERITY_ORDER[min_severity]

    if paths is not None:
        candidates: list[pathlib.Path] = []
        for raw in sorted({_norm_rel(p) for p in paths if p.strip()}):
            if not raw.endswith(".py") or not raw.startswith("tests/"):
                continue
            cand = repo_root / raw
            if cand.is_file() and "__pycache__" not in cand.parts:
                candidates.append(cand)
    else:
        tests_dir = repo_root / "tests"
        if not tests_dir.exists():
            return ()
        candidates = [
            p for p in sorted(tests_dir.rglob("test_*.py")) if "__pycache__" not in p.parts
        ]

    hazards: list[CouplingHazard] = []
    for py_path in candidates:
        rel = _norm_rel(str(py_path.relative_to(repo_root)))
        try:
            source = py_path.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=str(py_path))
        except (OSError, SyntaxError, UnicodeDecodeError):
            continue

        module_has_teardown = any(
            isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef))
            and stmt.name == "tearDownModule"
            for stmt in tree.body
        )
        visitor = _TestCouplingVisitor(rel, module_has_teardown)
        visitor.visit(tree)
        for h in visitor.hazards:
            if _SEVERITY_ORDER.get(h.severity, 1) >= threshold:
                hazards.append(h)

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
    parser.add_argument(
        "--audit-changed-only",
        action="store_true",
        help="When --audit-coupling is set, scan only changed test files from --files/--git-diff",
    )
    parser.add_argument(
        "--min-severity",
        choices=("low", "high"),
        default="low",
        help="Minimum coupling hazard severity to report (default: low)",
    )
    parser.add_argument(
        "--fail-on-hazards",
        action="store_true",
        help="Exit 2 if --audit-coupling finds any hazards at or above --min-severity",
    )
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
    hazards_found: tuple[CouplingHazard, ...] = ()

    if changed:
        report = classify_change(repo_root, changed, added_files=added)
        verdict = report.verdict
        payload["classification"] = report.to_dict()

    if args.audit_coupling:
        audit_paths = changed if args.audit_changed_only else None
        hazards_found = audit_test_coupling(
            repo_root, paths=audit_paths, min_severity=args.min_severity
        )
        payload["coupling_hazards"] = [asdict(h) for h in hazards_found]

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
            high_n = sum(1 for h in hz if h.get("severity") == "high")
            low_n = len(hz) - high_n
            print(f"COUPLING_HAZARDS: {len(hz)} (high={high_n}, low={low_n})")
            for h in hz:
                print(f"  {h['path']}:{h['line']} [{h['kind']}:{h['severity']}] {h['detail']}")

    if args.enforce_fast_path and verdict == BATCH_GATE_COUPLED:
        return 2
    if args.fail_on_hazards and hazards_found:
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
