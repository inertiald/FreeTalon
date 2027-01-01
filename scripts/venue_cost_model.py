#!/usr/bin/env python3
"""Paper-only deterministic venue mechanics & round-trip cost simulator.

Implements the quantitative companion to ``docs/venue-exploration-study.md``
(``BOARD.md`` §5 BACKLOG — *VENUE-EXPLORATION CANDIDATES*, unblocked by Ask 0k):

- **Polymarket** (binary CLOB event contracts, tick ``$0.01``, configurable
  maker/taker bps + optional Polygon gas friction, collateral lockup).
- **Kalshi** (CFTC-regulated binary DCM contracts, quadratic parabolic fee
  ``ceil_cent(coeff * contracts * p * (1 - p))`` for taker ``0.07`` /
  maker ``0.0175`` or ``0.0``).
- **Interactive Brokers (IBKR Tiered)** (US equities/ETFs: ``$0.0035/share``,
  ``$0.35`` min, ``1%`` notional cap + SEC/FINRA regulatory pass-throughs).
- **Alpaca Paper** (US equities/ETFs: ``$0`` commission + spread/slippage +
  regulatory pass-throughs on sells).

HARD SAFETY INVARIANT:
    ``PAPER_ONLY = True`` — this module performs deterministic local math only.
    It has zero network calls, zero credential handling, and explicitly refuses
    any non-paper execution mode.

Layer rule (``INTAKE #21``):
    Lives in ``scripts/`` outside ``freetalon/`` core so the product remains
    100% generic. Pure Python standard library only.
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from dataclasses import asdict, dataclass
from typing import Any, Literal

PAPER_ONLY: bool = True

VenueId = Literal["polymarket", "kalshi", "ibkr_tiered", "alpaca_paper"]
LiquidityRole = Literal["taker", "maker"]


@dataclass(frozen=True)
class VenueProfile:
    """Static mechanics & fee-schedule parameters for a paper-studied venue."""

    venue_id: VenueId
    display_name: str
    asset_class: str  # "binary_event" | "us_equity"
    tick_size: float
    min_price: float
    max_price: float
    default_half_spread_usd: float
    taker_fee_coeff: float
    maker_fee_coeff: float
    per_share_fee_usd: float = 0.0
    min_order_fee_usd: float = 0.0
    max_order_fee_pct: float = 0.0
    fixed_settlement_gas_usd: float = 0.0
    sec_fee_rate: float = 0.0
    finra_taf_per_share: float = 0.0
    finra_taf_cap_usd: float = 0.0
    requires_auth_for_public_reads: bool = False
    paper_only: bool = True


DEFAULT_PROFILES: dict[str, VenueProfile] = {
    "polymarket": VenueProfile(
        venue_id="polymarket",
        display_name="Polymarket CLOB (Binary Event)",
        asset_class="binary_event",
        tick_size=0.01,
        min_price=0.01,
        max_price=0.99,
        default_half_spread_usd=0.01,
        taker_fee_coeff=0.0,  # bps / 10_000 (historically 0; configurable)
        maker_fee_coeff=0.0,
        fixed_settlement_gas_usd=0.02,
        requires_auth_for_public_reads=False,
    ),
    "kalshi": VenueProfile(
        venue_id="kalshi",
        display_name="Kalshi DCM (Binary Event)",
        asset_class="binary_event",
        tick_size=0.01,
        min_price=0.01,
        max_price=0.99,
        default_half_spread_usd=0.01,
        taker_fee_coeff=0.07,
        maker_fee_coeff=0.0175,
        requires_auth_for_public_reads=False,
    ),
    "ibkr_tiered": VenueProfile(
        venue_id="ibkr_tiered",
        display_name="Interactive Brokers (US Equities Tiered)",
        asset_class="us_equity",
        tick_size=0.01,
        min_price=0.01,
        max_price=1_000_000.0,
        default_half_spread_usd=0.02,
        taker_fee_coeff=0.0,
        maker_fee_coeff=0.0,
        per_share_fee_usd=0.0035,
        min_order_fee_usd=0.35,
        max_order_fee_pct=0.01,
        sec_fee_rate=0.0000278,
        finra_taf_per_share=0.000166,
        finra_taf_cap_usd=8.30,
        requires_auth_for_public_reads=True,
    ),
    "alpaca_paper": VenueProfile(
        venue_id="alpaca_paper",
        display_name="Alpaca Markets (US Equities Paper)",
        asset_class="us_equity",
        tick_size=0.01,
        min_price=0.01,
        max_price=1_000_000.0,
        default_half_spread_usd=0.02,
        taker_fee_coeff=0.0,
        maker_fee_coeff=0.0,
        sec_fee_rate=0.0000278,
        finra_taf_per_share=0.000166,
        finra_taf_cap_usd=8.30,
        requires_auth_for_public_reads=True,
    ),
}


@dataclass(frozen=True)
class RoundTripResult:
    """Deterministic paper-only round-trip cost and breakeven-edge report."""

    venue_id: str
    asset_class: str
    mode: str
    quantity: float
    entry_price: float
    exit_price: float
    entry_role: str
    exit_role: str
    held_to_settlement: bool
    notional_entry_usd: float
    gross_pnl_usd: float
    entry_fee_usd: float
    exit_fee_usd: float
    regulatory_fee_usd: float
    settlement_gas_usd: float
    spread_slippage_usd: float
    total_friction_usd: float
    net_pnl_usd: float
    total_friction_bps: float
    breakeven_price_delta_usd: float
    breakeven_edge_bps: float


def _ceil_cent(amount: float) -> float:
    """Round a non-negative USD fee UP to the nearest cent (Kalshi rule)."""
    if amount <= 0.0:
        return 0.0
    # Guard against binary floating-point overshoot (e.g. 1.7500000000000002).
    cents = amount * 100.0
    if abs(cents - round(cents)) < 1e-9:
        cents = round(cents)
    return math.ceil(cents) / 100.0


def _assert_paper_only(mode: str) -> None:
    if mode != "paper":
        raise ValueError(
            f"Refused mode={mode!r}: venue_cost_model is strictly PAPER_ONLY "
            "(real money / live order routing is a cliff edge requiring a "
            "validated model and Pat's explicit approval)."
        )


def quantize_to_tick(price: float, profile: VenueProfile) -> float:
    """Quantize a price to the venue's tick grid and validate domain bounds."""
    if not math.isfinite(price):
        raise ValueError(f"Non-finite price: {price!r}")
    if price < profile.min_price - 1e-9 or price > profile.max_price + 1e-9:
        raise ValueError(
            f"Price {price} outside {profile.venue_id} bounds "
            f"[{profile.min_price}, {profile.max_price}]"
        )
    ticks = round(price / profile.tick_size)
    q = round(ticks * profile.tick_size, 6)
    return min(profile.max_price, max(profile.min_price, q))


