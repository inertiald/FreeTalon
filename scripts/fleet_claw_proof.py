#!/usr/bin/env python3
"""Real-fleet proof for FleetClaw slice 2.

Builds one plan node, executes it through the FleetClaw onto a live
fleet node via the job channel, and prints the record that lands in
the plan node's run record (lineage + artifacts). Run on the
dispatcher host (where the fleet-jobs root and census live):

    python3 scripts/fleet_claw_proof.py [--root DIR] [--run-id ID]

Exit 0 iff the node completed, its declared output came back with
the expected content, and lineage names run_id/job_id/node.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from freetalon.orchestrator.claws.fleet import FleetClaw
from freetalon.orchestrator.fleet_jobs import FleetJobsDispatcher


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=None,
                    help="fleet-jobs root (default: env / workspace layout)")
    ap.add_argument("--run-id", default=None)
    ap.add_argument("--timeout-s", type=float, default=300)
    args = ap.parse_args()

    run_id = args.run_id or f"fleetclaw-proof-{int(time.time())}"
    dispatcher = FleetJobsDispatcher(args.root)
    census = dispatcher.load_census()
    healthy = dispatcher.healthy_nodes()
    print(f"fleet root: {dispatcher.root}")
    print(f"census nodes: {len(census)}  healthy runners: {healthy}")
    if not healthy:
        print("PROOF FAIL: no healthy fleet runners "
              "(revive the channel first, e.g. fleet-jobs-start.sh)")
        return 1

    with tempfile.TemporaryDirectory(prefix="fleetclaw-proof-") as tmp:
        workdir = Path(tmp)
        (workdir / "input.txt").write_text("fleetclaw-slice2\n")
        node = SimpleNamespace(
            id="proof-transform",
            inputs={
                "argv": [
                    "python3", "-c",
                    "import os,pathlib,platform;"
                    "data=pathlib.Path('input.txt').read_text().strip();"
                    "pathlib.Path('outputs').mkdir(exist_ok=True);"
                    "pathlib.Path('outputs/result.txt').write_text("
                    "data+'|'+os.environ.get('FLEET_JOB_NODE','?')"
                    "+'|'+platform.node())",
                ],
                "env": {"MODE": "proof"},
                "input_files": ["input.txt"],
            },
            outputs=["result.txt"],
            timeout_s=args.timeout_s,
        )
        started = time.time()
        record = FleetClaw(dispatcher).execute_plan_node(
            node, run_id=run_id, workdir=workdir)
        wall = time.time() - started
        print(json.dumps(record, indent=2, sort_keys=True))
        print(f"dispatch wall: {wall:.1f}s")
        result_path = workdir / "result.txt"
        content = result_path.read_text() if result_path.exists() else ""
        print(f"declared output result.txt: {content!r}")
        fleet = record.get("fleet") or {}
        ok = (
            record.get("status") == "completed"
            and record.get("exit_code") == 0
            and content.startswith("fleetclaw-slice2|")
            and fleet.get("run_id") == run_id
            and bool(fleet.get("job_id"))
            and bool(fleet.get("node"))
            and fleet.get("job_state") == "done"
        )
        print("PROOF PASS" if ok else "PROOF FAIL")
        return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
