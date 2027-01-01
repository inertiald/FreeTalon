"""Automated layer-boundary classifier and AST import-leak auditor (INTAKE #22).

Operationalizes FreeTalon's standing layer rule ("product = generic mechanisms
only, projects = tenants; FreeTalon product_core source imports zero
project-specific terms") across repository Python modules using pure Python
stdlib (`ast`, `fnmatch`, `json`, `pathlib`).

Zero third-party dependencies and zero execution of scanned files.
"""

from __future__ import annotations

import argparse
import ast
import fnmatch
import json
import sys
from dataclasses import asdict, dataclass, field
from enum import Enum
from pathlib import Path
from typing import Iterable, Sequence


class ComponentClass(str, Enum):
    """Five-class FreeTalon component taxonomy plus explicit quarantine state."""

    PRODUCT_CORE = "product_core"
    ADAPTER = "adapter"
    WORKLOAD_ARTIFACT = "workload_artifact"
    OPERATOR_TOOLING = "operator_tooling"
    EXPERIMENT = "experiment"
    UNCLASSIFIED = "unclassified"


@dataclass(frozen=True)
class LayerRule:
    """Ordered path-matching rule assigning a component class with evidence."""

    pattern: str
    component_class: ComponentClass
    rationale: str


@dataclass(frozen=True)
class ClassificationResult:
    """Classification output for a single repository-relative path."""

    path: str
    component_class: ComponentClass
    matched_pattern: str | None
    rationale: str


@dataclass(frozen=True)
class LayerViolation:
    """A single layer-rule or disposition-rule violation."""

    path: str
    kind: str
    detail: str
    line: int | None = None
    source_class: str = ""
    target: str = ""


@dataclass
class LayerAuditReport:
    """Aggregate report returned by `audit_repository`."""

    repo_root: str
    files_scanned: int
    class_counts: dict[str, int] = field(default_factory=dict)
    classifications: list[ClassificationResult] = field(default_factory=list)
    violations: list[LayerViolation] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return len(self.violations) == 0

    def to_dict(self) -> dict[str, object]:
        return {
            "repo_root": self.repo_root,
            "files_scanned": self.files_scanned,
            "passed": self.passed,
            "class_counts": dict(self.class_counts),
            "violation_count": len(self.violations),
            "violations": [asdict(v) for v in self.violations],
            "classifications": [
                {
                    "path": c.path,
                    "component_class": c.component_class.value,
                    "matched_pattern": c.matched_pattern,
                    "rationale": c.rationale,
                }
                for c in self.classifications
            ],
        }

    def to_markdown(self) -> str:
        status = "PASS" if self.passed else "FAIL"
        lines = [
            f"# FreeTalon Layer-Boundary Audit ({status})",
            "",
            f"- **Files scanned:** `{self.files_scanned}`",
            f"- **Violations:** `{len(self.violations)}`",
            "",
            "## Inventory Counts",
            "",
            "| Class | Count |",
            "|---|---|",
        ]
        for cls in ComponentClass:
            count = self.class_counts.get(cls.value, 0)
            if count:
                lines.append(f"| `{cls.value}` | {count} |")
        if self.violations:
            lines.extend([
                "",
                "## Violations",
                "",
                "| Path | Kind | Line | Detail |",
                "|---|---|---:|---|",
            ])
            for v in self.violations:
                ln = str(v.line) if v.line is not None else "-"
                lines.append(f"| `{v.path}` | `{v.kind}` | {ln} | {v.detail} |")
        return "\n".join(lines) + "\n"


# Tenant / deployment-specific tokens forbidden in product_core import paths.
FORBIDDEN_TENANT_IMPORT_TOKENS: tuple[str, ...] = (
    "price_pull",
    "robinhood",
    "edgar",
    "nasdaq",
    "yahoo_finance",
    "yfinance",
    "polymarket",
    "kalshi",
    "inertiald",
    "stewbert",
    "seeker7",
    "seeker88",
    "muse_vm",
)

