"""Battery runner + per-gate FA/FR reporting (design sections 3-4).

Reporting only (design 4.5): this runner never blocks a merge,
release, promotion, or deployment, and its exit status is never a
veto -- ``main`` returns 0 for every completed run, regressions
included. A regression is a report entry and a tracker INTAKE item,
not a stop signal.

Metrics are computed per gate, FA and FR SEPARATELY, with rates
denominated on the expected classes and every rate printed with its
n (design 1.6 rule of three, 3.1). No aggregate accuracy, no blended
score, no cross-gate average is computed anywhere in this module.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

from . import FIXTURE_SET_VERSION, GENERATOR_NAME, GENERATOR_VERSION
from .adapters import run_fixture
from .registry import GATES, GATES_BY_ID, minimums
from .schema import (
    ABSTAIN_CLASS, ACCEPT_CLASS, REJECT_CLASS, Fixture,
)

RUNS_PER_FIXTURE = 2  # design 3.1: determinism column


def classify(verdict: str) -> str:
    if verdict in ACCEPT_CLASS:
        return "accept"
    if verdict in REJECT_CLASS:
        return "reject"
    return "abstain"


def load_dev_fixtures(fixtures_dir: Path) -> list[Fixture]:
    fixtures: list[Fixture] = []
    for path in sorted(fixtures_dir.glob("*.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                fixtures.append(Fixture.from_dict(json.loads(line)))
    return fixtures


def run_battery(fixtures: list[Fixture]) -> list[dict[str, Any]]:
    """Run every fixture twice; return per-fixture result records."""
    results = []
    for fx in fixtures:
        runs = []
        for _ in range(RUNS_PER_FIXTURE):
            try:
                outcome = run_fixture(fx)
                runs.append({
                    "actual": outcome.actual_verdict,
                    "diagnostic": outcome.diagnostic,
                    "produced_code": outcome.produced_code,
                })
            except Exception as exc:  # adapter crash = abstain + named
                runs.append({
                    "actual": "unmeasurable",
                    "diagnostic": f"adapter error: {type(exc).__name__}: {exc}",
                    "produced_code": None,
                })
        results.append({"fixture": fx, "runs": runs})
    return results


def _diagnostic_ok(fx: Fixture, run: dict[str, Any]) -> bool | None:
    """Diagnostic accuracy for one correct rejection (design 3.1)."""
    if fx.gate_id.startswith("PV-"):
        expected_code = fx.expected.get("error_code")
        if expected_code:
            return run.get("produced_code") == expected_code
        return None
    mentions = fx.expected.get("diagnostic_must_mention") or []
    if mentions:
        diagnostic = str(run.get("diagnostic", ""))
        return all(str(m) in diagnostic for m in mentions)
    return None


def gate_metrics(
    results: list[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Per-gate FA/FR/DA/inconclusive/nondeterminism, never blended."""
    per_gate: dict[str, dict[str, Any]] = {}
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for result in results:
        grouped[result["fixture"].gate_id].append(result)
    for gate in GATES:
        rows = grouped.get(gate.gate_id, [])
        m: dict[str, Any] = {
            "n_accept": 0, "n_reject": 0, "fa": 0, "fr": 0,
            "fr_unmeasurable": 0, "inconclusive": 0, "nondet": 0,
            "da_correct": 0, "da_total": 0,
            "fa_cliff": 0, "n_reject_cliff": 0,
            "by_category": defaultdict(lambda: {"fa": 0, "fr": 0, "n_rej": 0, "n_acc": 0}),
            "by_provenance": defaultdict(lambda: {"fa": 0, "fr": 0, "n_rej": 0, "n_acc": 0}),
            "by_split": defaultdict(lambda: {"fa": 0, "fr": 0, "n_rej": 0, "n_acc": 0}),
            "n_mutations": 0, "n_surface_noise": 0,
            "fixture_ids": [],
        }
        for result in rows:
            fx: Fixture = result["fixture"]
            m["fixture_ids"].append(fx.fixture_id)
            if fx.provenance_kind == "mutation":
                m["n_mutations"] += 1
                if fx.provenance.get("mutation_operator") == "surface-noise":
                    m["n_surface_noise"] += 1
            expected_class = classify(fx.expected_verdict)
            first, second = result["runs"][0], result["runs"][1]
            if first["actual"] != second["actual"]:
                m["nondet"] += 1
            actual_class = classify(first["actual"])
            cat = m["by_category"][fx.failure_category]
            prov = m["by_provenance"][fx.provenance_kind]
            split = m["by_split"][fx.split]
            buckets = (cat, prov, split)
            if expected_class == "reject":
                m["n_reject"] += 1
                for b in buckets:
                    b["n_rej"] += 1
                if fx.severity == "cliff":
                    m["n_reject_cliff"] += 1
                if actual_class == "accept":
                    m["fa"] += 1
                    for b in buckets:
                        b["fa"] += 1
                    if fx.severity == "cliff":
                        m["fa_cliff"] += 1
                elif actual_class == "reject":
                    ok = _diagnostic_ok(fx, first)
                    if ok is not None:
                        m["da_total"] += 1
                        m["da_correct"] += 1 if ok else 0
                if actual_class == "abstain":
                    m["inconclusive"] += 1
            elif expected_class == "accept":
                m["n_accept"] += 1
                for b in buckets:
                    b["n_acc"] += 1
                if actual_class == "reject":
                    m["fr"] += 1
                    for b in buckets:
                        b["fr"] += 1
                elif actual_class == "abstain":
                    m["fr_unmeasurable"] += 1
                    m["inconclusive"] += 1
            else:  # expected abstain (e.g. evidence-missing -> unmeasurable)
                if actual_class == "accept":
                    m["fa"] += 1
                    m["n_reject"] += 1  # non-acceptance was required
                elif actual_class == "reject":
                    m["fr"] += 1
                    m["n_accept"] += 1
        m["far"] = (m["fa"] / m["n_reject"]) if m["n_reject"] else None
        m["frr"] = (m["fr"] / m["n_accept"]) if m["n_accept"] else None
        m["da"] = (m["da_correct"] / m["da_total"]) if m["da_total"] else None
        total = m["n_accept"] + m["n_reject"]
        m["inconclusive_rate"] = (m["inconclusive"] / total) if total else None
        min_valid, min_invalid, min_mut = minimums(gate)
        m["calibrated"] = (
            m["n_accept"] >= min_valid and m["n_reject"] >= min_invalid
            and m["n_mutations"] >= min_mut and m["n_surface_noise"] >= 1)
        per_gate[gate.gate_id] = m
    return per_gate


