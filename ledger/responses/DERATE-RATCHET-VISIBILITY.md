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
