"""Unified lazy-loaded operator CLI for FreeTalon fleet, recovery, and safety modules.

Provides a single discoverable entrypoint (``python3 -m freetalon.fleet.ops_cli``)
wiring together standalone operator CLIs that landed across ``freetalon.fleet``,
``freetalon.orchestrator``, ``freetalon.recovery``, ``freetalon.runtime``, and
``scripts`` without eager cross-module imports:

- ``power``          — tiered power-state slot routing & Wake-on-LAN
- ``node-admin``     — signed-bundle node-admin verifier & 3-leg staging demo
- ``cluster``        — quorum cluster status, read/write/CAS & sync
- ``cliff-edge``     — deterministic cliff-edge classifier & connector auditor
- ``pool-preflight`` — serving-pool RPC preflight, canary & drop-in renderer
- ``cpu-thermal``    — adaptive CPU thermal envelope & derate policy
- ``ops-watch``      — push-alarm, cron-freshness sweep & gate-log resolver
- ``runtime``        — persistent project runtime engine demo & status
- ``disk-headroom``  — gate disk/inode headroom check, pruner & log classifier

Built-in meta-commands:
- ``list [--json]``   — enumerate registered domains and spec availability
- ``doctor [--json]`` — verify module importability and callable ``main`` hooks

Pure Python standard library; zero third-party dependencies.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
import importlib
import importlib.util
import json
import sys
import time
from typing import Any, Callable, Mapping, Sequence


@dataclass(frozen=True)
class OpsDomain:
    """Descriptor for a lazily dispatched operator CLI domain."""

    name: str
    category: str
    module: str
    entrypoint: str
    summary: str

    def to_dict(self) -> dict[str, str]:
        return asdict(self)


DEFAULT_DOMAINS: tuple[OpsDomain, ...] = (
    OpsDomain(
        name="power",
        category="fleet",
        module="freetalon.fleet.power_routing",
        entrypoint="main",
        summary="Tiered power-state slot routing & Wake-on-LAN planner.",
    ),
    OpsDomain(
        name="node-admin",
        category="fleet",
        module="freetalon.fleet.node_admin",
        entrypoint="main",
        summary="Signed-bundle node-admin verifier & 3-leg staging demo.",
    ),
    OpsDomain(
        name="cluster",
        category="fleet",
        module="freetalon.fleet.cluster_control",
        entrypoint="main",
        summary="Quorum cluster status, read/write/CAS & peer sync.",
    ),
    OpsDomain(
        name="cliff-edge",
        category="safety",
        module="freetalon.orchestrator.cliff_edge",
        entrypoint="main",
        summary="Deterministic cliff-edge classifier & connector scope auditor.",
    ),
    OpsDomain(
        name="pool-preflight",
        category="recovery",
        module="freetalon.recovery.pool_preflight",
        entrypoint="main",
        summary="Serving-pool RPC preflight, canary & systemd drop-in renderer.",
    ),
    OpsDomain(
        name="cpu-thermal",
        category="recovery",
        module="freetalon.recovery.cpu_thermal_envelope",
        entrypoint="main",
        summary="Adaptive CPU thermal envelope & derate policy.",
    ),
    OpsDomain(
        name="ops-watch",
        category="recovery",
        module="freetalon.recovery.ops_watch",
        entrypoint="main",
        summary="Push-alarm tracker, cron-freshness sweep & gate-log resolver.",
    ),
    OpsDomain(
        name="runtime",
        category="runtime",
        module="freetalon.runtime.__main__",
        entrypoint="main",
        summary="Persistent project runtime engine demo & status.",
    ),
    OpsDomain(
        name="disk-headroom",
        category="gate",
        module="scripts.gate_disk_headroom",
        entrypoint="main",
        summary="Gate disk/inode headroom check, staging pruner & ENOSPC log classifier.",
    ),
)


def build_registry(
    domains: Sequence[OpsDomain] = DEFAULT_DOMAINS,
) -> dict[str, OpsDomain]:
    """Build a name -> OpsDomain lookup table, rejecting duplicate names."""
    registry: dict[str, OpsDomain] = {}
    for domain in domains:
        if domain.name in registry:
            raise ValueError(f"duplicate ops domain: {domain.name!r}")
        registry[domain.name] = domain
    return registry


def check_spec_available(module_name: str) -> bool:
    """Return True if *module_name* can be located without importing it."""
    try:
        return importlib.util.find_spec(module_name) is not None
    except (ImportError, ModuleNotFoundError, ValueError):
        return False


def resolve_entrypoint(
    domain: OpsDomain,
    *,
    importer: Callable[[str], Any] = importlib.import_module,
) -> Callable[[Sequence[str] | None], int]:
    """Lazily import *domain.module* and return its callable entrypoint."""
    mod = importer(domain.module)
    fn = getattr(mod, domain.entrypoint, None)
    if not callable(fn):
        raise AttributeError(
            f"{domain.module} has no callable entrypoint {domain.entrypoint!r}"
        )
    return fn


def run_doctor(
    registry: Mapping[str, OpsDomain],
    *,
    selected: Sequence[str] | None = None,
    importer: Callable[[str], Any] = importlib.import_module,
) -> dict[str, Any]:
    """Probe importability and callable entrypoints for selected domains."""
    names = list(selected) if selected is not None else list(registry.keys())
    results: list[dict[str, Any]] = []
    all_ok = True
    for name in names:
        domain = registry.get(name)
        if domain is None:
            all_ok = False
            results.append(
                {
                    "name": name,
                    "ok": False,
                    "error": f"unknown domain: {name!r}",
                    "latency_ms": 0.0,
                }
            )
            continue
        t0 = time.perf_counter()
        try:
            resolve_entrypoint(domain, importer=importer)
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            results.append(
                {
                    "name": domain.name,
                    "category": domain.category,
                    "module": domain.module,
                    "entrypoint": domain.entrypoint,
                    "ok": True,
                    "error": None,
                    "latency_ms": elapsed_ms,
                }
            )
        except Exception as exc:  # noqa: BLE001 — surfaced in structured doctor report
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            all_ok = False
            results.append(
                {
                    "name": domain.name,
                    "category": domain.category,
                    "module": domain.module,
                    "entrypoint": domain.entrypoint,
                    "ok": False,
                    "error": f"{type(exc).__name__}: {exc}",
                    "latency_ms": elapsed_ms,
                }
            )
    return {
        "ok": all_ok,
        "checked": len(results),
        "passed": sum(1 for r in results if r["ok"]),
        "failed": sum(1 for r in results if not r["ok"]),
        "domains": results,
    }


def dispatch_domain(
    domain: OpsDomain,
    sub_argv: Sequence[str],
    *,
    importer: Callable[[str], Any] = importlib.import_module,
) -> int:
    """Invoke *domain*'s entrypoint with *sub_argv* and normalize exit codes."""
    fn = resolve_entrypoint(domain, importer=importer)
    try:
        rc = fn(list(sub_argv))
    except SystemExit as exc:
        if exc.code is None:
            return 0
        if isinstance(exc.code, int):
            return exc.code
        sys.stderr.write(f"{exc.code}\n")
        return 1
    return 0 if rc is None else int(rc)