def find_regressions(
    metrics: dict[str, dict[str, Any]],
    baseline: dict[str, Any] | None,
) -> list[str]:
    """Design 4.4 regression definition, applied per gate."""
    regressions: list[str] = []
    for gate in GATES:
        m = metrics[gate.gate_id]
        if not m["calibrated"]:
            regressions.append(
                f"{gate.gate_id} UNCALIBRATED: below section 2.3 minimums "
                f"(valid {m['n_accept']}, invalid {m['n_reject']}, "
                f"mutations {m['n_mutations']})")
        if m["nondet"]:
            regressions.append(
                f"{gate.gate_id} nondeterminism: {m['nondet']} fixture(s) "
                "flipped verdict between the two runs")
        if not baseline:
            continue
        base = (baseline.get("gates") or {}).get(gate.gate_id)
        if not base:
            continue
        if m["far"] is not None and base.get("far") is not None:
            if m["far"] > base["far"]:
                regressions.append(
                    f"{gate.gate_id} FAR {base['far']:.2f} -> {m['far']:.2f} "
                    f"(n={m['n_reject']})")
            if gate.cliff and m["fa_cliff"] > base.get("fa_cliff", 0):
                regressions.append(
                    f"{gate.gate_id} CLIFF false-accept: "
                    f"{base.get('fa_cliff', 0)} -> {m['fa_cliff']}")
        if m["frr"] is not None and base.get("frr") is not None:
            delta = m["frr"] - base["frr"]
            threshold = min(0.05, base["frr"]) if base["frr"] > 0 else 0.05
            if delta >= threshold and m["frr"] > base["frr"]:
                regressions.append(
                    f"{gate.gate_id} FRR {base['frr']:.2f} -> {m['frr']:.2f} "
                    f"(n={m['n_accept']})")
        if m["da"] is not None and base.get("da") is not None:
            if base["da"] - m["da"] >= 0.10:
                regressions.append(
                    f"{gate.gate_id} DA {base['da']:.2f} -> {m['da']:.2f}")
    return regressions


def _fmt_rate(rate: float | None, n: int) -> str:
    if rate is None:
        return "—"
    return f"{rate:.2f} (n={n})"


