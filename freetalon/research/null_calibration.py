"""Track 3: Synthetic null calibration & antagonistic paper-promotion gate."""

from __future__ import annotations

import bisect
import math
import random
from dataclasses import dataclass
from typing import Dict, Iterable, List, Sequence, Tuple

from .association import (
    SeriesPoint,
    SignalEvent,
    compute_aligned_forward_returns,
    index_series_by_entity,
    validate_provenance,
)


@dataclass(frozen=True)
class NullCalibrationConfig:
    """Configuration for circular-shift synthetic null calibration."""

    horizon_bars: int = 5
    n_worlds: int = 200
    alpha: float = 0.05
    seed: int = 1337

    def __post_init__(self) -> None:
        if self.horizon_bars < 1:
            raise ValueError("horizon_bars must be >= 1")
        if self.n_worlds < 20:
            raise ValueError("n_worlds must be >= 20")
        if not (0.0 < self.alpha < 1.0):
            raise ValueError("alpha must be in (0, 1)")


@dataclass(frozen=True)
class NullCalibrationReport:
    """Result of comparing an observed signal against synthetic null worlds."""

    signal_id: str
    horizon_bars: int
    n_samples: int
    n_worlds: int
    observed_mean_return: float
    null_mean: float
    null_p95: float
    empirical_p_value: float
    passed: bool

    def to_dict(self) -> Dict[str, object]:
        return {
            "signal_id": self.signal_id,
            "horizon_bars": self.horizon_bars,
            "n_samples": self.n_samples,
            "n_worlds": self.n_worlds,
            "observed_mean_return": round(self.observed_mean_return, 8),
            "null_mean": round(self.null_mean, 8),
            "null_p95": round(self.null_p95, 8),
            "empirical_p_value": round(self.empirical_p_value, 6),
            "passed": self.passed,
        }


@dataclass(frozen=True)
class AntagonisticGateConfig:
    """Pre-registered antagonistic checks required for paper-shadow promotion."""

    horizon_bars: int = 5
    min_samples: int = 12
    n_null_worlds: int = 200
    null_alpha: float = 0.05
    placebo_shift_bars: int = 7
    max_placebo_ratio: float = 0.50
    oos_fraction: float = 0.35
    embargo_bars: int = 5
    round_trip_cost_bps: float = 10.0
    seed: int = 1337


@dataclass(frozen=True)
class AntagonisticGateResult:
    """Final paper-only promotion verdict with per-check diagnostics."""

    signal_id: str
    verdict: str  # "PROMOTE_PAPER" or "REJECT"
    checks: Dict[str, bool]
    reasons: Tuple[str, ...]
    observed_mean_return: float
    net_mean_return_after_cost: float
    is_mean_return: float
    oos_mean_return: float
    placebo_mean_return: float
    null_report: NullCalibrationReport

    def to_dict(self) -> Dict[str, object]:
        return {
            "signal_id": self.signal_id,
            "verdict": self.verdict,
            "checks": dict(self.checks),
            "reasons": list(self.reasons),
            "observed_mean_return": round(self.observed_mean_return, 8),
            "net_mean_return_after_cost": round(self.net_mean_return_after_cost, 8),
            "is_mean_return": round(self.is_mean_return, 8),
            "oos_mean_return": round(self.oos_mean_return, 8),
            "placebo_mean_return": round(self.placebo_mean_return, 8),
            "null_report": self.null_report.to_dict(),
        }


def run_synthetic_null_calibration(
    signal_id: str,
    series: Iterable[SeriesPoint],
    events: Iterable[SignalEvent],
    config: NullCalibrationConfig = NullCalibrationConfig(),
) -> NullCalibrationReport:
    """Calibrate observed signal mean return against circular-shifted null worlds.

    Circularly shifting each entity's signal indices preserves both signal
    cadence and return autocorrelation while destroying true event alignment.
    """
    indexed = index_series_by_entity(series)
    sig_events = [ev for ev in events if ev.signal_id == signal_id]
    for ev in sig_events:
        validate_provenance(ev.provenance, context=f"SignalEvent({ev.signal_id})")

    aligned = compute_aligned_forward_returns(sig_events, indexed, config.horizon_bars)
    n_samples = len(aligned)
    if n_samples == 0:
        return NullCalibrationReport(
            signal_id=signal_id,
            horizon_bars=config.horizon_bars,
            n_samples=0,
            n_worlds=config.n_worlds,
            observed_mean_return=0.0,
            null_mean=0.0,
            null_p95=0.0,
            empirical_p_value=1.0,
            passed=False,
        )

    obs_mean = sum(r for _, r in aligned) / n_samples

    # Pre-index valid (entry_idx, direction) per entity for fast circular shifts
    entity_event_indices: Dict[str, List[Tuple[int, int]]] = {}
    for ev in sig_events:
        pair = indexed.get(ev.entity)
        if not pair:
            continue
        ts, _ = pair
        idx = bisect.bisect_left(ts, ev.timestamp_s)
        if idx + config.horizon_bars < len(ts):
            entity_event_indices.setdefault(ev.entity, []).append((idx, ev.direction))

    rng = random.Random(config.seed)
    null_means: List[float] = []
    ge_count = 0
    h = config.horizon_bars

    for _ in range(config.n_worlds):
        world_rets: List[float] = []
        for ent, idx_dirs in entity_event_indices.items():
            ts, closes = indexed[ent]
            valid_len = len(ts) - h
            if valid_len <= 1:
                continue
            # Non-zero circular shift across valid bar indices
            shift = rng.randint(1, valid_len - 1)
            for idx, direction in idx_dirs:
                shifted_idx = (idx + shift) % valid_len
                raw_r = (closes[shifted_idx + h] / closes[shifted_idx]) - 1.0
                world_rets.append(direction * raw_r)
        w_mean = (sum(world_rets) / len(world_rets)) if world_rets else 0.0
        null_means.append(w_mean)
        if w_mean >= obs_mean - 1e-15:
            ge_count += 1

    null_means.sort()
    null_mean = sum(null_means) / len(null_means)
    p95_idx = min(len(null_means) - 1, int(math.ceil(0.95 * len(null_means))) - 1)
    null_p95 = null_means[p95_idx]
    emp_p = (ge_count + 1) / (config.n_worlds + 1)
    passed = obs_mean > 0.0 and emp_p <= config.alpha

    return NullCalibrationReport(
        signal_id=signal_id,
        horizon_bars=config.horizon_bars,
        n_samples=n_samples,
        n_worlds=config.n_worlds,
        observed_mean_return=obs_mean,
        null_mean=null_mean,
        null_p95=null_p95,
        empirical_p_value=emp_p,
        passed=passed,
    )


