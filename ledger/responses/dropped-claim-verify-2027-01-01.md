# Response — Dropped-Response Fleet-Jobs Claim Recovery Verifier (INTAKE 2026-12-28)

- **Status:** `READY_FOR_REVIEW`
- **PR:** https://github.com/inertiald/FreeTalon/pull/61 (`#61`)
- **Branch:** `dev/ledger-dropped-claim-verify-2027-01-01` (branched off `main` `1129f8c`, tip `2497c54`)
- **Board Reference:** `BOARD.md` §6 INTAKE (`2026-12-28`: *Fleet-jobs channel server drops responses — stranded claimed job*; remainder: *reproduce a dropped-response claim against the landed lease/fencing code and record cured / not-cured*)
- **Disjointness:** 100% additive, zero file overlap with all 28 open PRs (`#33`–`#60`) and `main`.

## Delivered Artifacts
1. **`scripts/verify_dropped_claim_recovery.py`**:
   - Local `ThreadingHTTPServer` (`DroppedClaimHarnessServer`) backed by a real `FleetJobsDispatcher` queue tree (`queue/{pending,claimed,done}`, `results/`, `runs/`), implementing `/claim`, `/heartbeat`, `/result`, and `/fail` with one-shot post-commit TCP socket closure to force a genuine `http.client.RemoteDisconnected` after `pending -> claimed`.
   - Proves all 4 invariants and emits `verdict: "CURED" | "NOT_CURED"` (`--json` supported):
     - `retryable_addressed_alive_requeue_same` (lease expiry requeues addressed `attempt 1 -> 2`; all forged/late `attempt=1` `/heartbeat`, `/result`, `/fail` calls return `409 Conflict` with `STALE-ATTEMPT`; `attempt=2` completes `done`).
     - `retryable_addressed_stale_reroute_pool` (stale addressed node reroutes to pool, healthy peer claims & finishes `attempt=2`, late `attempt=1` returns `409`).
     - `non_retryable_lost_at_lease_expiry` (non-retryable dropped claim transitions to named `lost` at `180s << timeout_s + 600` and unblocks `dispatcher.wait()`).
     - `repeated_dropped_claims_exhaust_at_max_attempts` (3 consecutive dropped claims terminate boundedly at `3/3` as `lost`).
2. **`tests/test_fleet_jobs_dropped_claim.py`**:
   - 6 hermetic `unittest` cases pinning the full `CURED` suite, real `RemoteDisconnected` on-disk claim commit, live-lease non-eviction, heartbeat extension + `409` fencing, stale `/fail` isolation, and CLI `--json` exit code.

## Scoped Verification
- `python3 -W error -m py_compile` on both new files: **PASS** (0 warnings).
- `python3 -W error -m unittest tests.test_fleet_jobs_dropped_claim tests.test_fleet_jobs_lease`: **31/31 PASS × 5 consecutive runs** (`~0.40s/run`, 0 warnings; `6/6` new + `25/25` existing lease tests).
- `python3 -W error scripts/verify_dropped_claim_recovery.py`: **PASS** (`CURED`, 4/4 scenarios).
- Secrets & loopback-literal scan: **CLEAN**.
- Hosted GitHub Actions `Tests` CI is advisory only per house rules; local standing bar is authoritative.

## Keeper review — 2027-01-01 10:32 PT: ACCEPTED

Scoped verification at exact tip 2497c546b394998ec14190625220efbdd2d5e822 (real suite, detached checkout): tests.test_fleet_jobs_dropped_claim 6/6 OK rc=0. Log: stewbert/tracking/pr-review-61-2027-01-01.log (seeker7).
ACCEPTED pending train; train position 36, behind PR #60. Trains serialize on expected-main; #33 in flight at collection.
