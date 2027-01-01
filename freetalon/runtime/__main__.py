"""CLI entry point for `python3 -m freetalon.runtime`."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import List, Optional

from .engine import ProjectStateStore, run_demo


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python3 -m freetalon.runtime",
        description="FreeTalon generic tenant project runtime CLI.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_demo = sub.add_parser(
        "demo",
        help="Run a self-contained ephemeral demo (retry, provenance enforcement, escalation).",
    )
    p_demo.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON.")

    p_status = sub.add_parser(
        "status",
        help="Inspect a persisted ProjectStateStore JSON file.",
    )
    p_status.add_argument("--state", required=True, help="Path to runtime state JSON.")
    p_status.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON.")

    args = parser.parse_args(argv)

    if args.command == "demo":
        out = run_demo()
        if args.as_json:
            print(json.dumps(out, indent=2, sort_keys=True))
        else:
            for rec in out["runs"]:
                print(
                    f"[{rec['project_id']}] run={rec['run_id']} attempt={rec['attempt']} "
                    f"status={rec['status']} error={rec['error']}"
                )
            print("summary:", json.dumps(out["summary"], sort_keys=True))
        return 0

    if args.command == "status":
        store = ProjectStateStore(Path(args.state))
        states = store.load_all()
        snapshot = {pid: st.to_dict() for pid, st in sorted(states.items())}
        if args.as_json:
            print(json.dumps(snapshot, indent=2, sort_keys=True))
        else:
            if not snapshot:
                print("No projects recorded.")
            for pid, st in snapshot.items():
                print(
                    f"{pid}: runs={st['total_runs']} ok={st['total_successes']} "
                    f"fail_streak={st['consecutive_failures']} "
                    f"escalations={st['total_escalations']} next_due={st['next_due_at']}"
                )
        return 0

    return 2


if __name__ == "__main__":
    sys.exit(main())
