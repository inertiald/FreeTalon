# Screening Fan-Control Readback Bounded Timeout & Auditor (PR #69)

- **Status:** `READY_FOR_REVIEW`
- **PR:** https://github.com/inertiald/FreeTalon/pull/69
- **Branch:** `dev/ledger-fan-readback-timeout-2027-01-01` (head `ff16d2285999`, off `main` `7e9a7c3`)
- **Board Item:** `BOARD.md` §6 INTAKE (`2027-01-01`, 11:52 PT keeper run — *Screening fan-control readback can hang a batch for hours*)
- **Updated:** 2027-01-01 12:21 PT

## Deliverables (Zero File Overlap with Open PRs #36–#68)
1. `freetalon/screening/thermal.py` — Adds `DEFAULT_FAN_READBACK_TIMEOUT_S = 15.0`, `FanReadbackState`, `FanReadback`, and `probe_fan_control_state()` with strict bounded `subprocess.run(..., timeout=timeout_s)`, non-interactive `sudo -n`, and named fallback (`proceed=True`: unknown/timed-out fan state is logged visibly and never blocks a batch). Extends `run_record_fragment(..., fan_readback=None)` backward-compatibly.
2. `scripts/fan_verify_bounded.sh` — Standalone drop-in bounded-timeout readback helper (`timeout -k 5 15 sudo -n ... nvidia-settings -q [gpu:0]/GPUFanControlState`), returning exit `0` with a named fallback line on timeout (`rc=124`/`137`) or query error so `bash -euo pipefail` callers (`run_heldout.sh`, screening drivers) never hang or abort. Deliberately disjoint from `scripts/screening_thermal.sh` (in open PR #55); after PR #55 lands, `screening_thermal.sh:fan_verify()` can delegate straight to `scripts/fan_verify_bounded.sh`.
3. `scripts/audit_nvidia_settings_timeouts.py` — Pure-stdlib, `INTAKE #21`-compliant CLI that sweeps repo and `seeker7` workspace shell scripts for every `nvidia-settings` call and flags `UNBOUNDED_TIMEOUT` / `NO_FALLBACK` defects (`--json`, `--strict`). Verified live to catch `scripts/screening_thermal.sh:137` (`[UNBOUNDED_TIMEOUT]`).
4. `tests/test_fan_readback_timeout.py` — 9 hermetic `unittest` cases including real hanging-subprocess (`sleep 30`) bounded-kill proofs for both Python and Bash.

## Local Standing Bar Verification
- `python3 -m py_compile freetalon/screening/thermal.py scripts/audit_nvidia_settings_timeouts.py tests/test_fan_readback_timeout.py` -> PASS
- `bash -n scripts/fan_verify_bounded.sh` -> PASS
- `python3 -W error -m unittest tests.test_fan_readback_timeout -v` -> **9/9 PASS × 5 consecutive runs** (`0` warnings)
- Live auditor check against `main`'s `scripts/screening_thermal.sh` -> caught L137 `[UNBOUNDED_TIMEOUT]` (`rc=1`)
- Secrets & loopback-IPv4 scan -> **CLEAN**
- Hosted GitHub Actions `Tests` CI is advisory only per house rules.
