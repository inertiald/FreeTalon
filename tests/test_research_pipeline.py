"""Hermetic unit tests for the three-track learned-model research pipeline."""

from __future__ import annotations

import io
import json
import random
import unittest
from contextlib import redirect_stdout
from typing import List, Sequence, Tuple

from freetalon.research import (
    AntagonisticGateConfig,
    EventStudySpec,
    NullCalibrationConfig,
    ProvenanceError,
    SeriesPoint,
    SignalEvent,
    benjamini_hochberg,
    evaluate_antagonistic_gate,
    mine_signal_associations,
    run_event_study,
    run_synthetic_null_calibration,
    validate_provenance,
)
from freetalon.research.__main__ import main as research_cli_main


def _make_synthetic_market(
    *,
    n_bars: int = 300,
    event_bars: Sequence[int] = (),
    planted_jump: float = 0.0,
    beta: float = 1.2,
    seed: int = 101,
) -> Tuple[List[SeriesPoint], List[SeriesPoint], List[SignalEvent]]:
    rng = random.Random(seed)
    t0 = 1_700_000_000
    step = 86_400
    bm_price = 100.0
    ent_price = 100.0
    bm_series: List[SeriesPoint] = []
    ent_series: List[SeriesPoint] = []
    events: List[SignalEvent] = []
    ev_set = set(event_bars)

    for i in range(n_bars):
        ts = t0 + i * step
        bm_ret = rng.gauss(0.0002, 0.006)
        bm_price *= 1.0 + bm_ret
        jump = planted_jump if (i - 1) in ev_set else 0.0
        ent_ret = 0.0001 + beta * bm_ret + jump + rng.gauss(0.0, 0.003)
        ent_price *= 1.0 + ent_ret
        bm_series.append(SeriesPoint(entity="MKT", timestamp_s=ts, close=bm_price))
        ent_series.append(SeriesPoint(entity="ENT", timestamp_s=ts, close=ent_price))
        if i in ev_set:
            events.append(SignalEvent(signal_id="sig_a", entity="ENT", timestamp_s=ts))
    return bm_series, ent_series, events


