"""CLI entrypoint for bounded pre-registered experiment projects."""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

from .contract import (
    ControlCheckResult,
    DatasetRow,
    DatasetSnapshot,
    ExperimentMetrics,
    KillLineRule,
    PreRegistrationSpec,
    PromotionCriterion,
)
from .runner import ExperimentLedger, ExperimentProjectRunner


def _run_demo(as_json: bool) -> int:
    with tempfile.TemporaryDirectory(prefix="freetalon_exp_demo_") as tmp:
        rows = tuple(
            DatasetRow(
                row_id=f"obs-{i:03d}",
                source_kind="self_collected",
                payload={"delta": 0.012 if i % 2 == 0 else 0.008},
            )
            for i in range(60)
        )
        snapshot = DatasetSnapshot(snapshot_id="demo-snapshot-v1", rows=rows)
        spec = PreRegistrationSpec(
            experiment_id="demo-event-study-v1",
            hypothesis="Self-collected signal events exhibit positive net effect after costs.",
            dataset_manifest_sha256=snapshot.manifest_sha256(),
            min_sample_size=50,
            max_evaluations=3,
            kill_lines=(
                KillLineRule("kill_nonpositive", "net_effect_mean", "<=", 0.0),
                KillLineRule("kill_high_fdr", "fdr_q_value", ">=", 0.10),
            ),
            promotion_criteria=(
                PromotionCriterion("bar_effect", "net_effect_mean", ">=", 0.005),
                PromotionCriterion("bar_fdr", "fdr_q_value", "<", 0.05),
            ),
        )

        def _study(snap: DatasetSnapshot, _spec: PreRegistrationSpec) -> ExperimentMetrics:
            vals = [float(r.payload["delta"]) for r in snap.rows]
            mean_val = sum(vals) / len(vals)
            return ExperimentMetrics(
                sample_size=len(vals),
                values={"net_effect_mean": mean_val, "fdr_q_value": 0.018},
                control_checks=(
                    ControlCheckResult("window_bounds", True, "exact test window"),
                    ControlCheckResult("control_repro", True, "bit-for-bit match"),
                ),
            )

        runner = ExperimentProjectRunner(Path(tmp))
        result = runner.run(spec=spec, snapshot=snapshot, study_fn=_study, run_id="demo-001")
        chain_ok, errors = runner.ledger.verify_chain()

        if as_json:
            print(
                json.dumps(
                    {
                        "verdict": result.entry.verdict.value,
                        "registration_sha256": result.entry.registration_sha256,
                        "entry_sha256": result.entry.entry_sha256,
                        "evaluations_used": result.entry.evaluations_used_after,
                        "chain_ok": chain_ok,
                        "errors": errors,
                    },
                    indent=2,
                    sort_keys=True,
                )
            )
        else:
            print(result.readout_markdown)
        return 0 if chain_ok else 1


def _verify_ledger(path: str, as_json: bool) -> int:
    ledger = ExperimentLedger(Path(path))
    ok, errors = ledger.verify_chain()
    count = len(ledger.read_entries()) if ok else 0
    if as_json:
        print(json.dumps({"ok": ok, "entries": count, "errors": errors}, sort_keys=True))
    else:
        if ok:
            print(f"OK: {count} hash-chained ledger entries verified ({path})")
        else:
            print(f"FAIL: ledger verification errors in {path}:", file=sys.stderr)
            for err in errors:
                print(f"  - {err}", file=sys.stderr)
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python3 -m freetalon.experiment_project",
        description="FreeTalon bounded pre-registered experiment project runner",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_demo = sub.add_parser("demo", help="Run a self-contained paper-only demo study")
    p_demo.add_argument("--json", action="store_true", help="Emit JSON output")

    p_verify = sub.add_parser("verify-ledger", help="Verify a hash-chained experiment ledger")
    p_verify.add_argument("ledger_path", help="Path to experiment_ledger.jsonl")
    p_verify.add_argument("--json", action="store_true", help="Emit JSON output")

    args = parser.parse_args(argv)
    if args.command == "demo":
        return _run_demo(as_json=args.json)
    return _verify_ledger(args.ledger_path, as_json=args.json)


if __name__ == "__main__":
    raise SystemExit(main())