def evaluate_antagonistic_gate(
    signal_id: str,
    series: Iterable[SeriesPoint],
    events: Iterable[SignalEvent],
    config: AntagonisticGateConfig = AntagonisticGateConfig(),
) -> AntagonisticGateResult:
    """Run all antagonistic tests and return a paper-only promotion verdict."""
    series_list = list(series)
    events_list = [ev for ev in events if ev.signal_id == signal_id]
    indexed = index_series_by_entity(series_list)

    null_report = run_synthetic_null_calibration(
        signal_id,
        series_list,
        events_list,
        NullCalibrationConfig(
            horizon_bars=config.horizon_bars,
            n_worlds=config.n_null_worlds,
            alpha=config.null_alpha,
            seed=config.seed,
        ),
    )

    aligned = compute_aligned_forward_returns(events_list, indexed, config.horizon_bars)
    aligned.sort(key=lambda pair: pair[0])
    n = len(aligned)
    obs_mean = (sum(r for _, r in aligned) / n) if n else 0.0

    # 1. Sample size
    check_min_samples = n >= config.min_samples

    # 2. Synthetic null calibration
    check_null = null_report.passed

    # 3. Placebo-shifted timestamps (shift entry index by +placebo_shift_bars)
    placebo_rets: List[float] = []
    h = config.horizon_bars
    for ev in events_list:
        pair = indexed.get(ev.entity)
        if not pair:
            continue
        ts, closes = pair
        idx = bisect.bisect_left(ts, ev.timestamp_s) + config.placebo_shift_bars
        if idx + h < len(ts):
            placebo_rets.append(ev.direction * ((closes[idx + h] / closes[idx]) - 1.0))
    placebo_mean = (sum(placebo_rets) / len(placebo_rets)) if placebo_rets else 0.0
    check_placebo = (
        obs_mean > 0.0
        and abs(placebo_mean) <= config.max_placebo_ratio * abs(obs_mean)
    )

    # 4. Purged walk-forward OOS split with embargo gap
    split_idx = max(1, int(round(n * (1.0 - config.oos_fraction))))
    is_slice = aligned[:split_idx]
    oos_start_ts = aligned[split_idx - 1][0] if is_slice else 0
    # Purge any OOS events within embargo_bars of the last IS timestamp
    # Estimate median bar spacing from indexed series
    spacings: List[int] = []
    for ts, _ in indexed.values():
        if len(ts) >= 2:
            spacings.append(ts[1] - ts[0])
    bar_step_s = min(spacings) if spacings else 1
    embargo_s = config.embargo_bars * max(1, bar_step_s)
    oos_slice = [pair for pair in aligned[split_idx:] if pair[0] >= oos_start_ts + embargo_s]

    is_mean = (sum(r for _, r in is_slice) / len(is_slice)) if is_slice else 0.0
    oos_mean = (sum(r for _, r in oos_slice) / len(oos_slice)) if oos_slice else 0.0
    check_oos = bool(is_slice) and bool(oos_slice) and is_mean > 0.0 and oos_mean > 0.0

    # 5. Transaction-cost haircut
    cost_frac = config.round_trip_cost_bps / 10_000.0
    net_mean = obs_mean - cost_frac
    check_cost = net_mean > 0.0

    checks = {
        "min_samples": check_min_samples,
        "null_calibration": check_null,
        "placebo_shift": check_placebo,
        "walk_forward_oos": check_oos,
        "cost_haircut": check_cost,
    }
    reasons: List[str] = []
    if not check_min_samples:
        reasons.append(f"insufficient samples: {n} < {config.min_samples}")
    if not check_null:
        reasons.append(
            f"failed null calibration: emp_p={null_report.empirical_p_value:.4f} > {config.null_alpha}"
        )
    if not check_placebo:
        reasons.append(
            f"failed placebo shift: placebo_mean={placebo_mean:.6f} vs obs={obs_mean:.6f}"
        )
    if not check_oos:
        reasons.append(
            f"failed walk-forward OOS: is_mean={is_mean:.6f}, oos_mean={oos_mean:.6f}, oos_n={len(oos_slice)}"
        )
    if not check_cost:
        reasons.append(
            f"failed cost haircut: net_mean={net_mean:.6f} after {config.round_trip_cost_bps} bps"
        )

    verdict = "PROMOTE_PAPER" if all(checks.values()) else "REJECT"
    return AntagonisticGateResult(
        signal_id=signal_id,
        verdict=verdict,
        checks=checks,
        reasons=tuple(reasons),
        observed_mean_return=obs_mean,
        net_mean_return_after_cost=net_mean,
        is_mean_return=is_mean,
        oos_mean_return=oos_mean,
        placebo_mean_return=placebo_mean,
        null_report=null_report,
    )
