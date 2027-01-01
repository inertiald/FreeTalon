"""Runner, deterministic evaluator, and hash-chained ledger for experiment projects."""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from .contract import (
    DatasetSnapshot,
    ExperimentLedgerEntry,
    ExperimentMetrics,
    ExperimentVerdict,
    PreRegistrationSpec,
    canonical_json,
    sha256_text,
    validate_dataset_snapshot,
)


GENESIS_PREV_HASH = "0" * 64


class EvaluationBudgetExhaustedError(RuntimeError):
    """Raised when an experiment has already spent its pre-registered evaluations."""


@dataclass(frozen=True)
class EvaluationOutcome:
    """Pure evaluation result prior to ledger persistence."""

    verdict: ExperimentVerdict
    consumes_evaluation: bool
    breached_kill_lines: tuple[str, ...]
    unmet_promotion_criteria: tuple[str, ...]
    failed_controls: tuple[str, ...]
    provenance_violations: tuple[str, ...]


@dataclass(frozen=True)
class ExperimentRunResult:
    """Complete durable output of a single bounded experiment run."""

    entry: ExperimentLedgerEntry
    run_dir: Path
    preregistration_path: Path
    verdict_path: Path
    ledger_path: Path
    readout_markdown: str


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp_", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _compute_entry_sha256(payload_without_hash: Mapping[str, Any]) -> str:
    return sha256_text(canonical_json(payload_without_hash))


def evaluate_experiment(
    spec: PreRegistrationSpec,
    snapshot: DatasetSnapshot,
    metrics: ExperimentMetrics | None,
) -> EvaluationOutcome:
    """Evaluate a pre-registered experiment with strict deterministic precedence.

    Precedence:
    1. Dataset hash / provenance violations -> VOID_CONTROL_FAIL (0 evals consumed)
    2. Failed control checks (or missing metrics) -> VOID_CONTROL_FAIL (0 evals consumed)
    3. Sample size below min_sample_size -> INCONCLUSIVE (1 eval consumed)
    4. Any kill line breached -> REJECTED_KILLED (1 eval consumed)
    5. All promotion criteria satisfied -> PROMOTED_PAPER (1 eval consumed)
    6. Otherwise -> REJECTED_KILLED (1 eval consumed)
    """
    provenance_violations = validate_dataset_snapshot(spec, snapshot)
    if provenance_violations:
        return EvaluationOutcome(
            verdict=ExperimentVerdict.VOID_CONTROL_FAIL,
            consumes_evaluation=False,
            breached_kill_lines=(),
            unmet_promotion_criteria=(),
            failed_controls=(),
            provenance_violations=provenance_violations,
        )

    if metrics is None:
        return EvaluationOutcome(
            verdict=ExperimentVerdict.VOID_CONTROL_FAIL,
            consumes_evaluation=False,
            breached_kill_lines=(),
            unmet_promotion_criteria=(),
            failed_controls=("missing_metrics",),
            provenance_violations=(),
        )

    failed_controls = tuple(
        f"{c.check_id}: {c.detail}".strip(": ")
        for c in metrics.control_checks
        if not c.passed
    )
    if failed_controls:
        return EvaluationOutcome(
            verdict=ExperimentVerdict.VOID_CONTROL_FAIL,
            consumes_evaluation=False,
            breached_kill_lines=(),
            unmet_promotion_criteria=(),
            failed_controls=failed_controls,
            provenance_violations=(),
        )

    if metrics.sample_size < spec.min_sample_size:
        return EvaluationOutcome(
            verdict=ExperimentVerdict.INCONCLUSIVE,
            consumes_evaluation=True,
            breached_kill_lines=(),
            unmet_promotion_criteria=(),
            failed_controls=(),
            provenance_violations=(),
        )

    breached_kill_lines = tuple(
        rule.rule_id for rule in spec.kill_lines if rule.is_breached(metrics.values)
    )
    unmet_promotion_criteria = tuple(
        crit.criterion_id
        for crit in spec.promotion_criteria
        if not crit.is_satisfied(metrics.values)
    )

    if breached_kill_lines:
        return EvaluationOutcome(
            verdict=ExperimentVerdict.REJECTED_KILLED,
            consumes_evaluation=True,
            breached_kill_lines=breached_kill_lines,
            unmet_promotion_criteria=unmet_promotion_criteria,
            failed_controls=(),
            provenance_violations=(),
        )

    if not unmet_promotion_criteria:
        return EvaluationOutcome(
            verdict=ExperimentVerdict.PROMOTED_PAPER,
            consumes_evaluation=True,
            breached_kill_lines=(),
            unmet_promotion_criteria=(),
            failed_controls=(),
            provenance_violations=(),
        )

    return EvaluationOutcome(
        verdict=ExperimentVerdict.REJECTED_KILLED,
        consumes_evaluation=True,
        breached_kill_lines=(),
        unmet_promotion_criteria=unmet_promotion_criteria,
        failed_controls=(),
        provenance_violations=(),
    )


