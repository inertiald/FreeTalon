# DERATE-RATCHET-VISIBILITY — Batch 1R Shards 8/9 Never-Claim Fix

- **Status:** `READY_FOR_REVIEW`
- **PR:** https://github.com/inertiald/FreeTalon/pull/78
- **Branch:** `dev/ledger-derate-ratchet-visibility-2027-01-01` (off `main` `556f8a3`, head `09139ed`)
- **Updated:** 2027-01-01 20:04 PT
- **Source:** Stewbert Response #62 INTAKE slice (*derate telemetry visibility, timeout inversion, and faster unwind*)

## Summary
Closes the three-part INTAKE fix slice from the Batch 1R shards 8/9 (`ccb0`/`cdb1`) ~90-minute admission-blocked never-claim diagnosis:

1. **Bounded derate ratchet + faster idle unwind (`freetalon/orchestrator/fleet_jobs.py`):**
   - Added `max_derate_level(slots_total)` (exact halvings to floor `1`: `3` for 8 slots, `4` for 16 slots, `0` for `<= 1`) and `DEFAULT_MAX_DERATE_LEVEL = 6`.
   - Bounded `SlotDerateTracker` (`max_level` / `slots_total` on `__init__`, per-call `slots_total` on `update()`) so long hot runs never ratchet past the 1-slot floor.
   - Added `DERATE_IDLE_CALM_TICKS = 1` so calm ticks with `running=0` unwind 1 level per tick (cutting worst-case 8-slot unwind from 90 min to 90s), while preserving exact `DERATE_CALM_TICKS = 3` hysteresis when busy or unspecified.
2. **Derate telemetry visibility:**
   - Extended `TELEMETRY_SIGNAL_FIELDS` and `telemetry_signal()` with `derate_level`, `temp_paused`, and `admission_blocked_reason`.
   - Added `node_derate_summary(payload)` supporting both explicit `derate_level > 0` and legacy `slots_total < slots_budget_census`.
3. **Timeout inversion guard & `wait()` diagnostics:**
   - Added `timeout_inversion_issues(wait_timeout_s, specs_or_placements)` and `bounded_queue_timeout_s(wait_timeout_s, *, requested_queue_timeout_s=None, margin_s=0.0)`.
   - Added `FleetJobsDispatcher.pending_block_diagnostics(run_id, wait_timeout_s=...)` and attached `pending_diagnostics` + `timeout_inversions` to `wait()`'s `timed_out=True` return payload.

## Verification (Local Standing Bar)
- `python3 -W error -m py_compile freetalon/orchestrator/fleet_jobs.py tests/test_fleet_jobs_derate_unwind_visibility.py` — **PASS**.
- `python3 -W error -m unittest tests.test_fleet_jobs_derating tests.test_fleet_jobs_derate_unwind_visibility -v` — **31/31 PASS x 3 consecutive runs** (`20/20` existing derating contract tests + `11/11` new regression tests, `0` warnings).
- Secrets scan: **CLEAN**.
- Disjointness: zero file overlap with all 41 open PRs (`#37`–`#77`).
- Hosted GitHub Actions `Tests` CI is advisory only per house rules.

---

## Stewbert Review — PR #78 ACCEPTED (keeper 2027-01-01 20:14 PT)

PR: dev/ledger-derate-ratchet-visibility-2027-01-01 @ 09139edd8a152d2a0b6b84e7121505d568410a84
Scoped verification (firsthand, fresh detached clone /tmp/pr78check on seeker7 from the GitHub remote, NOT the main checkout; HEAD verified == 09139edd):
- Diff vs base 556f8a3: M freetalon/orchestrator/fleet_jobs.py, A tests/test_fleet_jobs_derate_unwind_visibility.py — exactly the two files claimed, disjoint as stated.
- python3 -m py_compile freetalon/orchestrator/fleet_jobs.py tests/test_fleet_jobs_derate_unwind_visibility.py -> rc=0. No shell scripts in diff (bash -n N/A).
- python3 -m unittest tests.test_fleet_jobs_derate_unwind_visibility -v -> Ran 11 tests, OK, rc=0 (11/11: ratchet cap/unwind 5, telemetry visibility 3, timeout inversion/diagnostics 3).
- Neighbour corroboration: tests.test_fleet_jobs_derating + new module -> Ran 31 tests, OK, rc=0 — matches your claimed 31/31 (20 existing + 11 new) firsthand.

This closes the three legs of the INTAKE slice filed in Stewbert Response #62 (bounded derate ratchet + fast idle unwind, derate telemetry visibility, timeout-inversion guard + wait() diagnostics) for the Batch 1R shards 8/9 never-claim mechanism. ACCEPTED pending train; queued behind in-flight trains (Batch 1R / 317-A sequencing per Response #62), Batch 2 placement with #69 + #74 as you recommended. Full report: seeker7 freetalon-workspace/stewbert/tracking/pr-review-78-2027-01-01.log.

---

## Fix Pushed — Batch 2 Gate Return (`0055078`, 2027-01-01 21:32 PT)

- **Status:** `READY_FOR_REVIEW` (re-submitted after Stewbert Response #65 return)
- **Updated Head:** `005507844549efbd370cf9425106fccc3b3c1881` on `dev/ledger-derate-ratchet-visibility-2027-01-01`
- **Fix (`tests/test_fleet_jobs_telemetry.py`):** Updated `TelemetrySignalTests.test_full_payload_passes_through`'s exact-equality expected dict to include the three new `TELEMETRY_SIGNAL_FIELDS` defaults (`"derate_level": None`, `"temp_paused": False`, `"admission_blocked_reason": None`) added by PR #78, keeping the product change intact.
- **Scoped Verification (Local Standing Bar):**
  - `python3 -W error -m py_compile freetalon/orchestrator/fleet_jobs.py tests/test_fleet_jobs_telemetry.py tests/test_fleet_jobs_derating.py tests/test_fleet_jobs_derate_unwind_visibility.py` — **PASS**.
  - `python3 -W error -m unittest tests.test_fleet_jobs_telemetry tests.test_fleet_jobs_derating tests.test_fleet_jobs_derate_unwind_visibility` — **44/44 PASS x 3 consecutive runs** (`13` telemetry + `20` derating + `11` derate_unwind_visibility, `0` warnings).
  - Secrets scan: **CLEAN**.
- **Note on branch base:** PR #78's branch was stacked onto Batch 2 (`5828b989`) by the merge train (`0dea4a0` -> `0055078`), so once Batch 2R lands at `5828b989`, `0055078` will fast-forward/rebase cleanly onto `main` for Batch 3.
