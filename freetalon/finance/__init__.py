"""FreeTalon finance tenant deterministic evaluation primitives (paper/dry-run only)."""

from __future__ import annotations

from freetalon.finance.assessment import (
    FORBIDDEN_PNL_KEYS,
    AssessmentPrompt,
    CitationAuditResult,
    CitedClaim,
    ClaimRejection,
    FilingSpan,
    PnLLeakError,
    assert_pnl_blind_prompt,
    build_pnl_blind_assessment_prompt,
    strip_pnl_context,
    verify_cited_claims,
)
from freetalon.finance.episodes import (
    REASON_STOP_LOSS,
    REASON_TAKE_PROFIT,
    REASON_TIME_STOP,
    STATUS_CLOSED,
    STATUS_OPEN,
    STATUS_UNRESOLVED_SERIES,
    BatchCloseSummary,
    EpisodeEvaluation,
    EpisodeSpec,
    PriceBar,
    evaluate_episode,
    evaluate_episodes_batch,
)

__all__ = [
    "AssessmentPrompt",
    "BatchCloseSummary",
    "CitationAuditResult",
    "CitedClaim",
    "ClaimRejection",
    "EpisodeEvaluation",
    "EpisodeSpec",
    "FORBIDDEN_PNL_KEYS",
    "FilingSpan",
    "PnLLeakError",
    "PriceBar",
    "REASON_STOP_LOSS",
    "REASON_TAKE_PROFIT",
    "REASON_TIME_STOP",
    "STATUS_CLOSED",
    "STATUS_OPEN",
    "STATUS_UNRESOLVED_SERIES",
    "assert_pnl_blind_prompt",
    "build_pnl_blind_assessment_prompt",
    "evaluate_episode",
    "evaluate_episodes_batch",
    "strip_pnl_context",
    "verify_cited_claims",
]
