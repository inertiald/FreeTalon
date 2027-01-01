"""Declarative contract types for bounded pre-registered experiment projects."""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Mapping, Sequence


ALLOWED_COMPARISON_OPS = frozenset({"<", "<=", ">", ">=", "=="})

# Tokens that indicate blended, backfilled, or non-self-collected provenance.
FORBIDDEN_SOURCE_TOKENS = frozenset(
    {
        "gap-fill",
        "gap_fill",
        "backfill",
        "third-party",
        "third_party",
        "blended",
        "synthetic",
        "external-fallback",
        "external_fallback",
    }
)


class ExperimentVerdict(str, Enum):
    """Deterministic terminal verdicts for a bounded experiment run."""

    PROMOTED_PAPER = "PROMOTED_PAPER"
    REJECTED_KILLED = "REJECTED_KILLED"
    INCONCLUSIVE = "INCONCLUSIVE"
    VOID_CONTROL_FAIL = "VOID_CONTROL_FAIL"


def canonical_json(obj: Any) -> str:
    """Return deterministic compact UTF-8 JSON for hashing and signing."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def sha256_text(text: str) -> str:
    """Return lowercase hex SHA-256 digest of a UTF-8 string."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _validate_finite_float(value: float, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a finite number, got {type(value).__name__}")
    fval = float(value)
    if not math.isfinite(fval):
        raise ValueError(f"{label} must be finite, got {value!r}")
    return fval


def _has_forbidden_source_token(source_kind: str) -> str | None:
    norm = source_kind.strip().lower()
    if not norm:
        return "empty_source_kind"
    for token in FORBIDDEN_SOURCE_TOKENS:
        if token in norm:
            return token
    return None


def compare_metric(actual: float, op: str, threshold: float) -> bool:
    """Evaluate `actual <op> threshold` for an allowlisted comparison operator."""
    if op not in ALLOWED_COMPARISON_OPS:
        raise ValueError(f"Unsupported comparison operator: {op!r}")
    a = _validate_finite_float(actual, "actual")
    t = _validate_finite_float(threshold, "threshold")
    if op == "<":
        return a < t
    if op == "<=":
        return a <= t
    if op == ">":
        return a > t
    if op == ">=":
        return a >= t
    return a == t


@dataclass(frozen=True)
class KillLineRule:
    """Falsification rule that kills a candidate when its condition is TRUE."""

    rule_id: str
    metric: str
    op: str
    threshold: float
    rationale: str = ""

    def __post_init__(self) -> None:
        if not self.rule_id or not self.rule_id.strip():
            raise ValueError("KillLineRule.rule_id must be non-empty")
        if not self.metric or not self.metric.strip():
            raise ValueError("KillLineRule.metric must be non-empty")
        if self.op not in ALLOWED_COMPARISON_OPS:
            raise ValueError(f"KillLineRule.op must be one of {sorted(ALLOWED_COMPARISON_OPS)}")
        _validate_finite_float(self.threshold, "KillLineRule.threshold")

    def is_breached(self, metrics: Mapping[str, float]) -> bool:
        """Return True if the metric is missing or satisfies the kill condition."""
        if self.metric not in metrics:
            return True
        return compare_metric(metrics[self.metric], self.op, self.threshold)

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "metric": self.metric,
            "op": self.op,
            "threshold": float(self.threshold),
            "rationale": self.rationale,
        }