# Ordered most-specific first so adapters/tooling/experiments override
# broader package globs cleanly.
DEFAULT_INVENTORY_RULES: tuple[LayerRule, ...] = (
    # Vertical adapters inside freetalon/
    LayerRule(
        "freetalon/orchestrator/finance.py",
        ComponentClass.ADAPTER,
        "Worked-example paper-only finance vertical adapter",
    ),
    LayerRule(
        "freetalon/orchestrator/ecu.py",
        ComponentClass.ADAPTER,
        "Worked-example simulated ECU vertical adapter",
    ),
    LayerRule(
        "freetalon/content/*",
        ComponentClass.ADAPTER,
        "Media/video/photo content-generation vertical adapter",
    ),
    LayerRule(
        "freetalon/finance/*",
        ComponentClass.ADAPTER,
        "Finance-tenant deterministic episode & assessment adapter",
    ),
    LayerRule(
        "freetalon/osint/*",
        ComponentClass.ADAPTER,
        "OSINT feed discovery adapter",
    ),
    LayerRule(
        "freetalon/research/*",
        ComponentClass.ADAPTER,
        "Learned-model research pipeline adapter",
    ),
    # Experiments & calibration inside freetalon/
    LayerRule(
        "freetalon/orchestrator/calibration/*",
        ComponentClass.EXPERIMENT,
        "Gate calibration fixtures, mutations, and measurement runner",
    ),
    # Operator tooling inside freetalon/
    LayerRule(
        "freetalon/screening/*",
        ComponentClass.OPERATOR_TOOLING,
        "Model/release screening harness, holdout cohort, and thermal wrappers",
    ),
    # Product core packages
    LayerRule(
        "freetalon/orchestrator/*",
        ComponentClass.PRODUCT_CORE,
        "Generic autonomous loop, planner, judge, tool-loop, gates, and fleet-jobs core",
    ),
    LayerRule(
        "freetalon/fleet/*",
        ComponentClass.PRODUCT_CORE,
        "Generic fleet cluster quorum/config and switch drivers",
    ),
    LayerRule(
        "freetalon/pairing/*",
        ComponentClass.PRODUCT_CORE,
        "Generic node pairing, CHIRP gossip, signed bundles, and node console",
    ),
    LayerRule(
        "freetalon/provisioning/*",
        ComponentClass.PRODUCT_CORE,
        "Generic VLAN/PXE/autoinstall provisioning renderer and assets",
    ),
    LayerRule(
        "freetalon/recovery/*",
        ComponentClass.PRODUCT_CORE,
        "Generic node recovery, watchdogs, thermal envelopes, and integrity checks",
    ),
    LayerRule(
        "freetalon/installpath/*",
        ComponentClass.PRODUCT_CORE,
        "Generic QR bootstrap token server and install front-door",
    ),
    LayerRule(
        "freetalon/mesh/*",
        ComponentClass.PRODUCT_CORE,
        "Generic local mesh reconnaissance",
    ),
    LayerRule(
        "freetalon/browser_view/*",
        ComponentClass.PRODUCT_CORE,
        "Generic CDP browser screencast & Watch/Takeover viewer",
    ),
    LayerRule(
        "freetalon/computer_use/*",
        ComponentClass.PRODUCT_CORE,
        "Generic deterministic controls around computer-use models",
    ),
    LayerRule(
        "freetalon/storage/*",
        ComponentClass.PRODUCT_CORE,
        "Generic content-addressed storage domain & lineage manifest",
    ),
    LayerRule(
        "freetalon/runtime/*",
        ComponentClass.PRODUCT_CORE,
        "Generic unattended tenant project runtime supervisor",
    ),
    # Top-level freetalon/*.py modules (explicit list so new unreviewed files
    # land in UNCLASSIFIED under strict disposition rather than silently core)
    LayerRule(
        "freetalon/__init__.py",
        ComponentClass.PRODUCT_CORE,
        "FreeTalon package root",
    ),
    LayerRule(
        "freetalon/api.py",
        ComponentClass.PRODUCT_CORE,
        "Generic HTTP API routes",
    ),
    LayerRule(
        "freetalon/audit.py",
        ComponentClass.PRODUCT_CORE,
        "Generic audit logging",
    ),
    LayerRule(
        "freetalon/bootstrap.py",
        ComponentClass.PRODUCT_CORE,
        "Generic node bootstrap helper",
    ),
    LayerRule(
        "freetalon/cli.py",
        ComponentClass.PRODUCT_CORE,
        "Generic FreeTalon CLI entrypoint",
    ),
    LayerRule(
        "freetalon/config.py",
        ComponentClass.PRODUCT_CORE,
        "Generic runtime configuration",
    ),
    LayerRule(
        "freetalon/docker_manager.py",
        ComponentClass.PRODUCT_CORE,
        "Generic local container manager",
    ),
    LayerRule(
        "freetalon/hardware.py",
        ComponentClass.PRODUCT_CORE,
        "Generic local hardware capability probe",
    ),
    LayerRule(
        "freetalon/hive.py",
        ComponentClass.PRODUCT_CORE,
        "Generic local hive coordinator",
    ),
    LayerRule(
        "freetalon/inference.py",
        ComponentClass.PRODUCT_CORE,
        "Generic local inference client",
    ),
    LayerRule(
        "freetalon/jsonutil.py",
        ComponentClass.PRODUCT_CORE,
        "Generic JSON helpers",
    ),
    LayerRule(
        "freetalon/layer_boundary.py",
        ComponentClass.PRODUCT_CORE,
        "Generic layer-boundary classifier and import-leak auditor",
    ),
    LayerRule(
        "freetalon/model_fit.py",
        ComponentClass.PRODUCT_CORE,
        "Generic hardware-to-model sizing helper",
    ),
    LayerRule(
        "freetalon/security.py",
        ComponentClass.PRODUCT_CORE,
        "Generic local security & path validation helpers",
    ),
    LayerRule(
        "freetalon/training.py",
        ComponentClass.PRODUCT_CORE,
        "Generic local model training adapter interface",
    ),
    # Top-level repo entrypoints
    LayerRule("dashboard.py", ComponentClass.PRODUCT_CORE, "Product dashboard UI"),
    LayerRule("orchestrator.py", ComponentClass.PRODUCT_CORE, "Product orchestrator entrypoint"),
    LayerRule("installer.py", ComponentClass.PRODUCT_CORE, "Product installer"),
    LayerRule("resource_manager.py", ComponentClass.PRODUCT_CORE, "Product resource manager"),
    LayerRule("claw_browser.py", ComponentClass.PRODUCT_CORE, "Product browser claw"),
    # Scripts: experiments vs operator tooling
    LayerRule(
        "scripts/benchmark_hive.py",
        ComponentClass.EXPERIMENT,
        "Hive performance benchmark",
    ),
    LayerRule(
        "scripts/build_gate_calibration_fixtures.py",
        ComponentClass.EXPERIMENT,
        "Calibration fixture generator",
    ),
    LayerRule(
        "scripts/fleet_claw_proof.py",
        ComponentClass.EXPERIMENT,
        "Fleet claw proof runner",
    ),
    LayerRule(
        "scripts/fleet_exam_toolloop.py",
        ComponentClass.EXPERIMENT,
        "Fleet tool-loop exam runner",
    ),
    LayerRule(
        "scripts/*",
        ComponentClass.OPERATOR_TOOLING,
        "Operator release gates, screening drivers, and repo maintenance scripts",
    ),
)

