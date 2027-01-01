"""Hermetic unit tests for freetalon.experiment_project (Consult Series E / INTAKE #26)."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from freetalon.experiment_project import (
    ControlCheckResult,
    DatasetRow,
    DatasetSnapshot,
    EvaluationBudgetExhaustedError,
    ExperimentLedger,
    ExperimentMetrics,
    ExperimentProjectRunner,
    ExperimentVerdict,
    KillLineRule,
    PreRegistrationSpec,
    PromotionCriterion,
)


def _make_snapshot(
    n: int = 60, *, source_kind: str = "self_collected", snapshot_id: str = "snap-001"
) -> DatasetSnapshot:
    rows = tuple(
        DatasetRow(
            row_id=f"row-{i:03d}",
            source_kind=source_kind,
            payload={"value": 0.01 + (i % 5) * 0.001},
        )
        for i in range(n)
    )
    return DatasetSnapshot(snapshot_id=snapshot_id, rows=rows)


def _make_spec(snapshot: DatasetSnapshot, *, max_evaluations: int = 2) -> PreRegistrationSpec:
    return PreRegistrationSpec(
        experiment_id="study-alpha-v1",
        hypothesis="Self-collected signal produces positive net effect above threshold.",
        dataset_manifest_sha256=snapshot.manifest_sha256(),
        min_sample_size=50,
        max_evaluations=max_evaluations,
        kill_lines=(
            KillLineRule("kill_nonpositive", "net_effect_mean", "<=", 0.0),
            KillLineRule("kill_high_fdr", "fdr_q_value", ">=", 0.10),
        ),
        promotion_criteria=(
            PromotionCriterion("bar_effect", "net_effect_mean", ">=", 0.005),
            PromotionCriterion("bar_fdr", "fdr_q_value", "<", 0.05),
        ),
    )


class TestExperimentProject(unittest.TestCase):
    def test_preregistration_validation_and_hash_determinism(self) -> None:
        snap = _make_snapshot()
        spec1 = _make_spec(snap)
        spec2 = _make_spec(snap)
        self.assertEqual(spec1.registration_sha256(), spec2.registration_sha256())

        # Rejects non-paper mode.
        with self.assertRaises(ValueError):
            PreRegistrationSpec(
                experiment_id="bad-mode",
                hypothesis="x",
                dataset_manifest_sha256=snap.manifest_sha256(),
                kill_lines=(KillLineRule("k1", "m", "<=", 0.0),),
                promotion_criteria=(PromotionCriterion("p1", "m", ">=", 0.1),),
                mode="live_money",
            )

        # Rejects forbidden provenance kinds in allowed_source_kinds.
        with self.assertRaises(ValueError):
            PreRegistrationSpec(
                experiment_id="bad-prov",
                hypothesis="x",
                dataset_manifest_sha256=snap.manifest_sha256(),
                kill_lines=(KillLineRule("k1", "m", "<=", 0.0),),
                promotion_criteria=(PromotionCriterion("p1", "m", ">=", 0.1),),
                allowed_source_kinds=("self_collected", "gap-fill"),
            )

        # Rejects empty kill lines.
        with self.assertRaises(ValueError):
            PreRegistrationSpec(
                experiment_id="no-kill",
                hypothesis="x",
                dataset_manifest_sha256=snap.manifest_sha256(),
                kill_lines=(),
                promotion_criteria=(PromotionCriterion("p1", "m", ">=", 0.1),),
            )

    def test_provenance_and_dataset_hash_void_without_burning_budget(self) -> None:
        clean_snap = _make_snapshot()
        spec = _make_spec(clean_snap, max_evaluations=1)

        # Build a contaminated snapshot with a gap-fill row.
        bad_rows = list(clean_snap.rows[:-1]) + [
            DatasetRow(row_id="row-059", source_kind="gap-fill", payload={"value": 0.01})
        ]
        contaminated_snap = DatasetSnapshot(snapshot_id="snap-001", rows=tuple(bad_rows))

        called = False

        def _should_not_run(_snap: DatasetSnapshot, _spec: PreRegistrationSpec) -> ExperimentMetrics:
            nonlocal called
            called = True
            return ExperimentMetrics(sample_size=60, values={"net_effect_mean": 0.02, "fdr_q_value": 0.01})

        with tempfile.TemporaryDirectory() as tmp:
            runner = ExperimentProjectRunner(tmp)
            res = runner.run(spec=spec, snapshot=contaminated_snap, study_fn=_should_not_run, run_id="r-void-prov")
            self.assertFalse(called)
            self.assertEqual(res.entry.verdict, ExperimentVerdict.VOID_CONTROL_FAIL)
            self.assertFalse(res.entry.consumes_evaluation)
            self.assertEqual(res.entry.evaluations_used_after, 0)
            self.assertTrue(any("dataset_hash_mismatch" in v for v in res.entry.provenance_violations))
            self.assertTrue(any("gap-fill" in v for v in res.entry.provenance_violations))

    def test_control_gate_failure_voids_with_zero_evaluations_consumed(self) -> None:
        snap = _make_snapshot()
        spec = _make_spec(snap, max_evaluations=1)

        def _failing_control(_snap: DatasetSnapshot, _spec: PreRegistrationSpec) -> ExperimentMetrics:
            return ExperimentMetrics(
                sample_size=60,
                values={"net_effect_mean": 0.02, "fdr_q_value": 0.01},
                control_checks=(
                    ControlCheckResult("window_bounds", False, "2 extra days leaked into TEST"),
                ),
            )

        with tempfile.TemporaryDirectory() as tmp:
            runner = ExperimentProjectRunner(tmp)
            res = runner.run(spec=spec, snapshot=snap, study_fn=_failing_control, run_id="r-ctrl-fail")
            self.assertEqual(res.entry.verdict, ExperimentVerdict.VOID_CONTROL_FAIL)
            self.assertFalse(res.entry.consumes_evaluation)
            self.assertEqual(res.entry.evaluations_used_after, 0)
            self.assertEqual(runner.ledger.evaluations_used(spec.experiment_id), 0)

            # Because the voided run consumed 0 evaluations, the 1 allowed evaluation can still run.
            def _passing(_snap: DatasetSnapshot, _spec: PreRegistrationSpec) -> ExperimentMetrics:
                return ExperimentMetrics(
                    sample_size=60,
                    values={"net_effect_mean": 0.012, "fdr_q_value": 0.02},
                    control_checks=(ControlCheckResult("window_bounds", True, "exact"),),
                )

            res2 = runner.run(spec=spec, snapshot=snap, study_fn=_passing, run_id="r-pass")
            self.assertEqual(res2.entry.verdict, ExperimentVerdict.PROMOTED_PAPER)
            self.assertTrue(res2.entry.consumes_evaluation)
            self.assertEqual(res2.entry.evaluations_used_after, 1)

    def test_kill_line_breach_records_rejected_killed(self) -> None:
        snap = _make_snapshot()
        spec = _make_spec(snap, max_evaluations=3)

        def _killed(_snap: DatasetSnapshot, _spec: PreRegistrationSpec) -> ExperimentMetrics:
            return ExperimentMetrics(
                sample_size=60,
                values={"net_effect_mean": -0.002, "fdr_q_value": 0.25},
                control_checks=(ControlCheckResult("window_bounds", True),),
            )

        with tempfile.TemporaryDirectory() as tmp:
            runner = ExperimentProjectRunner(tmp)
            res = runner.run(spec=spec, snapshot=snap, study_fn=_killed, run_id="r-killed")
            self.assertEqual(res.entry.verdict, ExperimentVerdict.REJECTED_KILLED)
            self.assertEqual(res.entry.breached_kill_lines, ("kill_nonpositive", "kill_high_fdr"))
            self.assertTrue(res.preregistration_path.exists())
            self.assertTrue(res.verdict_path.exists())

    def test_sample_size_shortfall_is_inconclusive(self) -> None:
        snap = _make_snapshot(n=20)
        spec = _make_spec(snap, max_evaluations=2)

        def _small_n(_snap: DatasetSnapshot, _spec: PreRegistrationSpec) -> ExperimentMetrics:
            return ExperimentMetrics(
                sample_size=20,
                values={"net_effect_mean": 0.05, "fdr_q_value": 0.01},
            )

        with tempfile.TemporaryDirectory() as tmp:
            runner = ExperimentProjectRunner(tmp)
            res = runner.run(spec=spec, snapshot=snap, study_fn=_small_n, run_id="r-small")
            self.assertEqual(res.entry.verdict, ExperimentVerdict.INCONCLUSIVE)
            self.assertTrue(res.entry.consumes_evaluation)
            self.assertEqual(res.entry.evaluations_used_after, 1)

    def test_evaluation_budget_enforced_across_restarts(self) -> None:
        snap = _make_snapshot()
        spec = _make_spec(snap, max_evaluations=1)

        def _ok(_snap: DatasetSnapshot, _spec: PreRegistrationSpec) -> ExperimentMetrics:
            return ExperimentMetrics(
                sample_size=60,
                values={"net_effect_mean": 0.003, "fdr_q_value": 0.04},
            )

        with tempfile.TemporaryDirectory() as tmp:
            r1 = ExperimentProjectRunner(tmp).run(spec=spec, snapshot=snap, study_fn=_ok, run_id="r-1")
            # Meets no kill line, but fails bar_effect (>= 0.005) -> REJECTED_KILLED.
            self.assertEqual(r1.entry.verdict, ExperimentVerdict.REJECTED_KILLED)
            self.assertEqual(r1.entry.unmet_promotion_criteria, ("bar_effect",))

            # Fresh runner instance (simulating process restart) must refuse a 2nd evaluation.
            r2 = ExperimentProjectRunner(tmp)
            with self.assertRaises(EvaluationBudgetExhaustedError):
                r2.run(spec=spec, snapshot=snap, study_fn=_ok, run_id="r-2")

    def test_hash_chained_ledger_detects_tampering(self) -> None:
        snap = _make_snapshot()
        spec = _make_spec(snap, max_evaluations=3)

        def _ok(_snap: DatasetSnapshot, _spec: PreRegistrationSpec) -> ExperimentMetrics:
            return ExperimentMetrics(
                sample_size=60,
                values={"net_effect_mean": 0.01, "fdr_q_value": 0.02},
            )

        with tempfile.TemporaryDirectory() as tmp:
            runner = ExperimentProjectRunner(tmp)
            runner.run(spec=spec, snapshot=snap, study_fn=_ok, run_id="r-1")
            runner.run(spec=spec, snapshot=snap, study_fn=_ok, run_id="r-2")

            ok, errors = runner.ledger.verify_chain()
            self.assertTrue(ok, errors)
            self.assertEqual(errors, [])

            # Tamper a single field in line 1 and re-verify.
            raw = runner.ledger.path.read_text(encoding="utf-8")
            tampered = raw.replace('"sample_size":60', '"sample_size":61', 1)
            runner.ledger.path.write_text(tampered, encoding="utf-8")

            ok2, errors2 = ExperimentLedger(runner.ledger.path).verify_chain()
            self.assertFalse(ok2)
            self.assertTrue(any("entry_sha256 tampered" in e for e in errors2))

    def test_cli_demo_and_verify_ledger(self) -> None:
        proc = subprocess.run(
            [sys.executable, "-m", "freetalon.experiment_project", "demo", "--json"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(data["verdict"], "PROMOTED_PAPER")
        self.assertTrue(data["chain_ok"])
        self.assertEqual(data["evaluations_used"], 1)

        with tempfile.TemporaryDirectory() as tmp:
            snap = _make_snapshot()
            spec = _make_spec(snap, max_evaluations=2)
            runner = ExperimentProjectRunner(tmp)
            runner.run(
                spec=spec,
                snapshot=snap,
                study_fn=lambda _s, _p: ExperimentMetrics(
                    sample_size=60,
                    values={"net_effect_mean": 0.01, "fdr_q_value": 0.02},
                ),
                run_id="cli-v1",
            )
            vproc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "freetalon.experiment_project",
                    "verify-ledger",
                    str(runner.ledger.path),
                    "--json",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(vproc.returncode, 0, vproc.stderr)
            vdata = json.loads(vproc.stdout)
            self.assertTrue(vdata["ok"])
            self.assertEqual(vdata["entries"], 1)


if __name__ == "__main__":
    unittest.main()
