"""Track 1: Rapid event/signal association mining with strict provenance & FDR."""

from __future__ import annotations

import bisect
import math
import random
from dataclasses import dataclass
from typing import Dict, Iterable, List, Mapping, Sequence, Tuple

ALLOWED_PROVENANCE = frozenset({"self-collected", "self_collected"})
FORBIDDEN_PROVENANCE_TOKENS = (
    "gap-fill",
    "gap_fill",
    "backfill",
    "third-party",
    "third_party",
    "blended",
    "synthetic",
    "yahoo-finance",
    "yahoo_finance",
)


class ProvenanceError(ValueError):
    """Raised when an input row violates self-collected-only provenance."""


def validate_provenance(provenance: str, *, context: str = "row") -> str:
    """Validate that a row's provenance is strictly self-collected."""
    norm = (provenance or "").strip().lower()
    for token in FORBIDDEN_PROVENANCE_TOKENS:
        if token in norm:
            raise ProvenanceError(
                f"{context}: forbidden provenance token {token!r} in {provenance!r}"
            )
    if norm not in ALLOWED_PROVENANCE:
        raise ProvenanceError(
            f"{context}: provenance {provenance!r} is not self-collected"
        )
    return "self-collected"


@dataclass(frozen=True)
class SeriesPoint:
    """Single timestamped price observation for an entity."""

    entity: str
    timestamp_s: int
    close: float
    provenance: str = "self-collected"

    def __post_init__(self) -> None:
        validate_provenance(self.provenance, context=f"SeriesPoint({self.entity})")
        if self.close <= 0.0 or not math.isfinite(self.close):
            raise ValueError(f"SeriesPoint({self.entity}): close must be finite > 0")


@dataclass(frozen=True)
class SignalEvent:
    """Single timestamped candidate signal event for an entity."""

    signal_id: str
    entity: str
    timestamp_s: int
    direction: int = 1
    provenance: str = "self-collected"

    def __post_init__(self) -> None:
        validate_provenance(
            self.provenance, context=f"SignalEvent({self.signal_id}/{self.entity})"
        )
        if self.direction not in (-1, 1):
            raise ValueError("SignalEvent.direction must be +1 or -1")
        if not self.signal_id.strip():
            raise ValueError("SignalEvent.signal_id must be non-empty")


@dataclass(frozen=True)
class AssociationResult:
    """Summary statistics for one (signal_id, horizon_bars) association."""

    signal_id: str
    horizon_bars: int
    n_samples: int
    mean_return: float
    std_return: float
    hit_rate: float
    info_ratio: float
    t_stat: float
    p_value: float
    q_value: float

    def to_dict(self) -> Dict[str, object]:
        return {
            "signal_id": self.signal_id,
            "horizon_bars": self.horizon_bars,
            "n_samples": self.n_samples,
            "mean_return": round(self.mean_return, 8),
            "std_return": round(self.std_return, 8),
            "hit_rate": round(self.hit_rate, 6),
            "info_ratio": round(self.info_ratio, 6),
            "t_stat": round(self.t_stat, 6),
            "p_value": round(self.p_value, 6),
            "q_value": round(self.q_value, 6),
        }


def index_series_by_entity(
    series: Iterable[SeriesPoint],
) -> Dict[str, Tuple[List[int], List[float]]]:
    """Group and chronologically sort series points per entity."""
    buckets: Dict[str, List[SeriesPoint]] = {}
    for pt in series:
        validate_provenance(pt.provenance, context=f"SeriesPoint({pt.entity})")
        buckets.setdefault(pt.entity, []).append(pt)
    indexed: Dict[str, Tuple[List[int], List[float]]] = {}
    for entity, pts in buckets.items():
        pts.sort(key=lambda p: p.timestamp_s)
        ts = [p.timestamp_s for p in pts]
        closes = [p.close for p in pts]
        indexed[entity] = (ts, closes)
    return indexed


