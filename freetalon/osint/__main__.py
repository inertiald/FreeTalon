"""CLI entry point for the FreeTalon OSINT discovery engine."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Sequence

from freetalon.osint.engine import OSINTDiscoveryEngine, load_signal_rules
from freetalon.osint.provenance import load_feed_jsonl


def _cmd_discover(args: argparse.Namespace) -> int:
    rules = load_signal_rules(args.rules)
    engine = OSINTDiscoveryEngine(rules)
    report = engine.discover_from_jsonl_files(args.feeds)

    output = (
        report.to_markdown()
        if args.format == "markdown"
        else json.dumps(report.to_dict(), indent=2, sort_keys=True) + "\n"
    )
    if args.out:
        Path(args.out).write_text(output, encoding="utf-8")
    else:
        sys.stdout.write(output)

    if args.strict and report.rejected_rows:
        return 1
    return 0


def _cmd_validate_feeds(args: argparse.Namespace) -> int:
    total_accepted = 0
    all_rejected = []
    for feed_path in args.feeds:
        acc, rej = load_feed_jsonl(feed_path)
        total_accepted += len(acc)
        all_rejected.extend(rej)

    summary = {
        "accepted_items": total_accepted,
        "rejected_count": len(all_rejected),
        "rejected_rows": [r.to_dict() for r in all_rejected],
    }
    sys.stdout.write(json.dumps(summary, indent=2, sort_keys=True) + "\n")
    return 1 if all_rejected else 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python3 -m freetalon.osint",
        description="FreeTalon deterministic OSINT event & signal discovery engine.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_disc = sub.add_parser("discover", help="Run discovery over collected JSONL feeds.")
    p_disc.add_argument("--feeds", action="append", required=True, help="Path to JSONL feed file.")
    p_disc.add_argument("--rules", required=True, help="Path to pre-registered rules JSON.")
    p_disc.add_argument("--format", choices=("json", "markdown"), default="json")
    p_disc.add_argument("--out", default=None, help="Optional output file path.")
    p_disc.add_argument(
        "--strict",
        action="store_true",
        help="Exit 1 if any feed row is quarantined for provenance/schema violation.",
    )
    p_disc.set_defaults(func=_cmd_discover)

    p_val = sub.add_parser(
        "validate-feeds",
        help="Verify all JSONL feed rows satisfy the self-collected provenance invariant.",
    )
    p_val.add_argument("--feeds", action="append", required=True, help="Path to JSONL feed file.")
    p_val.set_defaults(func=_cmd_validate_feeds)

    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
