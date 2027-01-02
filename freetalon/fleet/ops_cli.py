"""Unified lazy-loaded operator CLI for FreeTalon fleet, recovery, safety, and domain modules.

Provides a single discoverable entrypoint (``python3 -m freetalon.fleet.ops_cli``)
wiring together standalone operator CLIs that landed across ``freetalon.fleet``,
``freetalon.orchestrator``, ``freetalon.recovery``, ``freetalon.runtime``,
``freetalon.experiment_project``, ``freetalon.browser_view``,
``freetalon.computer_use``, ``freetalon.storage``, ``freetalon.finance``,
``freetalon.osint``, ``freetalon.research``, ``freetalon.screening``,
``freetalon.pairing``, ``freetalon.provisioning``, ``freetalon.layer_boundary``,
and ``scripts`` without eager cross-module imports:

- ``power``                — tiered power-state slot routing & Wake-on-LAN
- ``node-admin``           — signed-bundle node-admin verifier & 3-leg staging demo
- ``cluster``              — quorum cluster status, read/write/CAS & sync
- ``root-escalation``      — application-layer root-need escalation & trust modes
- ``llama-build``          — cross-target fleet llama.cpp builder, ISA verifier & packager
- ``cliff-edge``           — deterministic cliff-edge classifier & connector auditor
- ``nvidia-timeouts``      — static auditor verifying bounded timeouts on nvidia-settings calls
- ``pool-preflight``       — serving-pool RPC preflight, canary & drop-in renderer
- ``cpu-thermal``          — adaptive CPU thermal envelope & derate policy
- ``ops-watch``            — push-alarm, cron-freshness sweep & gate-log resolver
- ``claim-recovery``       — dropped-response fleet-jobs claim recovery & fencing verifier
- ``runtime``              — persistent project runtime engine demo & status
- ``experiment``           — pre-registered experiment runner & verdict ledger CLI
- ``disk-headroom``        — gate disk/inode headroom check, pruner & log classifier
- ``worktree-audit``       — deterministic git worktree & branch auditor and safe pruner
- ``fast-path``            — ASK-4 fast-path PR classifier, scoped tests & coupling audit
- ``batch-train``          — batch merge train planner, stacker & bisector
- ``nightly-audit``        — nightly gate timing-diff, order-sensitivity & leak auditor
- ``suite-cost``           — test-structure & suite-cost static scan, profiler & cut validator
- ``cleanroom-provenance`` — clean-room runner provenance & pinned-head verification auditor
- ``driver-lint``          — train-driver argument, expected-skipped & gate-log static linter
- ``browser-view``         — live Chromium CDP screencast viewer with Watch/Takeover controls
- ``computer-use``         — deterministic computer-use controls self-check & demo CLI
- ``storage``              — content-addressed artifact storage domain (put/verify/list/manifest/migrate)
- ``finance``              — deterministic finance episode closing & PnL-blind prompt audit
- ``osint``                — provenance-enforced OSINT discovery & feed validation engine
- ``research``             — three-track research pipeline (event study, association & null calibration)
- ``survival-gate``        — runnable survival-proof completion gate (crash/recovery & fault injection)
- ``clean-install``        — runnable clean-install completion gate (fresh-host bootstrap & smoke check)
- ``service-access``       — deterministic programmatic-access inventory & live-probe auditor
- ``rpc-wedge``            — serving-pool RPC freeze evidence-bundle capture & diagnostic packager
- ``venue-cost``           — venue execution cost, slippage & net-alpha break-even model CLI
- ``pool-watchdog``        — serving-pool RPC leg TCP & /slots wedge health watchdog
- ``product-gates``        — runnable Clean-Install & Survival-Proof product gate verifier
- ``lane-thermal``         — confirmation-lane thermal guard & roster-as-data placement CLI
- ``ci-shard``             — deterministic class-level LPT sharded unittest runner for CI
- ``ship-pinned-head``     — pinned screening HEAD builder, verifier & fleet profile deliverer
- ``process-group``        — orphan-free process-group job runner, teardown & live self-proof CLI
- ``launch-guards``        — train-clone backward-push guard, sequencer discipline & batch cooldown CLI
- ``clause-scorer``        — holdout clause-judge deterministic scorer CLI
- ``chirp-ifs``            — CHIRP mathematically derived fractal-flame visual & framebuffer CLI
- ``layer-boundary``       — layer-boundary dependency & contract auditor CLI
- ``stage-round-f``        — clean-install Round F staging & verification CLI
- ``pairing-identity``     — fleet pairing-name <-> machine-id table builder & lookup CLI
- ``pairing-updates``      — fleet update channel publisher & state viewer CLI
- ``virtio-initrd``        — netboot initrd builder carrying virtio_net for fleet provisioning
- ``ship-heldout``         — heldout screening bundle builder, verifier & fleet deliverer CLI
- ``collect-results``      — screening results collector & verifier CLI
- ``ship-critic-env``      — screening critic-environment packager, verifier & fleet deliverer CLI

Built-in meta-commands:
- ``list [--json] [--category <cat>]``   — enumerate registered domains and spec availability
- ``doctor [--json] [--domains ...] [--category <cat>]`` — verify module importability and callable ``main`` hooks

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
        name="root-escalation",
        category="fleet",
        module="freetalon.fleet.root_escalation",
        entrypoint="main",
        summary="Application-layer root-need escalation & standing trust modes.",
    ),
    OpsDomain(
        name="llama-build",
        category="fleet",
        module="scripts.build_fleet_llama_cpp",
        entrypoint="main",
        summary="Cross-target fleet llama.cpp builder, ISA verifier & packager.",
    ),
    OpsDomain(
        name="cliff-edge",
        category="safety",
        module="freetalon.orchestrator.cliff_edge",
        entrypoint="main",
        summary="Deterministic cliff-edge classifier & connector scope auditor.",
    ),
    OpsDomain(
        name="nvidia-timeouts",
        category="safety",
        module="scripts.audit_nvidia_settings_timeouts",
        entrypoint="main",
        summary="Static auditor verifying bounded timeouts on all nvidia-settings calls.",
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
        name="claim-recovery",
        category="recovery",
        module="scripts.verify_dropped_claim_recovery",
        entrypoint="main",
        summary="Dropped-response fleet-jobs claim recovery & fencing verifier.",
    ),
    OpsDomain(
        name="runtime",
        category="runtime",
        module="freetalon.runtime.__main__",
        entrypoint="main",
        summary="Persistent project runtime engine demo & status.",
    ),
    OpsDomain(
        name="experiment",
        category="experiment",
        module="freetalon.experiment_project.__main__",
        entrypoint="main",
        summary="Pre-registered experiment runner & hash-chained verdict ledger CLI.",
    ),
    OpsDomain(
        name="disk-headroom",
        category="gate",
        module="scripts.gate_disk_headroom",
        entrypoint="main",
        summary="Gate disk/inode headroom check, staging pruner & ENOSPC log classifier.",
    ),
    OpsDomain(
        name="worktree-audit",
        category="gate",
        module="scripts.worktree_branch_audit",
        entrypoint="main",
        summary="Deterministic git worktree & branch auditor and safe pruner.",
    ),
    OpsDomain(
        name="fast-path",
        category="gate",
        module="scripts.fast_path_classifier",
        entrypoint="main",
        summary="ASK-4 fast-path PR classifier, scoped-test selector & coupling auditor.",
    ),
    OpsDomain(
        name="batch-train",
        category="gate",
        module="scripts.batch_merge_train",
        entrypoint="main",
        summary="Batch merge train planner, stacker & bisector.",
    ),
    OpsDomain(
        name="nightly-audit",
        category="gate",
        module="scripts.nightly_gate_audit",
        entrypoint="main",
        summary="Nightly gate timing-diff, order-sensitivity & leak auditor.",
    ),
    OpsDomain(
        name="suite-cost",
        category="gate",
        module="scripts.audit_test_suite_cost",
        entrypoint="main",
        summary="Test-structure & suite-cost static scan, profiler & cut validator.",
    ),
    OpsDomain(
        name="cleanroom-provenance",
        category="gate",
        module="scripts.cleanroom_provenance",
        entrypoint="main",
        summary="Clean-room runner provenance & pinned-head verification auditor.",
    ),
    OpsDomain(
        name="driver-lint",
        category="gate",
        module="scripts.lint_train_drivers",
        entrypoint="main",
        summary="Train-driver argument, expected-skipped & gate-log static linter.",
    ),
    OpsDomain(
        name="browser-view",
        category="interface",
        module="freetalon.browser_view.__main__",
        entrypoint="main",
        summary="Live Chromium CDP screencast viewer with Watch/Takeover controls.",
    ),
    OpsDomain(
        name="computer-use",
        category="interface",
        module="freetalon.computer_use.__main__",
        entrypoint="main",
        summary="Deterministic computer-use controls self-check & demo CLI.",
    ),
    OpsDomain(
        name="storage",
        category="storage",
        module="freetalon.storage.__main__",
        entrypoint="main",
        summary="Content-addressed artifact storage domain (put/verify/list/manifest/migrate).",
    ),
    OpsDomain(
        name="finance",
        category="workloads",
        module="freetalon.finance.__main__",
        entrypoint="main",
        summary="Deterministic finance episode closing & PnL-blind prompt audit.",
    ),
    OpsDomain(
        name="osint",
        category="workloads",
        module="freetalon.osint.__main__",
        entrypoint="main",
        summary="Provenance-enforced OSINT discovery & feed validation engine.",
    ),
    OpsDomain(
        name="research",
        category="workloads",
        module="freetalon.research.__main__",
        entrypoint="main",
        summary="Three-track research pipeline (event study, association & null calibration).",
    ),
    OpsDomain(
        name="survival-gate",
        category="gate",
        module="scripts.survival_proof_gate",
        entrypoint="main",
        summary="Runnable survival-proof completion gate (crash/recovery & fault injection).",
    ),
    OpsDomain(
        name="clean-install",
        category="gate",
        module="scripts.clean_install_gate",
        entrypoint="main",
        summary="Runnable clean-install completion gate (fresh-host bootstrap & smoke check).",
    ),
    OpsDomain(
        name="service-access",
        category="safety",
        module="scripts.audit_service_access",
        entrypoint="main",
        summary="Deterministic programmatic-access inventory & live-probe auditor.",
    ),
    OpsDomain(
        name="rpc-wedge",
        category="recovery",
        module="scripts.rpc_wedge_capture",
        entrypoint="main",
        summary="Serving-pool RPC freeze evidence-bundle capture & diagnostic packager.",
    ),
    OpsDomain(
        name="venue-cost",
        category="workloads",
        module="scripts.venue_cost_model",
        entrypoint="main",
        summary="Venue execution cost, slippage & net-alpha break-even model CLI.",
    ),
    OpsDomain(
        name="pool-watchdog",
        category="recovery",
        module="freetalon.recovery.pool_watchdog",
        entrypoint="main",
        summary="Serving-pool RPC leg TCP & /slots wedge health watchdog.",
    ),
    OpsDomain(
        name="product-gates",
        category="gate",
        module="freetalon.recovery.product_gates",
        entrypoint="main",
        summary="Runnable Clean-Install & Survival-Proof product gate verifier.",
    ),
    OpsDomain(
        name="lane-thermal",
        category="recovery",
        module="freetalon.screening.lane_thermal_guard",
        entrypoint="main",
        summary="Confirmation-lane thermal guard & roster-as-data placement CLI.",
    ),
    OpsDomain(
        name="ci-shard",
        category="gate",
        module="scripts.run_ci_test_shard",
        entrypoint="main",
        summary="Deterministic class-level LPT sharded unittest runner for CI.",
    ),
    OpsDomain(
        name="ship-pinned-head",
        category="fleet",
        module="scripts.ship_pinned_head",
        entrypoint="main",
        summary="Pinned screening HEAD builder, verifier & fleet profile deliverer.",
    ),
    OpsDomain(
        name="process-group",
        category="fleet",
        module="freetalon.fleet.process_group",
        entrypoint="main",
        summary="Orphan-free process-group job runner, teardown & live self-proof CLI.",
    ),
    OpsDomain(
        name="launch-guards",
        category="recovery",
        module="freetalon.screening.launch_guards",
        entrypoint="main",
        summary="Train-clone backward-push guard, sequencer discipline & batch cooldown CLI.",
    ),
    OpsDomain(
        name="clause-scorer",
        category="gate",
        module="freetalon.screening.holdout.clause_scorer",
        entrypoint="main",
        summary="Holdout clause-judge deterministic scorer CLI.",
    ),
    OpsDomain(
        name="chirp-ifs",
        category="interface",
        module="freetalon.pairing.chirp_ifs",
        entrypoint="main",
        summary="CHIRP mathematically derived fractal-flame visual & framebuffer CLI.",
    ),
    OpsDomain(
        name="layer-boundary",
        category="safety",
        module="freetalon.layer_boundary",
        entrypoint="main",
        summary="Layer-boundary dependency & contract auditor CLI.",
    ),
    OpsDomain(
        name="stage-round-f",
        category="gate",
        module="scripts.stage_clean_install_round_f",
        entrypoint="main",
        summary="Clean-install Round F staging & verification CLI.",
    ),
    OpsDomain(
        name="pairing-identity",
        category="fleet",
        module="freetalon.pairing.identity",
        entrypoint="main",
        summary="Fleet pairing-name <-> machine-id table builder & lookup CLI.",
    ),
    OpsDomain(
        name="pairing-updates",
        category="fleet",
        module="freetalon.pairing.updates",
        entrypoint="main",
        summary="Fleet update channel publisher & state viewer CLI.",
    ),
    OpsDomain(
        name="virtio-initrd",
        category="fleet",
        module="freetalon.provisioning.virtio_initrd",
        entrypoint="main",
        summary="Netboot initrd builder carrying virtio_net for fleet provisioning.",
    ),
    OpsDomain(
        name="ship-heldout",
        category="gate",
        module="scripts.ship_heldout",
        entrypoint="main",
        summary="Heldout screening bundle builder, verifier & fleet deliverer CLI.",
    ),
    OpsDomain(
        name="collect-results",
        category="gate",
        module="scripts.collect_results",
        entrypoint="main",
        summary="Screening results collector & verifier CLI.",
    ),
    OpsDomain(
        name="ship-critic-env",
        category="gate",
        module="scripts.ship_critic_env",
        entrypoint="main",
        summary="Screening critic-environment packager, verifier & fleet deliverer CLI.",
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


def list_categories(registry: Mapping[str, OpsDomain]) -> tuple[str, ...]:
    """Return sorted unique category names present in *registry*."""
    return tuple(sorted({domain.category for domain in registry.values()}))


def filter_registry_by_category(
    registry: Mapping[str, OpsDomain],
    category: str,
) -> dict[str, OpsDomain]:
    """Return a subset of *registry* matching *category*, or raise ValueError."""
    valid = list_categories(registry)
    if category not in valid:
        raise ValueError(
            f"unknown category {category!r}; valid categories: {', '.join(valid)}"
        )
    return {
        name: domain
        for name, domain in registry.items()
        if domain.category == category
    }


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
        "  list [--json] [--category <cat>]                    List registered operator domains.",
        "  doctor [--json] [--domains ...] [--category <cat>]  Verify domain imports & entrypoints.",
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
    as_json = False
    category: str | None = None
    idx = 0
    args = list(sub_argv)
    while idx < len(args):
        tok = args[idx]
        if tok in ("-h", "--help"):
            sys.stdout.write("usage: ops_cli list [--json] [--category <cat>]\n")
            return 0
        if tok == "--json":
            as_json = True
            idx += 1
        elif tok == "--category":
            if idx + 1 >= len(args):
                sys.stderr.write("ops_cli list: --category requires a value\n")
                return 2
            category = args[idx + 1].strip()
            idx += 2
        elif tok.startswith("--category="):
            category = tok.split("=", 1)[1].strip()
            idx += 1
        else:
            sys.stderr.write(f"ops_cli list: unrecognized argument: {tok}\n")
            return 2

    target_registry: Mapping[str, OpsDomain] = registry
    if category is not None:
        try:
            target_registry = filter_registry_by_category(registry, category)
        except ValueError as exc:
            sys.stderr.write(f"ops_cli list: {exc}\n")
            return 2

    rows = [
        {
            **domain.to_dict(),
            "spec_available": bool(spec_checker(domain.module)),
        }
        for domain in target_registry.values()
    ]
    if as_json:
        sys.stdout.write(json.dumps({"domains": rows}, indent=2, sort_keys=True) + "\n")
    else:
        name_width = max((len(row["name"]) for row in rows), default=16)
        name_width = max(16, name_width)
        for row in rows:
            mark = "OK" if row["spec_available"] else "MISSING"
            sys.stdout.write(
                f"{row['name']:<{name_width}} [{row['category']:<10}] {mark:<7} "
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
    category: str | None = None
    idx = 0
    args = list(sub_argv)
    while idx < len(args):
        tok = args[idx]
        if tok in ("-h", "--help"):
            sys.stdout.write(
                "usage: ops_cli doctor [--json] [--domains d1,d2] [--category <cat>]\n"
            )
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
        elif tok == "--category":
            if idx + 1 >= len(args):
                sys.stderr.write("ops_cli doctor: --category requires a value\n")
                return 2
            category = args[idx + 1].strip()
            idx += 2
        elif tok.startswith("--category="):
            category = tok.split("=", 1)[1].strip()
            idx += 1
        else:
            sys.stderr.write(f"ops_cli doctor: unrecognized argument: {tok}\n")
            return 2

    target_registry: Mapping[str, OpsDomain] = registry
    if category is not None:
        try:
            target_registry = filter_registry_by_category(registry, category)
        except ValueError as exc:
            sys.stderr.write(f"ops_cli doctor: {exc}\n")
            return 2

    report = run_doctor(target_registry, selected=selected, importer=importer)
    if as_json:
        sys.stdout.write(json.dumps(report, indent=2, sort_keys=True) + "\n")
    else:
        name_width = max((len(row["name"]) for row in report["domains"]), default=16)
        name_width = max(16, name_width)
        for row in report["domains"]:
            status = "PASS" if row["ok"] else "FAIL"
            detail = f"({row['latency_ms']} ms)" if row["ok"] else f"- {row['error']}"
            sys.stdout.write(f"{status:<4} {row['name']:<{name_width}} {detail}\n")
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