def compute_leg_fee(
    profile: VenueProfile,
    price: float,
    quantity: float,
    role: LiquidityRole,
    *,
    is_sell: bool = False,
    fee_override_coeff: float | None = None,
) -> tuple[float, float]:
    """Return ``(venue_fee_usd, regulatory_fee_usd)`` for a single order leg."""
    if quantity <= 0 or not math.isfinite(quantity):
        raise ValueError(f"quantity must be positive finite, got {quantity!r}")
    if role not in ("taker", "maker"):
        raise ValueError(f"role must be 'taker' or 'maker', got {role!r}")

    notional = price * quantity
    coeff = (
        fee_override_coeff
        if fee_override_coeff is not None
        else (profile.taker_fee_coeff if role == "taker" else profile.maker_fee_coeff)
    )

    if profile.venue_id == "kalshi":
        # Kalshi quadratic parabolic fee: ceil_cent(coeff * C * P * (1 - P))
        raw = coeff * quantity * price * (1.0 - price)
        return _ceil_cent(raw), 0.0

    if profile.venue_id == "polymarket":
        # Configurable per-market fee rate on notional (default 0 bps).
        raw = coeff * notional
        return round(raw, 6), 0.0

    # Equities brokers (IBKR Tiered / Alpaca Paper)
    commission = 0.0
    if profile.per_share_fee_usd > 0.0:
        raw_comm = profile.per_share_fee_usd * quantity
        commission = max(profile.min_order_fee_usd, raw_comm)
        if profile.max_order_fee_pct > 0.0:
            commission = min(commission, notional * profile.max_order_fee_pct)
        commission = round(commission, 6)

    reg_fee = 0.0
    if is_sell:
        sec = notional * profile.sec_fee_rate
        finra = min(profile.finra_taf_cap_usd, quantity * profile.finra_taf_per_share)
        reg_fee = round(sec + finra, 6)

    return commission, reg_fee


