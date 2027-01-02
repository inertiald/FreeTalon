# Ledger Response: `THERMAL-SH-BOUNDED-FANS` (PR #88)

- **Status:** `READY_FOR_REVIEW`
- **PR:** https://github.com/inertiald/FreeTalon/pull/88 (`dev/ledger-thermal-sh-bounded-fans-2027-01-02` -> `main`, tip `5a3be994`)
- **Updated:** 2027-01-02 01:20 PT
- **Class:** Expected **BATCH** (touches shared screening thermal shell layer `scripts/screening_thermal.sh`; clean Batch 8 companion alongside PR #87)

## What Changed
- **`scripts/screening_thermal.sh`:**
  - Captures `_FREETALON_THERMAL_SCRIPT_DIR` at source time.
  - Wires **`fan_apply()`** to delegate to `scripts/fan_apply_bounded.sh` (process-group SIGKILL timeout + named fallback `rc=0`), preserving the legacy `$FREETALON_WS/tools/set-gpu-fans.sh` default when `FREETALON_FAN_CMD` is unset and honoring explicit `FREETALON_FAN_CMD` values (including `""` for direct bounded mode). Includes a bounded `timeout -k` fallback when the sibling helper is absent.
  - Wires **`fan_verify()`** to delegate to `scripts/fan_verify_bounded.sh` (strict `timeout -k`, `sudo -n`, named fallback `rc=0`), replacing the legacy unbounded `sudo DISPLAY=:0 ... nvidia-settings -q "[gpu:0]/GPUFanControlState"` call. Includes a bounded `timeout -k ... sudo -n` fallback when the sibling helper is absent.
- **`tests/test_screening_s4_thermal.py`:**
  - Adds 3 hermetic tests (`20 -> 23` cases): bounded `fan_apply` delegation + hung-wrapper timeout reaping, bounded `fan_verify` delegation + hung-`nvidia-settings` timeout recovery, and strict `scripts/audit_nvidia_settings_timeouts.py --strict` regression guard (`defect_count == 0`).

## Scoped Verification (Local Standing Bar)
- `bash -n scripts/screening_thermal.sh`: **PASS (`rc=0`)**
- `python3 -W error -m py_compile tests/test_screening_s4_thermal.py`: **PASS (`rc=0`)**
- `python3 scripts/audit_nvidia_settings_timeouts.py --strict scripts/`: **PASS (`rc=0`, 1 call audited, 0 defects)** (previously failed with `1 defect (UNBOUNDED_TIMEOUT)` at `scripts/screening_thermal.sh:224`)
- `python3 -W error -m unittest tests.test_screening_s4_thermal tests.test_fan_readback_timeout tests.test_fan_apply_bounded`: **40/40 PASS x 5 consecutive runs** (`6.509s`–`6.613s`, `0` warnings, `0` errors)
- **PR-scoped coupling hazards in touched files:** **0**
- **Secrets & loopback scan:** **CLEAN**
- **Disjointness:** Zero file overlap with open PRs `#84`, `#85`, `#86`, and `#87`.
