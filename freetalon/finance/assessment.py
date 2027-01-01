"""Cited-clause + PnL-blind assessment prompts and claim verifier.

Implements the second MEGATRON-10 finance-tenant requirement:
- The LLM assessor NEVER sees paper-book PnL, win rate, equity curves,
  drawdowns, or prior episode outcome history ("the LLM never sees its
  own PnL").
- Every claim produced by the assessor must quote an exact verbatim span
  from the supplied source filing excerpts, verified deterministically.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any, Mapping, Sequence


class PnLLeakError(ValueError):
    """Raised when paper-book PnL or outcome history leaks into an assessment prompt."""


FORBIDDEN_PNL_KEYS = frozenset(
    {
        "pnl",
        "p_and_l",
        "realized_pnl",
        "unrealized_pnl",
        "paper_pnl",
        "paper_book",
        "paper_ledger",
        "equity_curve",
        "final_equity",
        "win_rate",
        "hit_rate",
        "sharpe",
        "drawdown",
        "max_drawdown",
        "max_drawdown_pct",
        "outcome_history",
        "prior_outcomes",
        "episode_outcomes",
        "closed_episodes",
        "portfolio_return",
        "total_return_pct",
        "cumulative_return",
        "book_value",
        "scorecard",
    }
)

_FORBIDDEN_PNL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("pnl_mention", re.compile(r"\b(?:realized|unrealized|paper|book|portfolio)\s+p\s*&?\s*l\b", re.I)),
    ("pnl_token", re.compile(r"\b(?:realized_pnl|unrealized_pnl|paper_pnl|paper_book)\b", re.I)),
    ("outcome_history", re.compile(r"\b(?:outcome\s+history|prior\s+outcomes|episode\s+outcomes|closed\s+episodes)\b", re.I)),
    ("win_rate", re.compile(r"\b(?:win\s+rate|hit\s+rate|equity\s+curve|max\s+drawdown|sharpe\s+ratio)\b", re.I)),
    ("previous_calls", re.compile(r"\b(?:your\s+previous\s+calls|past\s+paper\s+trades|cumulative\s+return)\b", re.I)),
)

_WS_RE = re.compile(r"\s+")


def _norm_ws(text: str) -> str:
    return _WS_RE.sub(" ", text).strip()


@dataclass(frozen=True)
class FilingSpan:
    """Immutable verbatim excerpt from a self-collected filing or primary document."""

    span_id: str
    doc_id: str
    section: str
    text: str
    source: str = ""
    start_offset: int | None = None
    end_offset: int | None = None

    def __post_init__(self) -> None:
        if not self.span_id.strip():
            raise ValueError("span_id must be non-empty")
        if not self.doc_id.strip():
            raise ValueError("doc_id must be non-empty")
        if not self.text.strip():
            raise ValueError("FilingSpan.text must be non-empty")

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.text.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class AssessmentPrompt:
    """Rendered PnL-blind assessment prompt with audit metadata."""

    symbol: str
    prompt_text: str
    span_ids: tuple[str, ...]
    stripped_pnl_keys: tuple[str, ...]
    prompt_sha256: str


@dataclass(frozen=True)
class CitedClaim:
    """Single structured claim emitted by the assessor with verbatim filing quote."""

    claim: str
    span_id: str
    quote: str
    stance: str = "neutral"

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> "CitedClaim":
        return cls(
            claim=str(raw.get("claim", "")).strip(),
            span_id=str(raw.get("span_id", "")).strip(),
            quote=str(raw.get("quote", "")).strip(),
            stance=str(raw.get("stance", "neutral")).strip().lower() or "neutral",
        )


@dataclass(frozen=True)
class ClaimRejection:
    """Reason a single assessor claim failed deterministic citation verification."""

    index: int
    span_id: str
    reason: str


@dataclass(frozen=True)
class CitationAuditResult:
    """Deterministic verification outcome across all assessor claims."""

    valid: bool
    verified_claims: tuple[CitedClaim, ...]
    rejections: tuple[ClaimRejection, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid": self.valid,
            "verified_count": len(self.verified_claims),
            "rejected_count": len(self.rejections),
            "rejections": [
                {"index": r.index, "span_id": r.span_id, "reason": r.reason}
                for r in self.rejections
            ],
        }


def strip_pnl_context(context: Mapping[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Recursively remove forbidden PnL / outcome-history keys from a context dict."""
    stripped: list[str] = []

    def _clean(obj: Any, prefix: str) -> Any:
        if isinstance(obj, Mapping):
            out: dict[str, Any] = {}
            for key, val in obj.items():
                key_str = str(key)
                path = f"{prefix}.{key_str}" if prefix else key_str
                if key_str.lower() in FORBIDDEN_PNL_KEYS:
                    stripped.append(path)
                    continue
                out[key_str] = _clean(val, path)
            return out
        if isinstance(obj, list):
            return [_clean(item, f"{prefix}[{idx}]") for idx, item in enumerate(obj)]
        return obj

    cleaned = _clean(dict(context), "")
    return cleaned, stripped