# Classes that product_core is forbidden from importing.
_FORBIDDEN_CORE_TARGETS: frozenset[ComponentClass] = frozenset({
    ComponentClass.ADAPTER,
    ComponentClass.WORKLOAD_ARTIFACT,
    ComponentClass.OPERATOR_TOOLING,
    ComponentClass.EXPERIMENT,
})


def _normalize_rel_path(rel_path: str | Path) -> str:
    text = str(rel_path).replace("\\", "/").lstrip("./")
    while "//" in text:
        text = text.replace("//", "/")
    return text


def classify_path(
    rel_path: str | Path,
    rules: Sequence[LayerRule] = DEFAULT_INVENTORY_RULES,
) -> ClassificationResult:
    """Deterministically classify a repo-relative path against ordered rules."""
    norm = _normalize_rel_path(rel_path)
    for rule in rules:
        if fnmatch.fnmatch(norm, rule.pattern):
            return ClassificationResult(
                path=norm,
                component_class=rule.component_class,
                matched_pattern=rule.pattern,
                rationale=rule.rationale,
            )
    return ClassificationResult(
        path=norm,
        component_class=ComponentClass.UNCLASSIFIED,
        matched_pattern=None,
        rationale="No matching inventory rule; quarantined per disposition rule",
    )


def _module_to_candidate_paths(module_name: str) -> tuple[str, str]:
    rel = module_name.replace(".", "/")
    return f"{rel}.py", f"{rel}/__init__.py"


