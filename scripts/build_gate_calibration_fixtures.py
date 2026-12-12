#!/usr/bin/env python3
"""Build the gate-calibration fixture corpus (BACKLOG #166).

Writes the dev split as JSONL (one file per gate) under
``tests/calibration_fixtures/dev/`` and the holdout split SEALED
(``tests/calibration_fixtures/holdout.sealed.json`` -- ciphertext +
id/category manifest only; the key lives outside the repo, see
``freetalon/orchestrator/calibration/holdout.py``). Fixtures are
immutable once merged (design 1.2): correcting an expectation means
a new fixture, never an in-place edit of a merged one.
"""

from __future__ import annotations

import json
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from freetalon.orchestrator.calibration import holdout, seed_fixtures


def main() -> int:
    root = Path(__file__).resolve().parent.parent
    out_dir = root / "tests" / "calibration_fixtures"
    dev_dir = out_dir / "dev"
    dev_dir.mkdir(parents=True, exist_ok=True)

    dev = seed_fixtures.dev_fixtures()
    by_gate: dict[str, list] = defaultdict(list)
    for fx in dev:
        by_gate[fx.gate_id].append(fx)
    for gate_id, fixtures in sorted(by_gate.items()):
        path = dev_dir / f"{gate_id.lower().replace('-', '')}.jsonl"
        with path.open("w", encoding="utf-8") as handle:
            for fx in fixtures:
                handle.write(json.dumps(fx.to_dict(), sort_keys=True) + "\n")

    key = holdout.load_or_create_key()
    blob = holdout.seal_fixtures(seed_fixtures.holdout_fixtures(), key)
    holdout.assert_no_dev_leak(dev, blob)
    (out_dir / "holdout.sealed.json").write_text(
        json.dumps(blob, indent=1), encoding="utf-8")
    print(
        f"dev fixtures: {len(dev)} across {len(by_gate)} gates; "
        f"holdout sealed: {len(blob['entries'])} fixtures")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