def assert_pnl_blind_prompt(prompt: str) -> None:
    """Raise ``PnLLeakError`` if a prompt leaks paper-book PnL or outcome history."""
    for label, pattern in _FORBIDDEN_PNL_PATTERNS:
        match = pattern.search(prompt)
        if match is not None:
            raise PnLLeakError(
                f"PnL-blind invariant violated ({label}): matched {match.group(0)!r}"
            )


def build_pnl_blind_assessment_prompt(
    symbol: str,
    filing_spans: Sequence[FilingSpan],
    *,
    context: Mapping[str, Any] | None = None,
    question: str = "",
) -> AssessmentPrompt:
    """Build a strictly PnL-blind, cited-clause assessment prompt."""
    clean_symbol = symbol.strip().upper()
    if not clean_symbol:
        raise ValueError("symbol must be non-empty")
    if not filing_spans:
        raise ValueError("filing_spans must contain at least one FilingSpan")

    seen_ids: set[str] = set()
    for span in filing_spans:
        if span.span_id in seen_ids:
            raise ValueError(f"duplicate span_id: {span.span_id!r}")
        seen_ids.add(span.span_id)

    sanitized_ctx: dict[str, Any] = {}
    stripped: list[str] = []
    if context:
        sanitized_ctx, stripped = strip_pnl_context(context)

    lines = [
        f"You are assessing primary filing evidence for {clean_symbol}.",
        "Rules:",
        "1. Base every claim strictly on the numbered filing spans below.",
        "2. For every claim, quote the exact verbatim substring from the cited span.",
        "3. Do not speculate beyond the quoted text; omit any claim that lacks a verbatim quote.",
        '4. Respond as JSON: {"claims": [{"claim": "...", "span_id": "...", "quote": "...", "stance": "positive|negative|neutral"}]}.',
        "",
    ]
    if question.strip():
        lines.append(f"Assessment Question: {question.strip()}")
        lines.append("")
    if sanitized_ctx:
        lines.append("Non-Outcome Context:")
        lines.append(json.dumps(sanitized_ctx, indent=2, sort_keys=True))
        lines.append("")

    lines.append("Filing Spans:")
    for span in filing_spans:
        meta = f"[{span.span_id}] doc={span.doc_id} section={span.section}"
        if span.source:
            meta += f" source={span.source}"
        lines.append(meta)
        lines.append(span.text.strip())
        lines.append("")

    prompt_text = "\n".join(lines).rstrip() + "\n"
    assert_pnl_blind_prompt(prompt_text)

    return AssessmentPrompt(
        symbol=clean_symbol,
        prompt_text=prompt_text,
        span_ids=tuple(s.span_id for s in filing_spans),
        stripped_pnl_keys=tuple(stripped),
        prompt_sha256=hashlib.sha256(prompt_text.encode("utf-8")).hexdigest(),
    )


def verify_cited_claims(
    claims: Sequence[CitedClaim | Mapping[str, Any]],
    filing_spans: Sequence[FilingSpan],
    *,
    min_quote_chars: int = 12,
) -> CitationAuditResult:
    """Deterministically verify that every claim quotes its cited filing span verbatim."""
    if min_quote_chars < 1:
        raise ValueError("min_quote_chars must be >= 1")
    span_index = {s.span_id: _norm_ws(s.text) for s in filing_spans}

    verified: list[CitedClaim] = []
    rejections: list[ClaimRejection] = []

    if not claims:
        return CitationAuditResult(
            valid=False,
            verified_claims=(),
            rejections=(ClaimRejection(index=0, span_id="", reason="no claims provided"),),
        )

    for idx, raw in enumerate(claims):
        claim = raw if isinstance(raw, CitedClaim) else CitedClaim.from_mapping(raw)
        if not claim.claim:
            rejections.append(ClaimRejection(idx, claim.span_id, "empty claim text"))
            continue
        if not claim.span_id or claim.span_id not in span_index:
            rejections.append(
                ClaimRejection(idx, claim.span_id, f"unknown span_id {claim.span_id!r}")
            )
            continue
        norm_quote = _norm_ws(claim.quote)
        if len(norm_quote) < min_quote_chars:
            rejections.append(
                ClaimRejection(
                    idx,
                    claim.span_id,
                    f"quote too short ({len(norm_quote)} < {min_quote_chars} chars)",
                )
            )
            continue
        if norm_quote not in span_index[claim.span_id]:
            rejections.append(
                ClaimRejection(
                    idx,
                    claim.span_id,
                    "quote not found verbatim in cited filing span",
                )
            )
            continue
        verified.append(claim)

    return CitationAuditResult(
        valid=len(rejections) == 0 and len(verified) > 0,
        verified_claims=tuple(verified),
        rejections=tuple(rejections),
    )