class TestResearchPipeline(unittest.TestCase):
    def test_strict_provenance_rejects_blended_and_gap_fill(self) -> None:
        self.assertEqual(validate_provenance("self-collected"), "self-collected")
        self.assertEqual(validate_provenance("self_collected"), "self-collected")
        for bad in ("gap-fill", "yahoo-finance", "third-party", "blended", "synthetic", ""):
            with self.assertRaises(ProvenanceError):
                SeriesPoint(entity="X", timestamp_s=100, close=10.0, provenance=bad)
            with self.assertRaises(ProvenanceError):
                SignalEvent(signal_id="s", entity="X", timestamp_s=100, provenance=bad)

    def test_track1_no_lookahead_and_fdr_monotonicity(self) -> None:
        ev_bars = list(range(30, 260, 12))
        _, ent_series, strong_events = _make_synthetic_market(
            event_bars=ev_bars, planted_jump=0.03, beta=0.0, seed=11
        )
        # Add a pure-noise second signal on interleaved bars
        noise_events = [
            SignalEvent(signal_id="sig_noise", entity="ENT", timestamp_s=ent_series[i].timestamp_s)
            for i in range(36, 260, 12)
        ]
        results = mine_signal_associations(
            ent_series,
            strong_events + noise_events,
            horizons=(1, 3),
            min_samples=5,
            n_permutations=300,
            seed=19,
        )
        self.assertEqual(len(results), 4)
        by_key = {(r.signal_id, r.horizon_bars): r for r in results}
        strong = by_key[("sig_a", 1)]
        noise = by_key[("sig_noise", 1)]
        self.assertGreater(strong.mean_return, 0.02)
        self.assertLess(strong.q_value, 0.05)
        self.assertGreater(noise.q_value, strong.q_value)
        # Verify Benjamini-Hochberg monotonicity directly
        q = benjamini_hochberg([0.001, 0.04, 0.25, 0.90])
        self.assertEqual(q, sorted(q))

    def test_track2_event_study_recovers_beta_and_car_with_dedupe(self) -> None:
        ev_bars = [60, 62, 100, 140, 180, 220]  # 62 is within dedupe_window=5 of 60
        bm_series, ent_series, events = _make_synthetic_market(
            n_bars=260, event_bars=ev_bars, planted_jump=0.04, beta=1.35, seed=23
        )
        spec = EventStudySpec(
            study_id="edgar_car_test",
            estimation_bars=30,
            pre_event_gap_bars=2,
            event_pre_bars=0,
            event_post_bars=3,
            dedupe_window_bars=5,
        )
        report = run_event_study(spec, ent_series, events, benchmark_series=bm_series)
        self.assertEqual(report.n_events_input, 6)
        self.assertEqual(report.n_events_deduped, 1)
        self.assertEqual(report.n_events_evaluated, 5)
        self.assertEqual(len(report.spec_sha256), 64)
        self.assertGreater(report.mean_car, 0.025)
        self.assertGreater(report.t_stat, 3.0)
        # Pre-event OLS beta should closely track planted beta=1.35
        mean_beta = sum(r.beta for r in report.results) / len(report.results)
        self.assertAlmostEqual(mean_beta, 1.35, delta=0.35)

    def test_track3_null_calibration_rejects_noise_and_passes_signal(self) -> None:
        ev_bars = list(range(30, 270, 10))
        _, noise_series, noise_events = _make_synthetic_market(
            n_bars=300, event_bars=ev_bars, planted_jump=0.0, beta=0.0, seed=31
        )
        noise_rep = run_synthetic_null_calibration(
            "sig_a",
            noise_series,
            noise_events,
            NullCalibrationConfig(horizon_bars=2, n_worlds=100, alpha=0.05, seed=31),
        )
        self.assertFalse(noise_rep.passed)

        _, sig_series, sig_events = _make_synthetic_market(
            n_bars=300, event_bars=ev_bars, planted_jump=0.03, beta=0.0, seed=31
        )
        sig_rep = run_synthetic_null_calibration(
            "sig_a",
            sig_series,
            sig_events,
            NullCalibrationConfig(horizon_bars=2, n_worlds=100, alpha=0.05, seed=31),
        )
        self.assertTrue(sig_rep.passed)
        self.assertLessEqual(sig_rep.empirical_p_value, 0.05)

    def test_antagonistic_gate_promotes_clean_signal_and_rejects_cost_fragile(self) -> None:
        ev_bars = list(range(30, 270, 10))
        _, sig_series, sig_events = _make_synthetic_market(
            n_bars=300, event_bars=ev_bars, planted_jump=0.028, beta=0.0, seed=41
        )
        promoted = evaluate_antagonistic_gate(
            "sig_a",
            sig_series,
            sig_events,
            AntagonisticGateConfig(
                horizon_bars=2,
                min_samples=12,
                n_null_worlds=100,
                round_trip_cost_bps=15.0,
                seed=41,
            ),
        )
        self.assertEqual(promoted.verdict, "PROMOTE_PAPER")
        self.assertTrue(all(promoted.checks.values()))

        # Huge transaction-cost haircut must reject the same signal
        cost_rejected = evaluate_antagonistic_gate(
            "sig_a",
            sig_series,
            sig_events,
            AntagonisticGateConfig(
                horizon_bars=2,
                min_samples=12,
                n_null_worlds=100,
                round_trip_cost_bps=500.0,
                seed=41,
            ),
        )
        self.assertEqual(cost_rejected.verdict, "REJECT")
        self.assertFalse(cost_rejected.checks["cost_haircut"])

    def test_antagonistic_gate_rejects_oos_inversion(self) -> None:
        # Plant positive jump only in first half, negative jump in OOS tail
        t0 = 1_700_000_000
        step = 86_400
        price = 100.0
        ev_bars = list(range(20, 220, 10))
        ev_set = set(ev_bars)
        series: List[SeriesPoint] = []
        events: List[SignalEvent] = []
        for i in range(250):
            ts = t0 + i * step
            if (i - 1) in ev_set:
                ret = 0.04 if (i - 1) < 140 else -0.02
            else:
                ret = 0.0
            price *= 1.0 + ret
            series.append(SeriesPoint(entity="INV", timestamp_s=ts, close=price))
            if i in ev_set:
                events.append(SignalEvent(signal_id="sig_inv", entity="INV", timestamp_s=ts))

        res = evaluate_antagonistic_gate(
            "sig_inv",
            series,
            events,
            AntagonisticGateConfig(horizon_bars=2, min_samples=10, n_null_worlds=80, seed=55),
        )
        self.assertEqual(res.verdict, "REJECT")
        self.assertFalse(res.checks["walk_forward_oos"])

    def test_cli_demo_round_trip(self) -> None:
        for cmd in ("mine", "event-study", "calibrate"):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = research_cli_main([cmd, "--demo", "--seed", "7"])
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            if cmd == "calibrate":
                self.assertEqual(payload["verdict"], "PROMOTE_PAPER")
            elif cmd == "event-study":
                self.assertGreater(payload["n_events_evaluated"], 10)
            else:
                self.assertGreater(len(payload), 0)


if __name__ == "__main__":
    unittest.main()