def _resolve_relative_import(rel_path: str, module: str | None, level: int) -> str:
    parts = _normalize_rel_path(rel_path).split("/")
    if parts and parts[-1].endswith(".py"):
        parts = parts[:-1]
    if level > 1:
        trim = level - 1
        parts = parts[:-trim] if trim <= len(parts) else []
    if module:
        parts = parts + module.split(".")
    return ".".join(p for p in parts if p)


def _extract_imports(tree: ast.AST, rel_path: str) -> list[tuple[int, str]]:
    """Return `(lineno, full_module_name)` for every import statement."""
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.append((node.lineno, alias.name))
        elif isinstance(node, ast.ImportFrom):
            if node.level and node.level > 0:
                base = _resolve_relative_import(rel_path, node.module, node.level)
                if base:
                    found.append((node.lineno, base))
                for alias in node.names:
                    if alias.name != "*":
                        sub = f"{base}.{alias.name}" if base else alias.name
                        found.append((node.lineno, sub))
            elif node.module:
                found.append((node.lineno, node.module))
                for alias in node.names:
                    if alias.name != "*":
                        found.append((node.lineno, f"{node.module}.{alias.name}"))
    return found


def _contains_forbidden_tenant_token(module_name: str) -> str | None:
    lowered = module_name.lower()
    segments = [seg for seg in lowered.split(".") if seg]
    for token in FORBIDDEN_TENANT_IMPORT_TOKENS:
        if token in segments or any(token in seg for seg in segments):
            return token
    return None


def scan_python_imports(
    source: str,
    rel_path: str | Path,
    *,
    rules: Sequence[LayerRule] = DEFAULT_INVENTORY_RULES,
    allow_core_imports: Iterable[str] = (),
) -> list[LayerViolation]:
    """Check one Python file's AST imports against layer-boundary rules."""
    norm = _normalize_rel_path(rel_path)
    src_cls = classify_path(norm, rules=rules).component_class
    violations: list[LayerViolation] = []

    try:
        tree = ast.parse(source, filename=norm)
    except SyntaxError as exc:
        violations.append(
            LayerViolation(
                path=norm,
                kind="syntax_error",
                detail=f"Unable to parse Python AST: {exc.msg}",
                line=exc.lineno,
                source_class=src_cls.value,
            )
        )
        return violations

    if src_cls != ComponentClass.PRODUCT_CORE:
        return violations

    allowed = set(allow_core_imports)
    seen_lines: set[tuple[int, str]] = set()
    for lineno, mod in _extract_imports(tree, norm):
        if mod in allowed:
            continue

        # 1. Check tenant-specific forbidden tokens in any import path
        bad_token = _contains_forbidden_tenant_token(mod)
        if bad_token is not None:
            key = (lineno, "tenant_term_import")
            if key not in seen_lines:
                seen_lines.add(key)
                violations.append(
                    LayerViolation(
                        path=norm,
                        kind="tenant_term_import",
                        detail=(
                            f"product_core imports tenant/deployment-specific "
                            f"module '{mod}' (matched token '{bad_token}')"
                        ),
                        line=lineno,
                        source_class=src_cls.value,
                        target=mod,
                    )
                )
            continue

        # 2. Check cross-layer internal freetalon.* / scripts.* imports
        if not (mod == "freetalon" or mod.startswith("freetalon.") or mod.startswith("scripts.")):
            continue

        cand_file, cand_pkg = _module_to_candidate_paths(mod)
        pkg_cls = classify_path(cand_pkg, rules=rules).component_class
        file_cls = classify_path(cand_file, rules=rules).component_class
        target_cls = pkg_cls if pkg_cls in _FORBIDDEN_CORE_TARGETS else file_cls

        if target_cls in _FORBIDDEN_CORE_TARGETS:
            key = (lineno, "cross_layer_import")
            if key not in seen_lines:
                seen_lines.add(key)
                violations.append(
                    LayerViolation(
                        path=norm,
                        kind="cross_layer_import",
                        detail=(
                            f"product_core must not import {target_cls.value} "
                            f"module '{mod}'"
                        ),
                        line=lineno,
                        source_class=src_cls.value,
                        target=mod,
                    )
                )
    return violations


