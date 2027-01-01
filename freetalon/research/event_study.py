"""Track 2: Rigorous pre-event market-model event study engine (CAR)."""

from __future__ import annotations

import bisect
import hashlib
import json
import math
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from .association import SeriesPoint, SignalEvent, index_series_by_entity, validate_provenance


@dataclass(frozen=True)
class EventStudySpec:
    """Pre-registered event study specification."""

    study_id: str
    estimation_bars: int = 30
    pre_event_gap_bars: int = 2
    event_pre_bars: int = 0
    event_post_bars: int = 5
    min_estimation_bars: int = 15
    dedupe_window_bars: int = 5

    def __post_init__(self) -> None:
        if not self.study_id.strip():
            raise ValueError("study_id must be non-empty")
        if self.estimation_bars < 5 or self.min_estimation_bars < 5:
            raise ValueError("estimation_bars and min_estimation_bars must be >= 5")
        if self.pre_event_gap_bars < 1:
            raise ValueError("pre_event_gap_bars must be >= 1 to prevent leakage")
        if self.event_pre_bars < 0 or self.event_post_bars < 1:
            raise ValueError("event_pre_bars >= 0 and event_post_bars >= 1 required")
        if self.dedupe_window_bars < 0:
            raise ValueError("dedupe_window_bars must be >= 0")

    def spec_sha256(self) -> str:
        payload = json.dumps(
            {
                "study_id": self.study_id,
                "estimation_bars": self.estimation_bars,
                "pre_event_gap_bars": self.pre_event_gap_bars,
                "event_pre_bars": self.event_pre_bars,
                "event_post_bars": self.event_post_bars,
                "min_estimation_bars": self.min_estimation_bars,
                "dedupe_window_bars": self.dedupe_window_bars,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class EventWindowResult:
    """Per-event abnormal return summary."""

    signal_id: str
    entity: str
    event_timestamp_s: int
    direction: int
    alpha: float
    beta: float
    car: float
    estimation_n: int
    event_bars: int

    def to_dict(self) -> Dict[str, object]:
        return {
            "signal_id": self.signal_id,
            "entity": self.entity,
            "event_timestamp_s": self.event_timestamp_s,
            "direction": self.direction,
            "alpha": round(self.alpha, 8),
            "beta": round(self.beta, 6),
            "car": round(self.car, 8),
            "estimation_n": self.estimation_n,
            "event_bars": self.event_bars,
        }


@dataclass(frozen=True)
class EventStudyReport:
    """Aggregate cross-sectional event study readout."""

    study_id: str
    spec_sha256: str
    n_events_input: int
    n_events_evaluated: int
    n_events_deduped: int
    n_events_skipped: int
    mean_car: float
    std_car: float
    t_stat: float
    hit_rate: float
    results: Tuple[EventWindowResult, ...]

    def to_dict(self) -> Dict[str, object]:
        return {
            "study_id": self.study_id,
            "spec_sha256": self.spec_sha256,
            "n_events_input": self.n_events_input,
            "n_events_evaluated": self.n_events_evaluated,
            "n_events_deduped": self.n_events_deduped,
            "n_events_skipped": self.n_events_skipped,
            "mean_car": round(self.mean_car, 8),
            "std_car": round(self.std_car, 8),
            "t_stat": round(self.t_stat, 6),
            "hit_rate": round(self.hit_rate, 6),
            "results": [r.to_dict() for r in self.results],
        }


def _bar_returns(ts: Sequence[int], closes: Sequence[float]) -> Tuple[List[int], List[float]]:
    """Compute 1-bar simple returns indexed by bar timestamp (len - 1)."""
    ret_ts: List[int] = []
    rets: List[float] = []
    for i in range(1, len(ts)):
        ret_ts.append(ts[i])
        rets.append((closes[i] / closes[i - 1]) - 1.0)
    return ret_ts, rets


def _fit_ols(x: Sequence[float], y: Sequence[float]) -> Tuple[float, float]:
    """Fit simple OLS y = alpha + beta * x; fallback to beta=0 if var(x)==0."""
    n = len(x)
    if n == 0:
        return 0.0, 0.0
    mx = sum(x) / n
    my = sum(y) / n
    sxx = sum((xi - mx) ** 2 for xi in x)
    if sxx <= 1e-15:
        return my, 0.0
    sxy = sum((xi - mx) * (yi - my) for xi, yi in zip(x, y))
    beta = sxy / sxx
    alpha = my - beta * mx
    return alpha, beta


def run_event_study(
    spec: EventStudySpec,
    series: Iterable[SeriesPoint],
    events: Iterable[SignalEvent],
    *,
    benchmark_series: Optional[Iterable[SeriesPoint]] = None,
) -> EventStudyReport:
    """Run a pre-registered event study with strictly pre-event market model."""
    indexed = index_series_by_entity(series)
    ret_map: Dict[str, Tuple[List[int], List[float]]] = {
        ent: _bar_returns(ts, closes) for ent, (ts, closes) in indexed.items()
    }

    bench_by_ts: Optional[Dict[int, float]] = None
    if benchmark_series is not None:
        bench_idx = index_series_by_entity(benchmark_series)
        if len(bench_idx) != 1:
            raise ValueError("benchmark_series must contain exactly one benchmark entity")
        _, (b_ts, b_closes) = next(iter(bench_idx.items()))
        br_ts, br_vals = _bar_returns(b_ts, b_closes)
        bench_by_ts = dict(zip(br_ts, br_vals))

    sorted_events = sorted(
        events, key=lambda e: (e.entity, e.timestamp_s, e.signal_id)
    )
    for ev in sorted_events:
        validate_provenance(ev.provenance, context=f"SignalEvent({ev.signal_id})")

    last_accepted_idx: Dict[str, int] = {}
    results: List[EventWindowResult] = []
    n_deduped = 0
    n_skipped = 0

    for ev in sorted_events:
        pair = ret_map.get(ev.entity)
        if not pair:
            n_skipped += 1
            continue
        r_ts, r_vals = pair
        t0_idx = bisect.bisect_left(r_ts, ev.timestamp_s)
        ev_start = t0_idx - spec.event_pre_bars
        ev_end = t0_idx + spec.event_post_bars  # exclusive: [ev_start, ev_end)
        est_end = ev_start - spec.pre_event_gap_bars
        est_start = max(0, est_end - spec.estimation_bars)

        if ev_start < 0 or ev_end > len(r_ts) or (est_end - est_start) < spec.min_estimation_bars:
            n_skipped += 1
            continue

        prev_idx = last_accepted_idx.get(ev.entity)
        if prev_idx is not None and (t0_idx - prev_idx) < spec.dedupe_window_bars:
            n_deduped += 1
            continue

        est_y: List[float] = []
        est_x: List[float] = []
        if bench_by_ts is not None:
            for i in range(est_start, est_end):
                bm = bench_by_ts.get(r_ts[i])
                if bm is not None:
                    est_x.append(bm)
                    est_y.append(r_vals[i])
            if len(est_y) < spec.min_estimation_bars:
                n_skipped += 1
                continue
            alpha, beta = _fit_ols(est_x, est_y)
        else:
            est_y = list(r_vals[est_start:est_end])
            alpha = sum(est_y) / len(est_y)
            beta = 0.0

        car = 0.0
        ev_count = 0
        for i in range(ev_start, ev_end):
            if bench_by_ts is not None:
                bm = bench_by_ts.get(r_ts[i])
                if bm is None:
                    ev_count = 0
                    break
                expected = alpha + beta * bm
            else:
                expected = alpha
            car += ev.direction * (r_vals[i] - expected)
            ev_count += 1

        if ev_count == 0:
            n_skipped += 1
            continue

        last_accepted_idx[ev.entity] = t0_idx
        results.append(
            EventWindowResult(
                signal_id=ev.signal_id,
                entity=ev.entity,
                event_timestamp_s=r_ts[t0_idx],
                direction=ev.direction,
                alpha=alpha,
                beta=beta,
                car=car,
                estimation_n=len(est_y),
                event_bars=ev_count,
            )
        )

    n_eval = len(results)
    if n_eval == 0:
        return EventStudyReport(
            study_id=spec.study_id,
            spec_sha256=spec.spec_sha256(),
            n_events_input=len(sorted_events),
            n_events_evaluated=0,
            n_events_deduped=n_deduped,
            n_events_skipped=n_skipped,
            mean_car=0.0,
            std_car=0.0,
            t_stat=0.0,
            hit_rate=0.0,
            results=(),
        )

    cars = [r.car for r in results]
    mean_car = sum(cars) / n_eval
    var_car = sum((c - mean_car) ** 2 for c in cars) / (n_eval - 1) if n_eval > 1 else 0.0
    std_car = math.sqrt(var_car)
    t_stat = (mean_car / (std_car / math.sqrt(n_eval))) if std_car > 1e-12 else 0.0
    hit_rate = sum(1 for c in cars if c > 0.0) / n_eval

    return EventStudyReport(
        study_id=spec.study_id,
        spec_sha256=spec.spec_sha256(),
        n_events_input=len(sorted_events),
        n_events_evaluated=n_eval,
        n_events_deduped=n_deduped,
        n_events_skipped=n_skipped,
        mean_car=mean_car,
        std_car=std_car,
        t_stat=t_stat,
        hit_rate=hit_rate,
        results=tuple(results),
    )