def _format_usage(registry: Mapping[str, OpsDomain]) -> str:
    lines = [
        "usage: python3 -m freetalon.fleet.ops_cli <command> [args...]",
        "",
        "Meta-commands:",
        "  list [--json]                   List registered operator domains.",
        "  doctor [--json] [--domains ...] Verify domain imports & entrypoints.",
        "",
        "Operator domains:",
    ]
    width = max((len(name) for name in registry), default=12) + 2
    for domain in registry.values():
        lines.append(
            f"  {domain.name:<{width}} [{domain.category}] {domain.summary}"
        )
    lines.append("")
    lines.append("Pass --help after any domain name to inspect its subcommands.")
    return "\n".join(lines) + "\n"


def _cmd_list(
    sub_argv: Sequence[str],
    registry: Mapping[str, OpsDomain],
    *,
    spec_checker: Callable[[str], bool] = check_spec_available,
) -> int:
    as_json = "--json" in sub_argv
    unknown = [a for a in sub_argv if a not in ("--json", "-h", "--help")]
    if "-h" in sub_argv or "--help" in sub_argv:
        sys.stdout.write("usage: ops_cli list [--json]\n")
        return 0
    if unknown:
        sys.stderr.write(f"ops_cli list: unrecognized arguments: {' '.join(unknown)}\n")
        return 2
    rows = [
        {
            **domain.to_dict(),
            "spec_available": bool(spec_checker(domain.module)),
        }
        for domain in registry.values()
    ]
    if as_json:
        sys.stdout.write(json.dumps({"domains": rows}, indent=2, sort_keys=True) + "\n")
    else:
        for row in rows:
            mark = "OK" if row["spec_available"] else "MISSING"
            sys.stdout.write(
                f"{row['name']:<16} [{row['category']:<8}] {mark:<7} "
                f"{row['module']}:{row['entrypoint']} - {row['summary']}\n"
            )
    return 0


