"""Generic tenant experiment-project runner (Consult Series E / INTAKE #26).

Provides declarative pre-registration freezing, self-collected provenance and
dataset-hash enforcement, zero-budget control-gate voiding, deterministic
kill-line and promotion-criteria evaluation, cross-restart evaluation-budget
accounting, and tamper-evident hash-chained verdict logging.

Layer-rule compliant: zero domain- or project-specific identifiers.
"""

from .contract import (
    ALLOWED_COMPARISON_OPS,
    FORBIDDEN_SOURCE_TOKENS,
    ControlCheckResult,
    DatasetRow,
    DatasetSnapshot,
    ExperimentLedgerEntry,
    ExperimentMetrics,
    ExperimentVerdict,
    KillLineRule,
    PreRegistrationSpec,
    PromotionCriterion,
    canonical_json,
    compare_metric,
    sha256_text,
    validate_dataset_snapshot,
)
from .runner import (
    EvaluationBudgetExhaustedError,
    ExperimentLedger,
    ExperimentProjectRunner,
    ExperimentRunResult,
    evaluate_experiment,
    render_readout_markdown,
)

__all__ = [
    "ALLOWED_COMPARISON_OPS",
    "FORBIDDEN_SOURCE_TOKENS",
    "ControlCheckResult",
    "DatasetRow",
    "DatasetSnapshot",
    "EvaluationBudgetExhaustedError",
    "ExperimentLedger",
    "ExperimentLedgerEntry",
    "ExperimentMetrics",
    "ExperimentProjectRunner",
    "ExperimentRunResult",
    "ExperimentVerdict",
    "KillLineRule",
    "PreRegistrationSpec",
    "PromotionCriterion",
    "canonical_json",
    "compare_metric",
    "evaluate_experiment",
    "render_readout_markdown",
    "sha256_text",
    "validate_dataset_snapshot",
]
