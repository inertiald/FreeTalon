"""Hermetic unit tests for scripts/venue_cost_model.py (BOARD.md §5 BACKLOG)."""
from __future__ import annotations

import io
import json
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path

_SCRIPTS_DIR = str(Path(__file__).resolve().parents[1] / "scripts")
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

import venue_cost_model as vcm  # noqa: E402


class TestVenueCostModel(unittest.TestCase):
    """Verify paper-only venue fee math, tick rules, and cliff-edge guards."""

    def test_kalshi_parabolic_fee_symmetry_and_cent_ceiling(self) -> None:
        kalshi = vcm.DEFAULT_PROFILES["kalshi"]
        # Peak at P = 0.50: 0.07 * 100 * 0.50 * 0.50 = 1.75 exact.
        fee_mid, reg_mid = vcm.compute_leg_fee(kalshi, 0.50, 100, "taker")
        self.assertEqual(fee_mid, 1.75)
        self.assertEqual(reg_mid, 0.0)

        # Symmetry: P = 0.10 and P = 0.90 produce identical contract fees.
        # 0.07 * 10 * 0.10 * 0.90 = 0.063 -> ceil_cent = 0.07.
        fee_low, _ = vcm.compute_leg_fee(kalshi, 0.10, 10, "taker")
        fee_high, _ = vcm.compute_leg_fee(kalshi, 0.90, 10, "taker")
        self.assertEqual(fee_low, 0.07)
        self.assertEqual(fee_high, 0.07)

        # Maker fee is 0.0175 * 100 * 0.25 = 0.4375 -> ceil_cent = 0.44.
        fee_maker, _ = vcm.compute_leg_fee(kalshi, 0.50, 100, "maker")
        self.assertEqual(fee_maker, 0.44)

    def test_kalshi_taker_vs_maker_hold_to_settlement(self) -> None:
        taker_rt = vcm.evaluate_round_trip(
            "kalshi",
            entry_price=0.50,
            exit_price=0.60,
            quantity=100,
            entry_role="taker",
            exit_role="taker",
        )
        # Entry fee $1.75, exit fee 0.07*100*0.6*0.4 = $1.68, spread 2 * $1.00 = $2.00.
        self.assertEqual(taker_rt.entry_fee_usd, 1.75)
        self.assertEqual(taker_rt.exit_fee_usd, 1.68)
        self.assertEqual(taker_rt.spread_slippage_usd, 2.00)
        self.assertEqual(taker_rt.total_friction_usd, 5.43)
        self.assertEqual(taker_rt.gross_pnl_usd, 10.00)
        self.assertEqual(taker_rt.net_pnl_usd, 4.57)

        maker_settle = vcm.evaluate_round_trip(
            "kalshi",
            entry_price=0.50,
            exit_price=1.00,
            quantity=100,
            entry_role="maker",
            held_to_settlement=True,
        )
        self.assertEqual(maker_settle.entry_fee_usd, 0.44)
        self.assertEqual(maker_settle.exit_fee_usd, 0.0)
        self.assertEqual(maker_settle.spread_slippage_usd, 0.0)
        self.assertEqual(maker_settle.exit_role, "settlement")
        self.assertEqual(maker_settle.net_pnl_usd, 49.56)

    def test_polymarket_tick_quantization_bounds_and_override_fee(self) -> None:
        poly = vcm.DEFAULT_PROFILES["polymarket"]
        self.assertEqual(vcm.quantize_to_tick(0.504, poly), 0.50)
        with self.assertRaises(ValueError):
            vcm.quantize_to_tick(1.05, poly)
        with self.assertRaises(ValueError):
            vcm.quantize_to_tick(0.0, poly)

        rt = vcm.evaluate_round_trip(
            "polymarket",
            entry_price=0.50,
            exit_price=0.60,
            quantity=100,
            entry_role="taker",
            exit_role="taker",
            fee_override_coeff=0.001,  # 10 bps test override
        )
        # Entry fee: 0.001 * 50 = 0.05; exit fee: 0.001 * 60 = 0.06; gas: 0.02; spread: 2.00.
        self.assertEqual(rt.entry_fee_usd, 0.05)
        self.assertEqual(rt.exit_fee_usd, 0.06)
        self.assertEqual(rt.settlement_gas_usd, 0.02)
        self.assertEqual(rt.total_friction_usd, 2.13)

    def test_ibkr_tiered_min_max_caps_and_regulatory_fees(self) -> None:
        ibkr = vcm.DEFAULT_PROFILES["ibkr_tiered"]
        # Small order hits $0.35 minimum commission.
        buy_fee, buy_reg = vcm.compute_leg_fee(ibkr, 100.0, 10, "taker", is_sell=False)
        self.assertEqual(buy_fee, 0.35)
        self.assertEqual(buy_reg, 0.0)

        # Tiny notional ($5) hits 1% notional cap ($0.05 < $0.35 min).
        cap_fee, _ = vcm.compute_leg_fee(ibkr, 0.50, 10, "taker", is_sell=False)
        self.assertEqual(cap_fee, 0.05)

        # Sell leg incurs SEC + FINRA TAF regulatory fees.
        sell_fee, sell_reg = vcm.compute_leg_fee(ibkr, 100.0, 200, "taker", is_sell=True)
        self.assertEqual(sell_fee, 0.70)  # 200 * 0.0035
        expected_reg = round(20000.0 * 0.0000278 + 200 * 0.000166, 6)
        self.assertEqual(sell_reg, expected_reg)

    def test_alpaca_paper_zero_commission_and_lower_bps_than_event_venues(self) -> None:
        alpaca_rt = vcm.evaluate_round_trip(
            "alpaca_paper",
            entry_price=100.0,
            exit_price=102.0,
            quantity=20,
        )
        kalshi_rt = vcm.evaluate_round_trip(
            "kalshi",
            entry_price=0.50,
            exit_price=0.60,
            quantity=100,
        )
        self.assertEqual(alpaca_rt.entry_fee_usd, 0.0)
        self.assertEqual(alpaca_rt.exit_fee_usd, 0.0)
        self.assertGreater(alpaca_rt.regulatory_fee_usd, 0.0)
        self.assertLess(alpaca_rt.breakeven_edge_bps, 10.0)
        self.assertGreater(kalshi_rt.breakeven_edge_bps, 1000.0)

    def test_paper_only_cliff_edge_refuses_live_mode_and_invalid_settlement(self) -> None:
        self.assertTrue(vcm.PAPER_ONLY)
        with self.assertRaises(ValueError):
            vcm.evaluate_round_trip(
                "kalshi",
                entry_price=0.50,
                exit_price=0.60,
                quantity=10,
                mode="live",
            )
        with self.assertRaises(ValueError):
            vcm.evaluate_round_trip(
                "ibkr_tiered",
                entry_price=100.0,
                exit_price=1.0,
                quantity=10,
                held_to_settlement=True,
            )
        with self.assertRaises(ValueError):
            vcm.evaluate_round_trip(
                "kalshi",
                entry_price=0.50,
                exit_price=0.75,
                quantity=10,
                held_to_settlement=True,
            )

    def test_cli_demo_json_and_markdown_deterministic(self) -> None:
        buf1 = io.StringIO()
        with redirect_stdout(buf1):
            rc1 = vcm.main(["--demo", "--json"])
        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            rc2 = vcm.main(["--demo", "--json"])
        self.assertEqual(rc1, 0)
        self.assertEqual(rc2, 0)
        self.assertEqual(buf1.getvalue(), buf2.getvalue())

        payload = json.loads(buf1.getvalue())
        self.assertTrue(payload["paper_only"])
        self.assertEqual(len(payload["scenarios"]), 5)

        md_buf = io.StringIO()
        with redirect_stdout(md_buf):
            rc_md = vcm.main(["--demo"])
        self.assertEqual(rc_md, 0)
        self.assertIn("| Scenario | Venue |", md_buf.getvalue())
        self.assertIn("kalshi", md_buf.getvalue())
        self.assertIn("polymarket", md_buf.getvalue())
        self.assertIn("ibkr_tiered", md_buf.getvalue())
        self.assertIn("alpaca_paper", md_buf.getvalue())


if __name__ == "__main__":
    unittest.main()