def audit_repository(
    repo_root: str | Path,
    *,
    rules: Sequence[LayerRule] = DEFAULT_INVENTORY_RULES,
    strict_unclassified: bool = True,
    scan_dirs: Sequence[str] = ("freetalon", "scripts"),
    allow_core_imports: Iterable[str] = (),
) -> LayerAuditReport:
    """Audit all Python files under `scan_dirs` in `repo_root`."""
    root = Path(repo_root).resolve()
    classifications: list[ClassificationResult] = []
    violations: list[LayerViolation] = []
    counts: dict[str, int] = {cls.value: 0 for cls in ComponentClass}

    py_files: list[Path] = []
    for sub in scan_dirs:
        base = root / sub
        if base.is_dir():
            for p in sorted(base.rglob("*.py")):
                if "__pycache__" in p.parts:
                    continue
                py_files.append(p)

    for py_path in py_files:
        rel = _normalize_rel_path(py_path.relative_to(root))
        cls_res = classify_path(rel, rules=rules)
        classifications.append(cls_res)
        counts[cls_res.component_class.value] = counts.get(cls_res.component_class.value, 0) + 1

        if strict_unclassified and cls_res.component_class == ComponentClass.UNCLASSIFIED:
            violations.append(
                LayerViolation(
                    path=rel,
                    kind="unclassified_component",
                    detail=(
                        "Component has no explicit inventory rule; assign a class "
                        "with evidence before promoting to product_core"
                    ),
                    source_class=ComponentClass.UNCLASSIFIED.value,
                )
            )

        try:
            source = py_path.read_text(encoding="utf-8")
        except OSError as exc:
            violations.append(
                LayerViolation(
                    path=rel,
                    kind="read_error",
                    detail=f"Failed to read file: {exc}",
                    source_class=cls_res.component_class.value,
                )
            )
            continue

        violations.extend(
            scan_python_imports(
                source,
                rel,
                rules=rules,
                allow_core_imports=allow_core_imports,
            )
        )

    return LayerAuditReport(
        repo_root=str(root),
        files_scanned=len(py_files),
        class_counts=counts,
        classifications=classifications,
        violations=violations,
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python3 -m freetalon.layer_boundary",
        description="FreeTalon layer-boundary classifier and AST import-leak auditor.",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_cls = sub.add_parser("classify", help="Classify one or more repo-relative paths")
    p_cls.add_argument("paths", nargs="+", help="Repo-relative path(s) to classify")
    p_cls.add_argument("--json", action="store_true", help="Emit JSON output")

    p_aud = sub.add_parser("audit", help="Audit repository Python modules for layer leaks")
    p_aud.add_argument("--root", default=".", help="Repository root directory")
    p_aud.add_argument("--strict", action="store_true", default=True, help="Fail on unclassified modules")
    p_aud.add_argument("--no-strict", dest="strict", action="store_false", help="Allow unclassified modules")
    p_aud.add_argument("--json", action="store_true", help="Emit JSON output")
    p_aud.add_argument("--markdown", action="store_true", help="Emit Markdown summary")

    args = parser.parse_args(argv)

    if args.cmd == "classify":
        results = [classify_path(p) for p in args.paths]
        if args.json:
            print(json.dumps([
                {
                    "path": r.path,
                    "component_class": r.component_class.value,
                    "matched_pattern": r.matched_pattern,
                    "rationale": r.rationale,
                }
                for r in results
            ], indent=2))
        else:
            for r in results:
                print(f"{r.path}: {r.component_class.value} ({r.rationale})")
        return 0

    report = audit_repository(args.root, strict_unclassified=args.strict)
    if args.json:
        print(json.dumps(report.to_dict(), indent=2))
    elif args.markdown:
        print(report.to_markdown(), end="")
    else:
        status = "PASS" if report.passed else "FAIL"
        print(
            f"LAYER_AUDIT={status} files={report.files_scanned} "
            f"violations={len(report.violations)}"
        )
        for v in report.violations:
            loc = f":{v.line}" if v.line is not None else ""
            print(f"  [{v.kind}] {v.path}{loc}: {v.detail}")
    return 0 if report.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