class ExperimentLedger:
    """Append-only, hash-chained JSONL ledger recording experiment verdicts."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def read_entries(self) -> list[ExperimentLedgerEntry]:
        """Load all persisted ledger entries in order."""
        if not self.path.exists():
            return []
        entries: list[ExperimentLedgerEntry] = []
        raw_lines = self.path.read_text(encoding="utf-8").splitlines()
        for idx, line in enumerate(raw_lines, start=1):
            stripped = line.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise ValueError(f"Invalid JSON on ledger line {idx}: {exc}") from exc
            entries.append(
                ExperimentLedgerEntry(
                    run_id=str(obj["run_id"]),
                    experiment_id=str(obj["experiment_id"]),
                    registration_sha256=str(obj["registration_sha256"]),
                    dataset_sha256=str(obj["dataset_sha256"]),
                    timestamp_utc=str(obj["timestamp_utc"]),
                    verdict=ExperimentVerdict(obj["verdict"]),
                    consumes_evaluation=bool(obj["consumes_evaluation"]),
                    evaluations_used_after=int(obj["evaluations_used_after"]),
                    max_evaluations=int(obj["max_evaluations"]),
                    sample_size=int(obj["sample_size"]),
                    metrics={str(k): float(v) for k, v in obj.get("metrics", {}).items()},
                    breached_kill_lines=tuple(obj.get("breached_kill_lines", ())),
                    unmet_promotion_criteria=tuple(obj.get("unmet_promotion_criteria", ())),
                    failed_controls=tuple(obj.get("failed_controls", ())),
                    provenance_violations=tuple(obj.get("provenance_violations", ())),
                    prev_entry_sha256=str(obj["prev_entry_sha256"]),
                    entry_sha256=str(obj["entry_sha256"]),
                )
            )
        return entries

    def evaluations_used(self, experiment_id: str) -> int:
        """Count prior runs that consumed evaluation budget for experiment_id."""
        return sum(
            1
            for e in self.read_entries()
            if e.experiment_id == experiment_id and e.consumes_evaluation
        )

    def last_entry_sha256(self) -> str:
        entries = self.read_entries()
        return entries[-1].entry_sha256 if entries else GENESIS_PREV_HASH

    def append(self, entry_fields: Mapping[str, Any]) -> ExperimentLedgerEntry:
        """Seal and atomically append a new hash-chained entry."""
        existing_entries = self.read_entries()
        prev_hash = (
            existing_entries[-1].entry_sha256 if existing_entries else GENESIS_PREV_HASH
        )
        payload = dict(entry_fields)
        payload["prev_entry_sha256"] = prev_hash
        payload.pop("entry_sha256", None)
        entry_hash = _compute_entry_sha256(payload)
        payload["entry_sha256"] = entry_hash

        lines = [canonical_json(e.to_dict()) for e in existing_entries]
        lines.append(canonical_json(payload))
        _atomic_write_text(self.path, "\n".join(lines) + "\n")

        return ExperimentLedgerEntry(
            run_id=str(payload["run_id"]),
            experiment_id=str(payload["experiment_id"]),
            registration_sha256=str(payload["registration_sha256"]),
            dataset_sha256=str(payload["dataset_sha256"]),
            timestamp_utc=str(payload["timestamp_utc"]),
            verdict=ExperimentVerdict(payload["verdict"]),
            consumes_evaluation=bool(payload["consumes_evaluation"]),
            evaluations_used_after=int(payload["evaluations_used_after"]),
            max_evaluations=int(payload["max_evaluations"]),
            sample_size=int(payload["sample_size"]),
            metrics={str(k): float(v) for k, v in payload.get("metrics", {}).items()},
            breached_kill_lines=tuple(payload.get("breached_kill_lines", ())),
            unmet_promotion_criteria=tuple(payload.get("unmet_promotion_criteria", ())),
            failed_controls=tuple(payload.get("failed_controls", ())),
            provenance_violations=tuple(payload.get("provenance_violations", ())),
            prev_entry_sha256=prev_hash,
            entry_sha256=entry_hash,
        )

    def verify_chain(self) -> tuple[bool, list[str]]:
        """Verify every entry's hash and prev_entry_sha256 linkage."""
        errors: list[str] = []
        try:
            entries = self.read_entries()
        except Exception as exc:
            return False, [str(exc)]

        expected_prev = GENESIS_PREV_HASH
        for idx, entry in enumerate(entries, start=1):
            if entry.prev_entry_sha256 != expected_prev:
                errors.append(
                    f"line {idx} ({entry.run_id}): prev_entry_sha256 mismatch "
                    f"(expected {expected_prev[:12]}, got {entry.prev_entry_sha256[:12]})"
                )
            d = entry.to_dict()
            recorded_hash = d.pop("entry_sha256")
            recomputed = _compute_entry_sha256(d)
            if recorded_hash != recomputed:
                errors.append(
                    f"line {idx} ({entry.run_id}): entry_sha256 tampered "
                    f"(expected {recomputed[:12]}, got {recorded_hash[:12]})"
                )
            expected_prev = recorded_hash
        return (len(errors) == 0), errors