def evaluate_round_trip(
    venue_id: str,
    *,
    entry_price: float,
    exit_price: float,
    quantity: float,
    entry_role: LiquidityRole = "taker",
    exit_role: LiquidityRole = "taker",
    held_to_settlement: bool = False,
    half_spread_usd: float | None = None,
    extra_slippage_bps: float = 0.0,
    fee_override_coeff: float | None = None,
    mode: str = "paper",
) -> RoundTripResult:
    """Evaluate paper-only round-trip friction, net PnL, and breakeven edge."""
    _assert_paper_only(mode)
    if venue_id not in DEFAULT_PROFILES:
        raise ValueError(
            f"Unknown venue_id={venue_id!r}; choose from {sorted(DEFAULT_PROFILES)}"
        )
    if quantity <= 0 or not math.isfinite(quantity):
        raise ValueError(f"quantity must be positive finite, got {quantity!r}")
    if extra_slippage_bps < 0 or not math.isfinite(extra_slippage_bps):
        raise ValueError(f"extra_slippage_bps must be >= 0, got {extra_slippage_bps!r}")

    profile = DEFAULT_PROFILES[venue_id]
    q_entry = quantize_to_tick(entry_price, profile)

    if held_to_settlement:
        if profile.asset_class != "binary_event":
            raise ValueError(
                f"held_to_settlement is only valid for binary_event venues, not {venue_id}"
            )
        if exit_price not in (0.0, 1.0):
            raise ValueError(
                f"Binary settlement exit_price must be 0.0 or 1.0, got {exit_price!r}"
            )
        q_exit = float(exit_price)
    else:
        q_exit = quantize_to_tick(exit_price, profile)

    notional_entry = round(q_entry * quantity, 6)
    gross_pnl = round((q_exit - q_entry) * quantity, 6)

    entry_fee, entry_reg = compute_leg_fee(
        profile,
        q_entry,
        quantity,
        entry_role,
        is_sell=False,
        fee_override_coeff=fee_override_coeff,
    )
    if held_to_settlement:
        exit_fee, exit_reg = 0.0, 0.0
    else:
        exit_fee, exit_reg = compute_leg_fee(
            profile,
            q_exit,
            quantity,
            exit_role,
            is_sell=True,
            fee_override_coeff=fee_override_coeff,
        )

    reg_total = round(entry_reg + exit_reg, 6)
    gas_usd = round(profile.fixed_settlement_gas_usd, 6)

    hs = profile.default_half_spread_usd if half_spread_usd is None else half_spread_usd
    if hs < 0 or not math.isfinite(hs):
        raise ValueError(f"half_spread_usd must be >= 0, got {hs!r}")

    # Taker legs cross the half-spread; maker legs & settlement do not.
    entry_spread = hs * quantity if entry_role == "taker" else 0.0
    exit_spread = (
        0.0
        if (held_to_settlement or exit_role == "maker")
        else hs * quantity
    )
    extra_slip = notional_entry * (extra_slippage_bps / 10_000.0)
    spread_slip = round(entry_spread + exit_spread + extra_slip, 6)

    total_friction = round(
        entry_fee + exit_fee + reg_total + gas_usd + spread_slip, 6
    )
    net_pnl = round(gross_pnl - total_friction, 6)
    friction_bps = round((total_friction / notional_entry) * 10_000.0, 2)
    breakeven_delta = round(total_friction / quantity, 6)

    return RoundTripResult(
        venue_id=profile.venue_id,
        asset_class=profile.asset_class,
        mode="paper",
        quantity=quantity,
        entry_price=q_entry,
        exit_price=q_exit,
        entry_role=entry_role,
        exit_role="settlement" if held_to_settlement else exit_role,
        held_to_settlement=held_to_settlement,
        notional_entry_usd=notional_entry,
        gross_pnl_usd=gross_pnl,
        entry_fee_usd=entry_fee,
        exit_fee_usd=exit_fee,
        regulatory_fee_usd=reg_total,
        settlement_gas_usd=gas_usd,
        spread_slippage_usd=spread_slip,
        total_friction_usd=total_friction,
        net_pnl_usd=net_pnl,
        total_friction_bps=friction_bps,
        breakeven_price_delta_usd=breakeven_delta,
        breakeven_edge_bps=friction_bps,
    )


