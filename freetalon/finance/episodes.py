"""Deterministic episode-closing engine for the FreeTalon finance tenant.

Implements the MEGATRON-10 deterministic episode-closing requirement:
- Every open candidate episode carries explicit, machine-checked exit rules
  (fixed trading-day horizon, fixed calendar-day horizon, stop-loss, and/or
  take-profit).
- Closing decisions run in pure deterministic code rather than LLM judgment
  so eligible episodes always close on schedule.
- Missing or empty price series are surfaced explicitly as
  ``UNRESOLVED_SERIES`` instead of silently stalling open episodes.
- Paper/evaluation-only: no broker connectivity and no real-money execution.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any, Mapping, Sequence


VALID_DIRECTIONS = frozenset({"long", "short"})

STATUS_CLOSED = "CLOSED"
STATUS_OPEN = "OPEN"
STATUS_UNRESOLVED_SERIES = "UNRESOLVED_SERIES"

REASON_TIME_STOP = "TIME_STOP"
REASON_STOP_LOSS = "STOP_LOSS"
REASON_TAKE_PROFIT = "TAKE_PROFIT"


def _parse_iso_date(value: str, *, field_name: str = "date") -> date:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty YYYY-MM-DD string")
    try:
        return date.fromisoformat(value.strip()[:10])
    except ValueError as exc:
        raise ValueError(f"invalid ISO {field_name}: {value!r}") from exc


def _compute_return_pct(direction: str, entry_price: float, exit_price: float) -> float:
    if direction == "long":
        return ((exit_price - entry_price) / entry_price) * 100.0
    return ((entry_price - exit_price) / entry_price) * 100.0


@dataclass(frozen=True)
class PriceBar:
    """Single daily price bar (close-only or OHLC)."""

    date: str
    close: float
    open: float | None = None
    high: float | None = None
    low: float | None = None
    source: str = ""

    def __post_init__(self) -> None:
        _parse_iso_date(self.date, field_name="bar.date")
        if self.close <= 0:
            raise ValueError(f"bar close must be > 0, got {self.close!r}")
        for attr in ("open", "high", "low"):
            val = getattr(self, attr)
            if val is not None and val <= 0:
                raise ValueError(f"bar {attr} must be > 0, got {val!r}")
        if self.high is not None and self.low is not None and self.high < self.low:
            raise ValueError(f"bar high ({self.high}) < low ({self.low})")

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> "PriceBar":
        return cls(
            date=str(raw["date"]),
            close=float(raw["close"]),
            open=float(raw["open"]) if raw.get("open") is not None else None,
            high=float(raw["high"]) if raw.get("high") is not None else None,
            low=float(raw["low"]) if raw.get("low") is not None else None,
            source=str(raw.get("source", "")),
        )


@dataclass(frozen=True)
class EpisodeSpec:
    """Deterministic specification for a single finance evaluation episode."""

    episode_id: str
    symbol: str
    direction: str
    entry_date: str
    entry_price: float
    max_trading_days: int | None = None
    max_calendar_days: int | None = None
    stop_loss_pct: float | None = None
    take_profit_pct: float | None = None
    stop_loss_price: float | None = None
    take_profit_price: float | None = None
    provenance: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.episode_id, str) or not self.episode_id.strip():
            raise ValueError("episode_id must be non-empty")
        if not isinstance(self.symbol, str) or not self.symbol.strip():
            raise ValueError("symbol must be non-empty")
        if self.direction not in VALID_DIRECTIONS:
            raise ValueError(
                f"direction must be one of {sorted(VALID_DIRECTIONS)}, got {self.direction!r}"
            )
        _parse_iso_date(self.entry_date, field_name="entry_date")
        if self.entry_price <= 0:
            raise ValueError(f"entry_price must be > 0, got {self.entry_price!r}")

        if self.max_trading_days is not None and self.max_trading_days < 1:
            raise ValueError("max_trading_days must be >= 1")
        if self.max_calendar_days is not None and self.max_calendar_days < 1:
            raise ValueError("max_calendar_days must be >= 1")
        if self.stop_loss_pct is not None and self.stop_loss_pct <= 0:
            raise ValueError("stop_loss_pct must be > 0")
        if self.take_profit_pct is not None and self.take_profit_pct <= 0:
            raise ValueError("take_profit_pct must be > 0")
        if self.stop_loss_price is not None and self.stop_loss_price <= 0:
            raise ValueError("stop_loss_price must be > 0")
        if self.take_profit_price is not None and self.take_profit_price <= 0:
            raise ValueError("take_profit_price must be > 0")

        has_rule = any(
            v is not None
            for v in (
                self.max_trading_days,
                self.max_calendar_days,
                self.stop_loss_pct,
                self.take_profit_pct,
                self.stop_loss_price,
                self.take_profit_price,
            )
        )
        if not has_rule:
            raise ValueError(
                "EpisodeSpec requires at least one deterministic closing rule "
                "(max_trading_days, max_calendar_days, stop_loss_*, or take_profit_*)"
            )

    def effective_stop_loss_price(self) -> float | None:
        candidates: list[float] = []
        if self.stop_loss_price is not None:
            candidates.append(self.stop_loss_price)
        if self.stop_loss_pct is not None:
            if self.direction == "long":
                candidates.append(self.entry_price * (1.0 - self.stop_loss_pct / 100.0))
            else:
                candidates.append(self.entry_price * (1.0 + self.stop_loss_pct / 100.0))
        if not candidates:
            return None
        # Tightest stop wins deterministically.
        return max(candidates) if self.direction == "long" else min(candidates)

    def effective_take_profit_price(self) -> float | None:
        candidates: list[float] = []
        if self.take_profit_price is not None:
            candidates.append(self.take_profit_price)
        if self.take_profit_pct is not None:
            if self.direction == "long":
                candidates.append(self.entry_price * (1.0 + self.take_profit_pct / 100.0))
            else:
                candidates.append(self.entry_price * (1.0 - self.take_profit_pct / 100.0))
        if not candidates:
            return None
        # Nearest target wins deterministically.
        return min(candidates) if self.direction == "long" else max(candidates)

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> "EpisodeSpec":
        return cls(
            episode_id=str(raw["episode_id"]),
            symbol=str(raw["symbol"]).upper(),
            direction=str(raw["direction"]).lower(),
            entry_date=str(raw["entry_date"]),
            entry_price=float(raw["entry_price"]),
            max_trading_days=(
                int(raw["max_trading_days"])
                if raw.get("max_trading_days") is not None
                else None
            ),
            max_calendar_days=(
                int(raw["max_calendar_days"])
                if raw.get("max_calendar_days") is not None
                else None
            ),
            stop_loss_pct=(
                float(raw["stop_loss_pct"])
                if raw.get("stop_loss_pct") is not None
                else None
            ),
            take_profit_pct=(
                float(raw["take_profit_pct"])
                if raw.get("take_profit_pct") is not None
                else None
            ),
            stop_loss_price=(
                float(raw["stop_loss_price"])
                if raw.get("stop_loss_price") is not None
                else None
            ),
            take_profit_price=(
                float(raw["take_profit_price"])
                if raw.get("take_profit_price") is not None
                else None
            ),
            provenance=dict(raw.get("provenance") or {}),
        )


@dataclass(frozen=True)
class EpisodeEvaluation:
    """Deterministic close/open/unresolved outcome for one episode."""

    episode_id: str
    symbol: str
    direction: str
    status: str
    close_reason: str | None
    entry_date: str
    entry_price: float
    exit_date: str | None
    exit_price: float | None
    return_pct: float | None
    trading_days_elapsed: int
    calendar_days_elapsed: int
    bars_evaluated: int
    diagnostic: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "episode_id": self.episode_id,
            "symbol": self.symbol,
            "direction": self.direction,
            "status": self.status,
            "close_reason": self.close_reason,
            "entry_date": self.entry_date,
            "entry_price": self.entry_price,
            "exit_date": self.exit_date,
            "exit_price": self.exit_price,
            "return_pct": self.return_pct,
            "trading_days_elapsed": self.trading_days_elapsed,
            "calendar_days_elapsed": self.calendar_days_elapsed,
            "bars_evaluated": self.bars_evaluated,
            "diagnostic": self.diagnostic,
        }


@dataclass(frozen=True)
class BatchCloseSummary:
    """Aggregate summary for deterministic batch episode closing."""

    evaluations: tuple[EpisodeEvaluation, ...]
    closed_count: int
    open_count: int
    unresolved_count: int
    close_reason_counts: dict[str, int]

    def to_dict(self) -> dict[str, Any]:
        return {
            "total": len(self.evaluations),
            "closed_count": self.closed_count,
            "open_count": self.open_count,
            "unresolved_count": self.unresolved_count,
            "close_reason_counts": dict(self.close_reason_counts),
            "evaluations": [ev.to_dict() for ev in self.evaluations],
        }

    def to_markdown(self) -> str:
        lines = [
            "# Deterministic Episode-Closing Report",
            "",
            f"- **Total episodes:** {len(self.evaluations)}",
            f"- **Closed:** {self.closed_count}",
            f"- **Open:** {self.open_count}",
            f"- **Unresolved series:** {self.unresolved_count}",
            "",
            "| Episode | Symbol | Dir | Status | Reason | Entry | Exit | Return % | Trading Days |",
            "|---|---|---|---|---|---:|---:|---:|---:|",
        ]
        for ev in self.evaluations:
            exit_str = f"{ev.exit_price:.4f} ({ev.exit_date})" if ev.exit_price is not None else "—"
            ret_str = f"{ev.return_pct:+.2f}%" if ev.return_pct is not None else "—"
            lines.append(
                f"| {ev.episode_id} | {ev.symbol} | {ev.direction} | {ev.status} "
                f"| {ev.close_reason or '—'} | {ev.entry_price:.4f} ({ev.entry_date}) "
                f"| {exit_str} | {ret_str} | {ev.trading_days_elapsed} |"
            )
        return "\n".join(lines) + "\n"


def _normalize_bars(
    bars: Sequence[PriceBar | Mapping[str, Any]],
    *,
    entry_day: date,
    as_of_day: date | None,
) -> list[tuple[date, PriceBar]]:
    by_day: dict[date, PriceBar] = {}
    for item in bars:
        bar = item if isinstance(item, PriceBar) else PriceBar.from_mapping(item)
        bar_day = _parse_iso_date(bar.date, field_name="bar.date")
        if bar_day <= entry_day:
            continue
        if as_of_day is not None and bar_day > as_of_day:
            continue
        by_day[bar_day] = bar
    return sorted(by_day.items(), key=lambda pair: pair[0])


def evaluate_episode(
    spec: EpisodeSpec,
    bars: Sequence[PriceBar | Mapping[str, Any]],
    *,
    as_of_date: str | None = None,
) -> EpisodeEvaluation:
    """Evaluate an episode's deterministic closing conditions over daily bars.

    Rule precedence on each bar after ``entry_date``:
    1. ``STOP_LOSS`` (checked before ``TAKE_PROFIT`` on same-bar tie — conservative).
    2. ``TAKE_PROFIT``.
    3. ``TIME_STOP`` (``max_trading_days`` or ``max_calendar_days`` reached).
    """
    entry_day = _parse_iso_date(spec.entry_date, field_name="entry_date")
    as_of_day = _parse_iso_date(as_of_date, field_name="as_of_date") if as_of_date else None
    ordered = _normalize_bars(bars, entry_day=entry_day, as_of_day=as_of_day)

    if not ordered:
        cal_elapsed = (as_of_day - entry_day).days if as_of_day and as_of_day > entry_day else 0
        return EpisodeEvaluation(
            episode_id=spec.episode_id,
            symbol=spec.symbol,
            direction=spec.direction,
            status=STATUS_UNRESOLVED_SERIES,
            close_reason=None,
            entry_date=spec.entry_date,
            entry_price=spec.entry_price,
            exit_date=None,
            exit_price=None,
            return_pct=None,
            trading_days_elapsed=0,
            calendar_days_elapsed=cal_elapsed,
            bars_evaluated=0,
            diagnostic=f"no price bars found for {spec.symbol} after {spec.entry_date}",
        )

    stop_price = spec.effective_stop_loss_price()
    target_price = spec.effective_take_profit_price()

    trading_days = 0
    cal_days = 0
    for bar_day, bar in ordered:
        trading_days += 1
        cal_days = (bar_day - entry_day).days

        adverse_probe = (
            (bar.low if bar.low is not None else bar.close)
            if spec.direction == "long"
            else (bar.high if bar.high is not None else bar.close)
        )
        favorable_probe = (
            (bar.high if bar.high is not None else bar.close)
            if spec.direction == "long"
            else (bar.low if bar.low is not None else bar.close)
        )

        # 1. Conservative stop-loss check first.
        if stop_price is not None:
            sl_hit = (
                adverse_probe <= stop_price
                if spec.direction == "long"
                else adverse_probe >= stop_price
            )
            if sl_hit:
                # If intraday low/high breached stop, fill at stop (or open/close if gapped through).
                has_intraday = (bar.low is not None) if spec.direction == "long" else (bar.high is not None)
                if has_intraday:
                    if bar.open is not None and (
                        (spec.direction == "long" and bar.open <= stop_price)
                        or (spec.direction == "short" and bar.open >= stop_price)
                    ):
                        fill_price = bar.open
                    else:
                        fill_price = stop_price
                else:
                    fill_price = bar.close
                ret = round(_compute_return_pct(spec.direction, spec.entry_price, fill_price), 4)
                return EpisodeEvaluation(
                    episode_id=spec.episode_id,
                    symbol=spec.symbol,
                    direction=spec.direction,
                    status=STATUS_CLOSED,
                    close_reason=REASON_STOP_LOSS,
                    entry_date=spec.entry_date,
                    entry_price=spec.entry_price,
                    exit_date=bar.date,
                    exit_price=round(fill_price, 6),
                    return_pct=ret,
                    trading_days_elapsed=trading_days,
                    calendar_days_elapsed=cal_days,
                    bars_evaluated=trading_days,
                    diagnostic=f"stop-loss breached at {fill_price:.4f} (threshold {stop_price:.4f})",
                )

        # 2. Take-profit check.
        if target_price is not None:
            tp_hit = (
                favorable_probe >= target_price
                if spec.direction == "long"
                else favorable_probe <= target_price
            )
            if tp_hit:
                has_intraday = (bar.high is not None) if spec.direction == "long" else (bar.low is not None)
                if has_intraday:
                    if bar.open is not None and (
                        (spec.direction == "long" and bar.open >= target_price)
                        or (spec.direction == "short" and bar.open <= target_price)
                    ):
                        fill_price = bar.open
                    else:
                        fill_price = target_price
                else:
                    fill_price = bar.close
                ret = round(_compute_return_pct(spec.direction, spec.entry_price, fill_price), 4)
                return EpisodeEvaluation(
                    episode_id=spec.episode_id,
                    symbol=spec.symbol,
                    direction=spec.direction,
                    status=STATUS_CLOSED,
                    close_reason=REASON_TAKE_PROFIT,
                    entry_date=spec.entry_date,
                    entry_price=spec.entry_price,
                    exit_date=bar.date,
                    exit_price=round(fill_price, 6),
                    return_pct=ret,
                    trading_days_elapsed=trading_days,
                    calendar_days_elapsed=cal_days,
                    bars_evaluated=trading_days,
                    diagnostic=f"take-profit reached at {fill_price:.4f} (target {target_price:.4f})",
                )

        # 3. Fixed horizon / time-stop check.
        hit_trading = spec.max_trading_days is not None and trading_days >= spec.max_trading_days
        hit_calendar = spec.max_calendar_days is not None and cal_days >= spec.max_calendar_days
        if hit_trading or hit_calendar:
            ret = round(_compute_return_pct(spec.direction, spec.entry_price, bar.close), 4)
            why = (
                f"max_trading_days={spec.max_trading_days} reached"
                if hit_trading
                else f"max_calendar_days={spec.max_calendar_days} reached"
            )
            return EpisodeEvaluation(
                episode_id=spec.episode_id,
                symbol=spec.symbol,
                direction=spec.direction,
                status=STATUS_CLOSED,
                close_reason=REASON_TIME_STOP,
                entry_date=spec.entry_date,
                entry_price=spec.entry_price,
                exit_date=bar.date,
                exit_price=round(bar.close, 6),
                return_pct=ret,
                trading_days_elapsed=trading_days,
                calendar_days_elapsed=cal_days,
                bars_evaluated=trading_days,
                diagnostic=why,
            )

    return EpisodeEvaluation(
        episode_id=spec.episode_id,
        symbol=spec.symbol,
        direction=spec.direction,
        status=STATUS_OPEN,
        close_reason=None,
        entry_date=spec.entry_date,
        entry_price=spec.entry_price,
        exit_date=None,
        exit_price=None,
        return_pct=None,
        trading_days_elapsed=trading_days,
        calendar_days_elapsed=cal_days,
        bars_evaluated=trading_days,
        diagnostic="no closing condition triggered within available bars",
    )


def evaluate_episodes_batch(
    specs: Sequence[EpisodeSpec | Mapping[str, Any]],
    price_series_by_symbol: Mapping[str, Sequence[PriceBar | Mapping[str, Any]]],
    *,
    as_of_date: str | None = None,
) -> BatchCloseSummary:
    """Deterministically evaluate a batch of candidate episodes."""
    normalized_series = {k.upper(): v for k, v in price_series_by_symbol.items()}
    evals: list[EpisodeEvaluation] = []
    reason_counts: dict[str, int] = {}
    closed = 0
    opened = 0
    unresolved = 0

    for item in specs:
        spec = item if isinstance(item, EpisodeSpec) else EpisodeSpec.from_mapping(item)
        bars = normalized_series.get(spec.symbol.upper(), ())
        ev = evaluate_episode(spec, bars, as_of_date=as_of_date)
        evals.append(ev)
        if ev.status == STATUS_CLOSED:
            closed += 1
            reason = ev.close_reason or "UNKNOWN"
            reason_counts[reason] = reason_counts.get(reason, 0) + 1
        elif ev.status == STATUS_OPEN:
            opened += 1
        else:
            unresolved += 1

    return BatchCloseSummary(
        evaluations=tuple(evals),
        closed_count=closed,
        open_count=opened,
        unresolved_count=unresolved,
        close_reason_counts=reason_counts,
    )