@dataclass(frozen=True)
class PromotionCriterion:
    """Positive bar rule that must evaluate TRUE for paper promotion."""

    criterion_id: str
    metric: str
    op: str
    threshold: float
    rationale: str = ""

    def __post_init__(self) -> None:
        if not self.criterion_id or not self.criterion_id.strip():
            raise ValueError("PromotionCriterion.criterion_id must be non-empty")
        if not self.metric or not self.metric.strip():
            raise ValueError("PromotionCriterion.metric must be non-empty")
        if self.op not in ALLOWED_COMPARISON_OPS:
            raise ValueError(
                f"PromotionCriterion.op must be one of {sorted(ALLOWED_COMPARISON_OPS)}"
            )
        _validate_finite_float(self.threshold, "PromotionCriterion.threshold")

    def is_satisfied(self, metrics: Mapping[str, float]) -> bool:
        """Return True only when the metric is present and satisfies the bar."""
        if self.metric not in metrics:
            return False
        return compare_metric(metrics[self.metric], self.op, self.threshold)

    def to_dict(self) -> dict[str, Any]:
        return {
            "criterion_id": self.criterion_id,
            "metric": self.metric,
            "op": self.op,
            "threshold": float(self.threshold),
            "rationale": self.rationale,
        }


@dataclass(frozen=True)
class PreRegistrationSpec:
    """Immutable pre-registration contract declared by a tenant experiment project."""

    experiment_id: str
    hypothesis: str
    dataset_manifest_sha256: str
    kill_lines: tuple[KillLineRule, ...]
    promotion_criteria: tuple[PromotionCriterion, ...]
    min_sample_size: int = 30
    max_evaluations: int = 3
    allowed_source_kinds: tuple[str, ...] = ("self_collected",)
    mode: str = "paper_only"
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.experiment_id or not self.experiment_id.strip():
            raise ValueError("experiment_id must be non-empty")
        if not self.hypothesis or not self.hypothesis.strip():
            raise ValueError("hypothesis must be non-empty")
        if not self.dataset_manifest_sha256 or len(self.dataset_manifest_sha256.strip()) < 16:
            raise ValueError("dataset_manifest_sha256 must be a valid digest string")
        if self.mode != "paper_only":
            raise ValueError(
                "PreRegistrationSpec.mode must be 'paper_only'; real-money actions "
                "require a separate cliff-edge approval gate"
            )
        if not self.kill_lines:
            raise ValueError("PreRegistrationSpec requires at least one kill line")
        if not self.promotion_criteria:
            raise ValueError("PreRegistrationSpec requires at least one promotion criterion")
        if isinstance(self.min_sample_size, bool) or self.min_sample_size < 1:
            raise ValueError("min_sample_size must be >= 1")
        if isinstance(self.max_evaluations, bool) or self.max_evaluations < 1:
            raise ValueError("max_evaluations must be >= 1")
        if not self.allowed_source_kinds:
            raise ValueError("allowed_source_kinds must be non-empty")
        for kind in self.allowed_source_kinds:
            bad = _has_forbidden_source_token(kind)
            if bad is not None:
                raise ValueError(
                    f"allowed_source_kinds cannot permit forbidden provenance token {bad!r} "
                    f"(got {kind!r})"
                )

    def to_dict(self) -> dict[str, Any]:
        return {
            "experiment_id": self.experiment_id,
            "hypothesis": self.hypothesis,
            "dataset_manifest_sha256": self.dataset_manifest_sha256,
            "min_sample_size": self.min_sample_size,
            "max_evaluations": self.max_evaluations,
            "allowed_source_kinds": list(self.allowed_source_kinds),
            "mode": self.mode,
            "kill_lines": [k.to_dict() for k in self.kill_lines],
            "promotion_criteria": [c.to_dict() for c in self.promotion_criteria],
            "metadata": dict(self.metadata),
        }

    def registration_sha256(self) -> str:
        """Deterministic SHA-256 hash of the frozen pre-registration contract."""
        return sha256_text(canonical_json(self.to_dict()))


@dataclass(frozen=True)
class DatasetRow:
    """Single provenance-tagged observation in a frozen experiment snapshot."""

    row_id: str
    source_kind: str
    payload: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "row_id": self.row_id,
            "source_kind": self.source_kind,
            "payload": dict(self.payload),
        }