def _cmd_doctor(
    sub_argv: Sequence[str],
    registry: Mapping[str, OpsDomain],
    *,
    importer: Callable[[str], Any] = importlib.import_module,
) -> int:
    as_json = False
    selected: list[str] | None = None
    idx = 0
    args = list(sub_argv)
    while idx < len(args):
        tok = args[idx]
        if tok in ("-h", "--help"):
            sys.stdout.write("usage: ops_cli doctor [--json] [--domains d1,d2]\n")
            return 0
        if tok == "--json":
            as_json = True
            idx += 1
        elif tok == "--domains":
            if idx + 1 >= len(args):
                sys.stderr.write("ops_cli doctor: --domains requires a value\n")
                return 2
            selected = [d.strip() for d in args[idx + 1].split(",") if d.strip()]
            idx += 2
        elif tok.startswith("--domains="):
            raw = tok.split("=", 1)[1]
            selected = [d.strip() for d in raw.split(",") if d.strip()]
            idx += 1
        else:
            sys.stderr.write(f"ops_cli doctor: unrecognized argument: {tok}\n")
            return 2

    report = run_doctor(registry, selected=selected, importer=importer)
    if as_json:
        sys.stdout.write(json.dumps(report, indent=2, sort_keys=True) + "\n")
    else:
        for row in report["domains"]:
            status = "PASS" if row["ok"] else "FAIL"
            detail = f"({row['latency_ms']} ms)" if row["ok"] else f"- {row['error']}"
            sys.stdout.write(f"{status:<4} {row['name']:<16} {detail}\n")
        sys.stdout.write(
            f"Summary: {report['passed']}/{report['checked']} domains healthy\n"
        )
    return 0 if report["ok"] else 1


def main(
    argv: Sequence[str] | None = None,
    *,
    registry: Mapping[str, OpsDomain] | None = None,
    importer: Callable[[str], Any] = importlib.import_module,
    spec_checker: Callable[[str], bool] = check_spec_available,
) -> int:
    """Run the unified FreeTalon operator CLI."""
    reg = build_registry() if registry is None else registry
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ("-h", "--help"):
        sys.stdout.write(_format_usage(reg))
        return 0

    cmd, rest = args[0], args[1:]
    if cmd == "list":
        return _cmd_list(rest, reg, spec_checker=spec_checker)
    if cmd == "doctor":
        return _cmd_doctor(rest, reg, importer=importer)

    domain = reg.get(cmd)
    if domain is None:
        sys.stderr.write(
            f"ops_cli: unknown domain {cmd!r}. Run 'list' to see available domains.\n"
        )
        return 2
    return dispatch_domain(domain, rest, importer=importer)


if __name__ == "__main__":
    raise SystemExit(main())
