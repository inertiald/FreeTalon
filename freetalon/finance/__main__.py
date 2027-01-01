"""CLI for deterministic finance episode closing and PnL-blind prompt checks."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from freetalon.finance.assessment import PnLLeakError, assert_pnl_blind_prompt
from freetalon.finance.episodes import evaluate_episodes_batch


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python3 -m freetalon.finance",
        description="Deterministic finance episode closing & PnL-blind prompt audit.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_close = sub.add_parser("close-episodes", help="Evaluate episode closing rules.")
    p_close.add_argument("--episodes", required=True, help="JSON file of episode specs")
    p_close.add_argument("--prices", required=True, help="JSON file mapping SYMBOL -> bars")
    p_close.add_argument("--as-of", default=None, help="Optional YYYY-MM-DD cutoff")
    p_close.add_argument("--format", choices=("json", "markdown"), default="json")

    p_check = sub.add_parser("check-prompt", help="Verify a prompt text is PnL-blind.")
    p_check.add_argument("--file", required=True, help="Path to prompt text file")

    args = parser.parse_args(argv)

    if args.command == "close-episodes":
        specs = json.loads(Path(args.episodes).read_text(encoding="utf-8"))
        prices = json.loads(Path(args.prices).read_text(encoding="utf-8"))
        summary = evaluate_episodes_batch(specs, prices, as_of_date=args.as_of)
        if args.format == "markdown":
            sys.stdout.write(summary.to_markdown())
        else:
            sys.stdout.write(json.dumps(summary.to_dict(), indent=2) + "\n")
        return 0

    if args.command == "check-prompt":
        text = Path(args.file).read_text(encoding="utf-8")
        try:
            assert_pnl_blind_prompt(text)
        except PnLLeakError as exc:
            sys.stderr.write(f"FAIL: {exc}\n")
            return 1
        sys.stdout.write("PASS: prompt is PnL-blind\n")
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