def render_readout_markdown(
    spec: PreRegistrationSpec, entry: ExperimentLedgerEntry
) -> str:
    """Render a concise, audit-ready Markdown readout for an experiment run."""
    lines = [
        f"# Experiment Readout — `{spec.experiment_id}` (`{entry.run_id}`)",
        "",
        f"- **Verdict:** `{entry.verdict.value}`",
        f"- **Mode:** `{spec.mode}` (paper-only; real money stays behind human cliff edge)",
        f"- **Pre-registration SHA-256:** `{entry.registration_sha256}`",
        f"- **Dataset SHA-256:** `{entry.dataset_sha256}`",
        f"- **Evaluations Used:** `{entry.evaluations_used_after}/{entry.max_evaluations}` "
        f"(consumed this run: `{entry.consumes_evaluation}`)",
        f"- **Sample Size:** `{entry.sample_size}` (min required: `{spec.min_sample_size}`)",
        f"- **Ledger Entry SHA-256:** `{entry.entry_sha256}`",
        "",
        "## Metrics",
    ]
    if entry.metrics:
        for key in sorted(entry.metrics):
            lines.append(f"- `{key}`: `{entry.metrics[key]:.6g}`")
    else:
        lines.append("- *(none recorded — voided before scoring)*")

    if entry.provenance_violations:
        lines.append("")
        lines.append("## Provenance / Dataset Violations")
        for item in entry.provenance_violations:
            lines.append(f"- {item}")

    if entry.failed_controls:
        lines.append("")
        lines.append("## Failed Control Checks")
        for item in entry.failed_controls:
            lines.append(f"- {item}")

    if entry.breached_kill_lines:
        lines.append("")
        lines.append("## Breached Kill Lines")
        for item in entry.breached_kill_lines:
            lines.append(f"- `{item}`")

    if entry.unmet_promotion_criteria:
        lines.append("")
        lines.append("## Unmet Promotion Criteria")
        for item in entry.unmet_promotion_criteria:
            lines.append(f"- `{item}`")

    return "\n".join(lines) + "\n"


