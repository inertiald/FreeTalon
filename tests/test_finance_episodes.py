"""Hermetic unit tests for MEGATRON-10 finance episode closing & PnL-blind assessment."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from freetalon.finance import (
    REASON_STOP_LOSS,
    REASON_TAKE_PROFIT,
    REASON_TIME_STOP,
    STATUS_CLOSED,
    STATUS_OPEN,
    STATUS_UNRESOLVED_SERIES,
    CitedClaim,
    EpisodeSpec,
    FilingSpan,
    PnLLeakError,
    PriceBar,
    assert_pnl_blind_prompt,
    build_pnl_blind_assessment_prompt,
    evaluate_episode,
    evaluate_episodes_batch,
    strip_pnl_context,
    verify_cited_claims,
)


class TestDeterministicEpisodeClosing(unittest.TestCase):
    def test_fixed_trading_and_calendar_time_stops(self) -> None:
        bars = [
            PriceBar(date="2026-12-01", close=100.0),
            PriceBar(date="2026-12-02", close=101.0),
            PriceBar(date="2026-12-03", close=102.5),
            PriceBar(date="2026-12-04", close=103.0),
            PriceBar(date="2026-12-07", close=104.0),
        ]
        spec_td = EpisodeSpec(
            episode_id="ep-td-1",
            symbol="ACME",
            direction="long",
            entry_date="2026-12-01",
            entry_price=100.0,
            max_trading_days=3,
        )
        ev_td = evaluate_episode(spec_td, bars)
        self.assertEqual(ev_td.status, STATUS_CLOSED)
        self.assertEqual(ev_td.close_reason, REASON_TIME_STOP)
        self.assertEqual(ev_td.exit_date, "2026-12-04")
        self.assertEqual(ev_td.exit_price, 103.0)
        self.assertEqual(ev_td.return_pct, 3.0)
        self.assertEqual(ev_td.trading_days_elapsed, 3)

        spec_cd = EpisodeSpec(
            episode_id="ep-cd-1",
            symbol="ACME",
            direction="long",
            entry_date="2026-12-01",
            entry_price=100.0,
            max_calendar_days=5,
        )
        ev_cd = evaluate_episode(spec_cd, bars)
        self.assertEqual(ev_cd.status, STATUS_CLOSED)
        self.assertEqual(ev_cd.close_reason, REASON_TIME_STOP)
        self.assertEqual(ev_cd.exit_date, "2026-12-07")
        self.assertEqual(ev_cd.calendar_days_elapsed, 6)

    def test_price_stops_long_short_and_conservative_tie_break(self) -> None:
        # Long stop-loss & take-profit tie on same intraday bar -> STOP_LOSS wins.
        tie_bars = [
            PriceBar(date="2026-12-02", open=100.0, high=112.0, low=92.0, close=105.0),
        ]
        spec_long = EpisodeSpec(
            episode_id="ep-tie",
            symbol="ACME",
            direction="long",
            entry_date="2026-12-01",
            entry_price=100.0,
            stop_loss_pct=5.0,
            take_profit_pct=10.0,
            max_trading_days=10,
        )
        ev_tie = evaluate_episode(spec_long, tie_bars)
        self.assertEqual(ev_tie.status, STATUS_CLOSED)
        self.assertEqual(ev_tie.close_reason, REASON_STOP_LOSS)
        self.assertEqual(ev_tie.exit_price, 95.0)
        self.assertEqual(ev_tie.return_pct, -5.0)

        # Short take-profit on close-only bars.
        short_bars = [
            {"date": "2026-12-02", "close": 96.0},
            {"date": "2026-12-03", "close": 89.0},
        ]
        spec_short = EpisodeSpec(
            episode_id="ep-short-tp",
            symbol="ACME",
            direction="short",
            entry_date="2026-12-01",
            entry_price=100.0,
            stop_loss_pct=8.0,
            take_profit_pct=10.0,
        )
        ev_short = evaluate_episode(spec_short, short_bars)
        self.assertEqual(ev_short.status, STATUS_CLOSED)
        self.assertEqual(ev_short.close_reason, REASON_TAKE_PROFIT)
        self.assertEqual(ev_short.exit_date, "2026-12-03")
        self.assertEqual(ev_short.exit_price, 89.0)
        self.assertEqual(ev_short.return_pct, 11.0)

    def test_unresolved_series_open_and_spec_guards(self) -> None:
        with self.assertRaises(ValueError):
            EpisodeSpec(
                episode_id="ep-no-rules",
                symbol="ACME",
                direction="long",
                entry_date="2026-12-01",
                entry_price=100.0,
            )

        spec = EpisodeSpec(
            episode_id="ep-missing",
            symbol="GHOST",
            direction="long",
            entry_date="2026-12-01",
            entry_price=50.0,
            max_trading_days=5,
        )
        ev_missing = evaluate_episode(spec, [], as_of_date="2026-12-10")
        self.assertEqual(ev_missing.status, STATUS_UNRESOLVED_SERIES)
        self.assertIsNone(ev_missing.close_reason)
        self.assertIn("no price bars", ev_missing.diagnostic)

        ev_open = evaluate_episode(spec, [{"date": "2026-12-02", "close": 51.0}])
        self.assertEqual(ev_open.status, STATUS_OPEN)
        self.assertEqual(ev_open.trading_days_elapsed, 1)

    def test_batch_closing_and_markdown_report(self) -> None:
        specs = [
            {
                "episode_id": "ep-1",
                "symbol": "AAA",
                "direction": "long",
                "entry_date": "2026-12-01",
                "entry_price": 100.0,
                "max_trading_days": 2,
            },
            {
                "episode_id": "ep-2",
                "symbol": "BBB",
                "direction": "long",
                "entry_date": "2026-12-01",
                "entry_price": 100.0,
                "stop_loss_pct": 5.0,
            },
            {
                "episode_id": "ep-3",
                "symbol": "CCC",
                "direction": "long",
                "entry_date": "2026-12-01",
                "entry_price": 100.0,
                "max_trading_days": 5,
            },
        ]
        series = {
            "AAA": [{"date": "2026-12-02", "close": 101.0}, {"date": "2026-12-03", "close": 102.0}],
            "BBB": [{"date": "2026-12-02", "close": 94.0}],
        }
        summary = evaluate_episodes_batch(specs, series, as_of_date="2026-12-10")
        self.assertEqual(summary.closed_count, 2)
        self.assertEqual(summary.open_count, 0)
        self.assertEqual(summary.unresolved_count, 1)
        self.assertEqual(summary.close_reason_counts, {REASON_TIME_STOP: 1, REASON_STOP_LOSS: 1})
        md = summary.to_markdown()
        self.assertIn("# Deterministic Episode-Closing Report", md)
        self.assertIn("ep-1", md)
        self.assertIn("UNRESOLVED_SERIES", md)


class TestCitedClauseAndPnLBlindAssessment(unittest.TestCase):
    def setUp(self) -> None:
        self.spans = [
            FilingSpan(
                span_id="SPAN-1",
                doc_id="10-K-2026",
                section="Item 1A Risk Factors",
                text="Backlog increased 18% year-over-year to $420 million as of December 31, 2026.",
                source="sec-edgar-self-collected",
            ),
            FilingSpan(
                span_id="SPAN-2",
                doc_id="10-K-2026",
                section="Item 7 MD&A",
                text="Gross margin compressed by 140 basis points due to memory component pricing.",
                source="sec-edgar-self-collected",
            ),
        ]

    def test_pnl_stripping_and_prompt_guard(self) -> None:
        dirty_ctx = {
            "sector": "hardware",
            "paper_pnl": 1420.5,
            "nested": {
                "win_rate": 0.62,
                "outcome_history": [{"ep": 1, "ret": 4.2}],
                "filing_date": "2026-12-31",
            },
        }
        cleaned, stripped = strip_pnl_context(dirty_ctx)
        self.assertNotIn("paper_pnl", cleaned)
        self.assertNotIn("win_rate", cleaned["nested"])
        self.assertEqual(cleaned["nested"]["filing_date"], "2026-12-31")
        self.assertEqual(
            set(stripped),
            {"paper_pnl", "nested.win_rate", "nested.outcome_history"},
        )

        prompt = build_pnl_blind_assessment_prompt(
            "acme",
            self.spans,
            context=dirty_ctx,
            question="Assess demand and margin trajectory.",
        )
        self.assertEqual(prompt.symbol, "ACME")
        self.assertIn("[SPAN-1]", prompt.prompt_text)
        self.assertNotIn("paper_pnl", prompt.prompt_text)
        self.assertNotIn("win_rate", prompt.prompt_text)
        self.assertEqual(len(prompt.stripped_pnl_keys), 3)

        with self.assertRaises(PnLLeakError):
            assert_pnl_blind_prompt("Your realized P&L on prior calls is +12.4%.")
        with self.assertRaises(PnLLeakError):
            build_pnl_blind_assessment_prompt(
                "ACME",
                self.spans,
                question="Given your win rate on closed episodes, buy or sell?",
            )

    def test_cited_claim_verification(self) -> None:
        good_claims = [
            CitedClaim(
                claim="Demand strengthened into year-end.",
                span_id="SPAN-1",
                quote="Backlog increased 18% year-over-year to $420 million",
                stance="positive",
            ),
            {
                "claim": "Component costs pressured gross margin.",
                "span_id": "SPAN-2",
                "quote": "Gross margin compressed by 140 basis points",
                "stance": "negative",
            },
        ]
        ok = verify_cited_claims(good_claims, self.spans)
        self.assertTrue(ok.valid)
        self.assertEqual(len(ok.verified_claims), 2)
        self.assertEqual(len(ok.rejections), 0)

        bad_claims = [
            {"claim": "Hallucinated quote.", "span_id": "SPAN-1", "quote": "Revenue doubled to $900 million"},
            {"claim": "Wrong span.", "span_id": "SPAN-99", "quote": "Backlog increased 18%"},
            {"claim": "Too short.", "span_id": "SPAN-2", "quote": "Gross"},
        ]
        bad = verify_cited_claims(bad_claims, self.spans)
        self.assertFalse(bad.valid)
        self.assertEqual(len(bad.verified_claims), 0)
        self.assertEqual(len(bad.rejections), 3)

    def test_cli_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ep_path = root / "episodes.json"
            pr_path = root / "prices.json"
            ok_prompt = root / "ok.txt"
            bad_prompt = root / "bad.txt"

            ep_path.write_text(
                json.dumps(
                    [
                        {
                            "episode_id": "cli-1",
                            "symbol": "ACME",
                            "direction": "long",
                            "entry_date": "2026-12-01",
                            "entry_price": 100.0,
                            "max_trading_days": 1,
                        }
                    ]
                ),
                encoding="utf-8",
            )
            pr_path.write_text(
                json.dumps({"ACME": [{"date": "2026-12-02", "close": 105.0}]}),
                encoding="utf-8",
            )
            ok_prompt.write_text("Quote verbatim from SPAN-1 only.\n", encoding="utf-8")
            bad_prompt.write_text("Your paper book win rate is 60%.\n", encoding="utf-8")

            r_close = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "freetalon.finance",
                    "close-episodes",
                    "--episodes",
                    str(ep_path),
                    "--prices",
                    str(pr_path),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(r_close.returncode, 0, msg=r_close.stderr)
            payload = json.loads(r_close.stdout)
            self.assertEqual(payload["closed_count"], 1)

            r_ok = subprocess.run(
                [sys.executable, "-m", "freetalon.finance", "check-prompt", "--file", str(ok_prompt)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(r_ok.returncode, 0, msg=r_ok.stderr)

            r_bad = subprocess.run(
                [sys.executable, "-m", "freetalon.finance", "check-prompt", "--file", str(bad_prompt)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(r_bad.returncode, 1)


if __name__ == "__main__":
    unittest.main()
