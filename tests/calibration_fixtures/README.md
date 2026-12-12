# Gate calibration fixtures

Per-gate discrimination fixtures for the plan validator and the
execution judge, built to `gate-calibration-design-2026-12-11.md`
(BACKLOG #166). Regenerate with
`scripts/build_gate_calibration_fixtures.py` — the seed definitions
live in `freetalon/orchestrator/calibration/seed_fixtures.py`.

- `dev/` — the visible split, one JSONL file per gate.
- `holdout.sealed.json` — the sealed split: ciphertext plus an
  id/category/sha256 manifest only. The key lives outside the repo
  (see `freetalon/orchestrator/calibration/holdout.py`). No holdout
  fixture may be copied into dev; a disclosed holdout fixture is
  retired to dev and replaced, never just removed.

Fixtures are immutable once merged (design 1.2): correcting an
expectation is a new fixture with a supersedes note, never an
in-place edit. The battery REPORTS regression; it never blocks a
merge (design 4.5).
