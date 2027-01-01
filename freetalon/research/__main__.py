"""CLI entrypoint for the three-track research pipeline."""

from __future__ import annotations

import argparse
import json
import random
import sys
from typing import List, Sequence, Tuple

from .association import SeriesPoint, SignalEvent, mine_signal_associations
from .event_study import EventStudySpec, run_event_study
from .null_calibration import AntagonisticGateConfig, evaluate_antagonistic_gate


def _build_demo_corpus(seed: int = 7) -> Tuple[List[SeriesPoint], List[SignalEvent]]:
    rng = random.Random(seed)
    series: List[SeriesPoint] = []
    events: List[SignalEvent] = []
    t0 = 1_700_000_000
    step = 86_400
    price = 100.0
    event_bars = set(range(40, 260, 12))
    for i in range(280):
        ts = t0 + i * step
        # Plant a clean +2.5% post-event drift on bar i+1 for demo signal
        drift = 0.025 if (i - 1) in event_bars else 0.0
        noise = rng.gauss(0.0, 0.005)
        price = max(1.0, price * (1.0 + drift + noise))
        series.append(SeriesPoint(entity="DEMO", timestamp_s=ts, close=price))
        if i in event_bars:
            events.append(SignalEvent(signal_id="planted_alpha", entity="DEMO", timestamp_s=ts))
    return series, events


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python3 -m freetalon.research",
        description="FreeTalon three-track research pipeline (paper-only).",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name in ("mine", "event-study", "calibrate"):
        p = sub.add_parser(name)
        p.add_argument("--demo", action="store_true", help="Run on a deterministic demo corpus.")
        p.add_argument("--seed", type=int, default=7)

    args = parser.parse_args(argv)
    if not args.demo:
        parser.error("Provide --demo (file ingestion plugs in via library API).")

    series, events = _build_demo_corpus(seed=args.seed)
    if args.cmd == "mine":
        res = mine_signal_associations(series, events, horizons=(1, 3, 5), n_permutations=200)
        print(json.dumps([r.to_dict() for r in res], indent=2))
        return 0
    if args.cmd == "event-study":
        spec = EventStudySpec(study_id="demo_study", event_post_bars=3)
        rep = run_event_study(spec, series, events)
        print(json.dumps(rep.to_dict(), indent=2))
        return 0
    gate = evaluate_antagonistic_gate(
        "planted_alpha",
        series,
        events,
        AntagonisticGateConfig(horizon_bars=3, n_null_worlds=100, seed=args.seed),
    )
    print(json.dumps(gate.to_dict(), indent=2))
    return 0 if gate.verdict == "PROMOTE_PAPER" else 2


if __name__ == "__main__":
    sys.exit(main())
