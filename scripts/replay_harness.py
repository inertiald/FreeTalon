#!/usr/bin/env python3
"""Replay preserved run records through current ledger code (CPU only).

Usage:
    python3 scripts/replay_harness.py \
        --results-dir /home/seeker/freetalon-workspace/stewbert/archive-deltacaller-f9ec625-2026-12-18/results \
        --runs-root /home/seeker/freetalon-workspace/runs \
        [--out report.json]

Exit 0 iff every replayable trace reproduces its recorded
terminal boundary (verdict PASS); MISSING traces (result JSON
whose run directory was not preserved) are reported, not failed.
No LLM is called and no GPU is touched.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from freetalon.orchestrator.replay_harness import replay_corpus


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--results-dir", required=True)
    ap.add_argument("--runs-root", required=True)
    ap.add_argument("--out", default=None)
    args = ap.parse_args()
    result_files = sorted(Path(args.results_dir).glob("*.json"))
    report = replay_corpus(result_files, Path(args.runs_root))
    text = json.dumps(report, indent=2)
    if args.out:
        Path(args.out).write_text(text + "\n")
    print(text)
    failed = report["summary"].get("FAIL", 0)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