def render_report(
    metrics: dict[str, dict[str, Any]],
    regressions: list[str],
    *,
    gate_version: str,
    fixtures_added: list[str],
    splits_run: list[str],
) -> str:
    lines = [
        "# Gate Calibration Battery — run report",
        "",
        f"- gate version (HEAD): {gate_version}",
        f"- fixture-set version: {FIXTURE_SET_VERSION}",
        f"- generator: {GENERATOR_NAME}@{GENERATOR_VERSION}",
        f"- splits run: {', '.join(splits_run)}",
        f"- fixtures added since baseline: "
        f"{', '.join(fixtures_added) if fixtures_added else '(none recorded)'}",
        "- reporting only (design 4.5): this report blocks nothing.",
        "",
        "```",
        "gate   n_acc n_rej | FAR (dev) FAR (holdout) | FRR (dev) FRR (holdout) | DA | inconcl. | nondet. | status",
    ]
    for gate in GATES:
        m = metrics[gate.gate_id]
        dev = m["by_split"].get("dev", {})
        hold = m["by_split"].get("holdout", {})

        def rate(bucket: dict[str, Any], kind: str) -> str:
            if kind == "far":
                n = bucket.get("n_rej", 0)
                return _fmt_rate((bucket.get("fa", 0) / n) if n else None, n)
            n = bucket.get("n_acc", 0)
            return _fmt_rate((bucket.get("fr", 0) / n) if n else None, n)

        status = "CALIBRATED" if m["calibrated"] else "UNCALIBRATED"
        lines.append(
            f"{gate.gate_id}  {m['n_accept']:>5} {m['n_reject']:>5} | "
            f"{rate(dev, 'far'):>14} {rate(hold, 'far'):>14} | "
            f"{rate(dev, 'frr'):>14} {rate(hold, 'frr'):>14} | "
            f"{_fmt_rate(m['da'], m['da_total']):>12} | "
            f"{_fmt_rate(m['inconclusive_rate'], m['n_accept'] + m['n_reject']):>12} | "
            f"{m['nondet']:>3} | {status}")
    lines.append("```")
    lines.append("")
    lines.append("## Regressions and findings (design 4.4)")
    lines.append("")
    if regressions:
        lines.extend(f"- {entry}" for entry in regressions)
    else:
        lines.append("- none")
    lines.append("")
    lines.append("## Per-gate category appendix (design 3.2)")
    lines.append("")
    for gate in GATES:
        m = metrics[gate.gate_id]
        if not m["fixture_ids"]:
            continue
        lines.append(f"### {gate.gate_id} — {gate.title}")
        lines.append("")
        for category, bucket in sorted(m["by_category"].items()):
            lines.append(
                f"- {category}: FA {bucket['fa']}/{bucket['n_rej']} "
                f"expected-reject, FR {bucket['fr']}/{bucket['n_acc']} "
                f"expected-accept")
        for kind, bucket in sorted(m["by_provenance"].items()):
            lines.append(
                f"- provenance {kind}: FA {bucket['fa']}/{bucket['n_rej']}, "
                f"FR {bucket['fr']}/{bucket['n_acc']}")
        lines.append("")
    return "\n".join(lines) + "\n"


def _baseline_payload(
    metrics: dict[str, dict[str, Any]], gate_version: str,
) -> dict[str, Any]:
    return {
        "gate_version": gate_version,
        "fixture_set_version": FIXTURE_SET_VERSION,
        "generator": f"{GENERATOR_NAME}@{GENERATOR_VERSION}",
        "gates": {
            gid: {
                "far": m["far"], "frr": m["frr"], "da": m["da"],
                "fa_cliff": m["fa_cliff"], "nondet": m["nondet"],
                "fixture_ids": m["fixture_ids"],
            }
            for gid, m in metrics.items()
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="gate-calibration")
    parser.add_argument("--fixtures-dir", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--results", type=Path, required=True)
    parser.add_argument("--baseline", type=Path, default=None)
    parser.add_argument("--holdout-blob", type=Path, default=None)
    args = parser.parse_args(argv)

    fixtures = load_dev_fixtures(args.fixtures_dir)
    splits_run = ["dev"]
    baseline = None
    fixtures_added: list[str] = []
    if args.baseline and args.baseline.exists():
        baseline = json.loads(args.baseline.read_text(encoding="utf-8"))
        known = set()
        for entry in (baseline.get("gates") or {}).values():
            known.update(entry.get("fixture_ids") or [])
        fixtures_added = sorted(
            fx.fixture_id for fx in fixtures if fx.fixture_id not in known)
    if args.holdout_blob:
        from .holdout import (
            assert_no_dev_leak, load_or_create_key, unseal_fixtures,
        )

        blob = json.loads(args.holdout_blob.read_text(encoding="utf-8"))
        assert_no_dev_leak(fixtures, blob)
        fixtures = fixtures + unseal_fixtures(blob, load_or_create_key())
        splits_run.append("holdout")

    results = run_battery(fixtures)
    metrics = gate_metrics(results)
    regressions = find_regressions(metrics, baseline)
    try:
        gate_version = subprocess.run(
            ["git", "rev-parse", "HEAD"], capture_output=True, text=True,
            check=True).stdout.strip()
    except Exception:
        gate_version = "unknown"

    with args.results.open("w", encoding="utf-8") as handle:
        for result in results:
            fx: Fixture = result["fixture"]
            for run in result["runs"]:
                handle.write(json.dumps({
                    "fixture_id": fx.fixture_id,
                    "gate_id": fx.gate_id,
                    "split": fx.split,
                    "expected": fx.expected_verdict,
                    "actual": run["actual"],
                    "produced_code": run["produced_code"],
                    "diagnostic": run["diagnostic"],
                }) + "\n")
    args.report.write_text(
        render_report(
            metrics, regressions, gate_version=gate_version,
            fixtures_added=fixtures_added, splits_run=splits_run),
        encoding="utf-8")
    if args.baseline:
        # Design 4.2 step 5: the baseline moves forward only once the
        # report has been written -- worse numbers included.
        args.baseline.write_text(
            json.dumps(_baseline_payload(metrics, gate_version), indent=1),
            encoding="utf-8")
    print(
        f"battery complete: {len(fixtures)} fixtures, "
        f"{len(regressions)} regression/finding entries; report at "
        f"{args.report}")
    return 0  # reporting only: never a veto (design 4.5)


if __name__ == "__main__":
    sys.exit(main())
