# TEST-SCREENING-DELIVERY — Hermetic CLI Tests for Fleet Screening Delivery Scripts

- **Status:** READY_FOR_REVIEW (ASK-4 Fast-Path Candidate)
- **Date:** 2027-01-02 07:49 PT
- **PR:** #114 (`https://github.com/inertiald/FreeTalon/pull/114`)
- **Branch:** `dev/ledger-test-screening-delivery-2027-01-02`
- **Tip:** `0d760cf0f28a4e6cc18b0182d52a1fd9a988a68b`
- **Base:** `main` (`95aac60079d77ea4541e727a1befe54b839c0d5f`)

## Scope
Pure test-only PR (`1` new file, `+490/-0`, `9` tests, `60` executable AST asserts [`58` `self.assert*` + `2` helper `assert` statements], zero production files touched, zero overlap with open PRs `#111`, `#112`, `#113`):

- `tests/test_screening_delivery_scripts.py`: closes the `0`-CLI-test gap on all three fleet screening delivery scripts (`scripts/ship_pinned_head.py`, `scripts/ship_heldout.py`, and `scripts/collect_results.py`, two of which were wired into `ops_cli` in PR `#109`):
  - `TestShipPinnedHeadCLI`: `build`, `verify`, `deliver --create --head`, `check-head` against real `git init` repos in `TemporaryDirectory()`, `refs/pinned-head-delivery/<sha>` assertion, `--head` mismatch rejection, tampered bundle SHA-256 rejection, and absent-commit error.
  - `TestShipHeldoutCLI`: default `exam-only` placement (proving `tests_a/` and `score.py` are excluded on `extract`), `--include-hidden-tests` + `--pinned-head` `full` placement, `worktrees/` exclusion, `verify`, `check-head`, and tampered bundle SHA-256 rejection.
  - `TestCollectResultsCLI`: `build` (with `mock.patch.dict(os.environ, ...)` + `--screening-head`), `verify`, multi-host `<collection>/<host_id>/` `ingest` + idempotent re-ingest, `aggregate` JSON summary across hosts, conflicting-byte rejection, and tampered bundle SHA-256 rejection.
  - `TestDeliveryScriptsArgErrors`: missing subcommand exits with `SystemExit(2)` across all three scripts.

## Scoped Verification (Local Standing Bar — ASK-4 Fast-Path)
- `python3 -W error -m py_compile tests/test_screening_delivery_scripts.py`: **PASS** (`rc=0`)
- `python3 -W error -m unittest tests.test_screening_delivery_scripts`: **`9/9 PASS x 5 consecutive runs`** (`1.325s`–`1.409s` unittest, `1.605s`–`1.690s` wall, `0` warnings, `0` errors)
- `scripts/fast_path_classifier.py --audit-coupling --audit-changed-only --fail-on-hazards --enforce-fast-path --files tests/test_screening_delivery_scripts.py`: **`VERDICT: FAST_PATH_ISOLATED`**, **`COUPLING_HAZARDS: 0 (high=0, low=0)`**
- Secrets & loopback-literal scan: **CLEAN (`0` hits)**; trailing newline verified (`True`)
- Hosted GitHub Actions `Tests` CI is advisory only per house rules.