class ExperimentProjectRunner:
    """Executes bounded pre-registered tenant experiments with durable ledgering."""

    def __init__(self, project_dir: str | Path) -> None:
        self.project_dir = Path(project_dir)
        self.ledger = ExperimentLedger(self.project_dir / "experiment_ledger.jsonl")

    def run(
        self,
        *,
        spec: PreRegistrationSpec,
        snapshot: DatasetSnapshot,
        study_fn: Callable[[DatasetSnapshot, PreRegistrationSpec], ExperimentMetrics],
        run_id: str | None = None,
        now_utc: datetime | None = None,
    ) -> ExperimentRunResult:
        """Freeze pre-registration, gate provenance/budget, run study, and seal verdict."""
        ts = now_utc or datetime.now(timezone.utc)
        ts_iso = ts.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        effective_run_id = run_id or f"{spec.experiment_id}-{ts.strftime('%Y%m%dT%H%M%SZ')}"

        used_before = self.ledger.evaluations_used(spec.experiment_id)
        if used_before >= spec.max_evaluations:
            raise EvaluationBudgetExhaustedError(
                f"Experiment {spec.experiment_id!r} exhausted evaluation budget "
                f"({used_before}/{spec.max_evaluations})"
            )

        reg_sha = spec.registration_sha256()
        dataset_sha = snapshot.manifest_sha256()

        run_dir = self.project_dir / "runs" / effective_run_id
        prereg_path = run_dir / "preregistration.json"
        verdict_path = run_dir / "verdict.json"

        prereg_doc = {
            "run_id": effective_run_id,
            "timestamp_utc": ts_iso,
            "registration_sha256": reg_sha,
            "spec": spec.to_dict(),
        }
        _atomic_write_text(prereg_path, json.dumps(prereg_doc, indent=2, sort_keys=True) + "\n")

        # Gate provenance and dataset hash BEFORE invoking the study callable.
        pre_violations = validate_dataset_snapshot(spec, snapshot)
        if pre_violations:
            metrics: ExperimentMetrics | None = None
            outcome = evaluate_experiment(spec, snapshot, None)
        else:
            metrics = study_fn(snapshot, spec)
            outcome = evaluate_experiment(spec, snapshot, metrics)

        used_after = used_before + (1 if outcome.consumes_evaluation else 0)
        entry = self.ledger.append(
            {
                "run_id": effective_run_id,
                "experiment_id": spec.experiment_id,
                "registration_sha256": reg_sha,
                "dataset_sha256": dataset_sha,
                "timestamp_utc": ts_iso,
                "verdict": outcome.verdict.value,
                "consumes_evaluation": outcome.consumes_evaluation,
                "evaluations_used_after": used_after,
                "max_evaluations": spec.max_evaluations,
                "sample_size": metrics.sample_size if metrics is not None else 0,
                "metrics": dict(metrics.values) if metrics is not None else {},
                "breached_kill_lines": list(outcome.breached_kill_lines),
                "unmet_promotion_criteria": list(outcome.unmet_promotion_criteria),
                "failed_controls": list(outcome.failed_controls),
                "provenance_violations": list(outcome.provenance_violations),
            }
        )

        readout_md = render_readout_markdown(spec, entry)
        verdict_doc = {
            "entry": entry.to_dict(),
            "readout_markdown": readout_md,
        }
        _atomic_write_text(verdict_path, json.dumps(verdict_doc, indent=2, sort_keys=True) + "\n")

        return ExperimentRunResult(
            entry=entry,
            run_dir=run_dir,
            preregistration_path=prereg_path,
            verdict_path=verdict_path,
            ledger_path=self.ledger.path,
            readout_markdown=readout_md,
        )