@dataclass(frozen=True)
class DatasetSnapshot:
    """Frozen input dataset snapshot with deterministic content hashing."""

    snapshot_id: str
    rows: tuple[DatasetRow, ...]

    def manifest_sha256(self) -> str:
        """Order-preserving SHA-256 digest over snapshot_id and all rows."""
        body = {
            "snapshot_id": self.snapshot_id,
            "rows": [r.to_dict() for r in self.rows],
        }
        return sha256_text(canonical_json(body))


@dataclass(frozen=True)
class ControlCheckResult:
    """Outcome of a pre-scoring control gate (e.g. window bounds, determinism)."""

    check_id: str
    passed: bool
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "check_id": self.check_id,
            "passed": bool(self.passed),
            "detail": self.detail,
        }


@dataclass(frozen=True)
class ExperimentMetrics:
    """Measured outputs returned by the tenant study callable."""

    sample_size: int
    values: Mapping[str, float]
    control_checks: tuple[ControlCheckResult, ...] = ()
    notes: str = ""

    def __post_init__(self) -> None:
        if isinstance(self.sample_size, bool) or self.sample_size < 0:
            raise ValueError("ExperimentMetrics.sample_size must be >= 0")
        for key, val in self.values.items():
            _validate_finite_float(val, f"metrics[{key!r}]")


@dataclass(frozen=True)
class ExperimentLedgerEntry:
    """Single hash-chained record in the append-only experiment verdict ledger."""

    run_id: str
    experiment_id: str
    registration_sha256: str
    dataset_sha256: str
    timestamp_utc: str
    verdict: ExperimentVerdict
    consumes_evaluation: bool
    evaluations_used_after: int
    max_evaluations: int
    sample_size: int
    metrics: Mapping[str, float]
    breached_kill_lines: tuple[str, ...]
    unmet_promotion_criteria: tuple[str, ...]
    failed_controls: tuple[str, ...]
    provenance_violations: tuple[str, ...]
    prev_entry_sha256: str
    entry_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "experiment_id": self.experiment_id,
            "registration_sha256": self.registration_sha256,
            "dataset_sha256": self.dataset_sha256,
            "timestamp_utc": self.timestamp_utc,
            "verdict": self.verdict.value,
            "consumes_evaluation": self.consumes_evaluation,
            "evaluations_used_after": self.evaluations_used_after,
            "max_evaluations": self.max_evaluations,
            "sample_size": self.sample_size,
            "metrics": {k: float(v) for k, v in self.metrics.items()},
            "breached_kill_lines": list(self.breached_kill_lines),
            "unmet_promotion_criteria": list(self.unmet_promotion_criteria),
            "failed_controls": list(self.failed_controls),
            "provenance_violations": list(self.provenance_violations),
            "prev_entry_sha256": self.prev_entry_sha256,
            "entry_sha256": self.entry_sha256,
        }


def validate_dataset_snapshot(
    spec: PreRegistrationSpec, snapshot: DatasetSnapshot
) -> tuple[str, ...]:
    """Verify dataset hash and per-row provenance against the pre-registration.

    Returns a tuple of violation strings (empty tuple means clean).
    """
    violations: list[str] = []
    actual_sha = snapshot.manifest_sha256()
    if actual_sha != spec.dataset_manifest_sha256:
        violations.append(
            f"dataset_hash_mismatch: expected {spec.dataset_manifest_sha256}, "
            f"got {actual_sha}"
        )
    allowed = {k.strip().lower() for k in spec.allowed_source_kinds}
    for row in snapshot.rows:
        kind = row.source_kind.strip().lower()
        bad_tok = _has_forbidden_source_token(kind)
        if bad_tok is not None:
            violations.append(
                f"row {row.row_id!r}: forbidden provenance token {bad_tok!r} "
                f"in source_kind={row.source_kind!r}"
            )
        elif kind not in allowed:
            violations.append(
                f"row {row.row_id!r}: source_kind={row.source_kind!r} not in "
                f"allowed_source_kinds={sorted(allowed)}"
            )
    return tuple(violations)