def default_demo_scenarios() -> list[dict[str, Any]]:
    """Standard paper-only comparison scenarios matching docs/venue-exploration-study.md."""
    return [
        {
            "label": "Kalshi midpoint taker round-trip (100 @ 0.50 -> 0.60)",
            "venue_id": "kalshi",
            "entry_price": 0.50,
            "exit_price": 0.60,
            "quantity": 100.0,
            "entry_role": "taker",
            "exit_role": "taker",
            "held_to_settlement": False,
        },
        {
            "label": "Kalshi midpoint maker hold-to-win (100 @ 0.50 -> 1.00)",
            "venue_id": "kalshi",
            "entry_price": 0.50,
            "exit_price": 1.00,
            "quantity": 100.0,
            "entry_role": "maker",
            "exit_role": "maker",
            "held_to_settlement": True,
        },
        {
            "label": "Polymarket midpoint taker round-trip (100 @ 0.50 -> 0.60)",
            "venue_id": "polymarket",
            "entry_price": 0.50,
            "exit_price": 0.60,
            "quantity": 100.0,
            "entry_role": "taker",
            "exit_role": "taker",
            "held_to_settlement": False,
        },
        {
            "label": "IBKR Tiered US equity round-trip (20 @ $100 -> $102)",
            "venue_id": "ibkr_tiered",
            "entry_price": 100.0,
            "exit_price": 102.0,
            "quantity": 20.0,
            "entry_role": "taker",
            "exit_role": "taker",
            "held_to_settlement": False,
        },
        {
            "label": "Alpaca Paper US equity round-trip (20 @ $100 -> $102)",
            "venue_id": "alpaca_paper",
            "entry_price": 100.0,
            "exit_price": 102.0,
            "quantity": 20.0,
            "entry_role": "taker",
            "exit_role": "taker",
            "held_to_settlement": False,
        },
    ]


def compare_venues(
    scenarios: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Run deterministic paper-only evaluations across a list of scenarios."""
    items = default_demo_scenarios() if scenarios is None else scenarios
    rows: list[dict[str, Any]] = []
    for item in items:
        label = item.get("label", item["venue_id"])
        kwargs = {k: v for k, v in item.items() if k not in ("label", "venue_id")}
        res = evaluate_round_trip(item["venue_id"], **kwargs)
        row = asdict(res)
        row["label"] = label
        rows.append(row)
    return rows


def format_markdown_table(rows: list[dict[str, Any]]) -> str:
    """Format comparison rows as a deterministic Markdown table."""
    lines = [
        "| Scenario | Venue | Notional ($) | Fees+Reg+Gas ($) | Spread/Slip ($) | Total Friction ($) | Breakeven Edge (bps) | Net PnL ($) |",
        "|---|---|---:|---:|---:|---:|---:|---:|",
    ]
    for r in rows:
        non_spread = (
            r["entry_fee_usd"]
            + r["exit_fee_usd"]
            + r["regulatory_fee_usd"]
            + r["settlement_gas_usd"]
        )
        lines.append(
            f"| {r['label']} | {r['venue_id']} | {r['notional_entry_usd']:.2f} | "
            f"{non_spread:.2f} | {r['spread_slippage_usd']:.2f} | "
            f"{r['total_friction_usd']:.2f} | {r['breakeven_edge_bps']:.2f} | "
            f"{r['net_pnl_usd']:.2f} |"
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Paper-only venue mechanics & round-trip cost simulator."
    )
    parser.add_argument(
        "--demo",
        action="store_true",
        help="Run the standard cross-venue paper comparison table.",
    )
    parser.add_argument(
        "--venue",
        choices=sorted(DEFAULT_PROFILES),
        help="Single venue to evaluate.",
    )
    parser.add_argument("--entry-price", type=float, default=0.50)
    parser.add_argument("--exit-price", type=float, default=0.60)
    parser.add_argument("--quantity", type=float, default=100.0)
    parser.add_argument("--entry-role", choices=("taker", "maker"), default="taker")
    parser.add_argument("--exit-role", choices=("taker", "maker"), default="taker")
    parser.add_argument("--held-to-settlement", action="store_true")
    parser.add_argument("--half-spread", type=float, default=None)
    parser.add_argument("--mode", default="paper", help="Must be 'paper'.")
    parser.add_argument("--json", action="store_true", dest="as_json")
    args = parser.parse_args(argv)

    _assert_paper_only(args.mode)

    if args.demo or not args.venue:
        rows = compare_venues()
        if args.as_json:
            print(json.dumps({"paper_only": PAPER_ONLY, "scenarios": rows}, indent=2, sort_keys=True))
        else:
            print(format_markdown_table(rows))
        return 0

    res = evaluate_round_trip(
        args.venue,
        entry_price=args.entry_price,
        exit_price=args.exit_price,
        quantity=args.quantity,
        entry_role=args.entry_role,
        exit_role=args.exit_role,
        held_to_settlement=args.held_to_settlement,
        half_spread_usd=args.half_spread,
        mode=args.mode,
    )
    if args.as_json:
        print(json.dumps(asdict(res), indent=2, sort_keys=True))
    else:
        print(format_markdown_table([{**asdict(res), "label": args.venue}]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