def compute_aligned_forward_returns(
    events: Sequence[SignalEvent],
    indexed_series: Mapping[str, Tuple[List[int], List[float]]],
    horizon_bars: int,
) -> List[Tuple[int, float]]:
    """Compute strictly no-lookahead (entry_timestamp_s, signed_return) pairs.

    Entry occurs at the first bar with ``bar_ts >= event.timestamp_s`` and exit
    occurs at ``entry_idx + horizon_bars``. Events lacking an entry or exit bar
    are skipped without lookahead or interpolation.
    """
    if horizon_bars < 1:
        raise ValueError("horizon_bars must be >= 1")
    out: List[Tuple[int, float]] = []
    for ev in sorted(events, key=lambda e: (e.timestamp_s, e.entity, e.signal_id)):
        pair = indexed_series.get(ev.entity)
        if not pair:
            continue
        ts, closes = pair
        idx = bisect.bisect_left(ts, ev.timestamp_s)
        exit_idx = idx + horizon_bars
        if idx >= len(ts) or exit_idx >= len(ts):
            continue
        raw_ret = (closes[exit_idx] / closes[idx]) - 1.0
        out.append((ts[idx], ev.direction * raw_ret))
    return out


def _sign_flip_p_value(
    returns: Sequence[float], *, n_permutations: int, seed: int
) -> float:
    """Deterministic two-sided sign-flip permutation p-value around zero."""
    n = len(returns)
    if n == 0:
        return 1.0
    obs = abs(sum(returns) / n)
    if obs == 0.0:
        return 1.0
    rng = random.Random(seed)
    ge_count = 0
    for _ in range(n_permutations):
        perm_sum = 0.0
        for r in returns:
            perm_sum += r if rng.getrandbits(1) else -r
        if abs(perm_sum / n) >= obs - 1e-15:
            ge_count += 1
    return (ge_count + 1) / (n_permutations + 1)


def benjamini_hochberg(p_values: Sequence[float]) -> List[float]:
    """Compute Benjamini-Hochberg FDR-adjusted q-values (monotone in rank)."""
    m = len(p_values)
    if m == 0:
        return []
    order = sorted(range(m), key=lambda i: p_values[i])
    q_vals = [1.0] * m
    running_min = 1.0
    for rank in range(m, 0, -1):
        idx = order[rank - 1]
        adj = (p_values[idx] * m) / rank
        running_min = min(running_min, adj, 1.0)
        q_vals[idx] = max(0.0, running_min)
    return q_vals


def mine_signal_associations(
    series: Iterable[SeriesPoint],
    events: Iterable[SignalEvent],
    horizons: Sequence[int] = (1, 5, 10),
    *,
    min_samples: int = 5,
    n_permutations: int = 500,
    seed: int = 42,
) -> List[AssociationResult]:
    """Mine forward-return associations across all (signal_id, horizon) pairs."""
    indexed = index_series_by_entity(series)
    by_signal: Dict[str, List[SignalEvent]] = {}
    for ev in events:
        validate_provenance(ev.provenance, context=f"SignalEvent({ev.signal_id})")
        by_signal.setdefault(ev.signal_id, []).append(ev)

    raw_rows: List[Tuple[str, int, int, float, float, float, float, float, float]] = []
    for sig_idx, signal_id in enumerate(sorted(by_signal)):
        sig_events = by_signal[signal_id]
        for h_idx, horizon in enumerate(horizons):
            aligned = compute_aligned_forward_returns(sig_events, indexed, horizon)
            rets = [r for _, r in aligned]
            n = len(rets)
            if n < min_samples:
                continue
            mean_r = sum(rets) / n
            var = sum((r - mean_r) ** 2 for r in rets) / (n - 1) if n > 1 else 0.0
            std_r = math.sqrt(var)
            hit_rate = sum(1 for r in rets if r > 0.0) / n
            info_ratio = (mean_r / std_r) if std_r > 1e-12 else 0.0
            t_stat = (mean_r / (std_r / math.sqrt(n))) if std_r > 1e-12 else 0.0
            p_val = _sign_flip_p_value(
                rets,
                n_permutations=n_permutations,
                seed=seed + sig_idx * 1009 + h_idx * 37,
            )
            raw_rows.append(
                (signal_id, horizon, n, mean_r, std_r, hit_rate, info_ratio, t_stat, p_val)
            )

    q_vals = benjamini_hochberg([row[8] for row in raw_rows])
    results = [
        AssociationResult(
            signal_id=row[0],
            horizon_bars=row[1],
            n_samples=row[2],
            mean_return=row[3],
            std_return=row[4],
            hit_rate=row[5],
            info_ratio=row[6],
            t_stat=row[7],
            p_value=row[8],
            q_value=q_vals[i],
        )
        for i, row in enumerate(raw_rows)
    ]
    results.sort(key=lambda r: (r.q_value, r.p_value, -abs(r.t_stat), r.signal_id, r.horizon_bars))
    return results
