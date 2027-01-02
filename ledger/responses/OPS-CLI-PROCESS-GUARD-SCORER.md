# OPS-CLI-PROCESS-GUARD-SCORER — Wire 6 More Landed CLIs into `ops_cli` (37 -> 43 Domains)

- **Status:** `READY_FOR_REVIEW` (ASK-4 Fast-Path Candidate)
- **PR:** `#106` (`https://github.com/inertiald/FreeTalon/pull/106`)
- **Branch:** `dev/ledger-ops-cli-process-guard-scorer-2027-01-02`
- **Base `main`:** `8d0d1ea9f40881f433820ba0d0d2c958a415e108`
- **Tip SHA:** `ed1591e5df94200a5c257d148e6e534a55238eb6`
- **Date:** 2027-01-02 05:50 PT

## Summary
Wires six additional standalone landed operator CLIs into the lazy-loaded unified `freetalon ops` CLI (`freetalon/fleet/ops_cli.py`, 37 -> 43 domains across existing categories) with zero eager imports and zero overlap with open PRs `#104` and `#105`:

- `process-group` (`[fleet]` -> `freetalon.fleet.process_group:main`): Orphan-free process-group job runner, teardown & live self-proof CLI.
- `launch-guards` (`[recovery]` -> `freetalon.screening.launch_guards:main`): Train-clone backward-push guard, sequencer discipline & batch cooldown CLI.
- `clause-scorer` (`[gate]` -> `freetalon.screening.holdout.clause_scorer:main`): Holdout clause-judge deterministic scorer CLI.
- `chirp-ifs` (`[interface]` -> `freetalon.pairing.chirp_ifs:main`): CHIRP mathematically derived fractal-flame visual & framebuffer CLI.
- `layer-boundary` (`[safety]` -> `freetalon.layer_boundary:main`): Layer-boundary dependency & contract auditor CLI.
- `stage-round-f` (`[gate]` -> `scripts.stage_clean_install_round_f:main`): Clean-install Round F staging & verification CLI.

## Files Touched (2 files)
- `freetalon/fleet/ops_cli.py`: registers the 6 new `OpsDomain` entries in `DEFAULT_DOMAINS` and updates the module docstring.
- `tests/test_fleet_ops_cli.py`: updates expected registry/category sets (purely additive strict supersets) and adds `test_process_guard_scorer_visual_boundary_and_round_f_domains_doctor_and_help` verifying live `doctor --json` and `--help` across all 6 new domains.

## Scoped Verification (Local Standing Bar)
- `python3 -W error -m py_compile freetalon/fleet/ops_cli.py tests/test_fleet_ops_cli.py`: **PASS** (`rc=0`).
- `python3 -W error -m unittest tests.test_fleet_ops_cli`: **`16/16 PASS x 5 consecutive runs`** (`0.393s`–`0.429s`, `0` warnings, `0` errors) + post-newline re-verify PASS (`0.411s`).
- `python3 scripts/fast_path_classifier.py --audit-coupling --audit-changed-only --fail-on-hazards --enforce-fast-path --files freetalon/fleet/ops_cli.py tests/test_fleet_ops_cli.py`:
  - **`VERDICT: FAST_PATH_ISOLATED`**
  - **`SCOPED_CMD: python3 -W error -m unittest tests.test_fleet_ops_cli`**
  - **`COUPLING_HAZARDS: 0 (high=0, low=0)`**
- Secrets scan & trailing-newline check: **CLEAN (`0` hits)**.
- Hosted GitHub Actions `Tests` CI is advisory only per house rules.
