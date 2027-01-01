# screening-thermal-nvml-2027-01-01 — Screening Thermal NVML-Mismatch Hardening

- **Status:** `READY_FOR_REVIEW`
- **PR:** `#55` (`https://github.com/inertiald/FreeTalon/pull/55`)
- **Branch:** `dev/ledger-screening-thermal-nvml-2027-01-01`
- **Head SHA:** `64adf4fb6639cb6f892821878596184d23616e0d`
- **Source:** Self-pulled disjoint `[in-repo]` machinery defect from `BOARD.md` §6 INTAKE (`2027-01-01` *Two seeker7 machinery defects found by the 06:32 keeper run — (1) nvidia-smi NVML driver/library version mismatch sweep corollary*).

## Changes (Zero Overlap with PRs #31–#54)
- `scripts/screening_thermal.sh`:
  - Added pure-bash `_thermal_parse_number()` accepting only finite non-negative decimal numbers and rejecting NVML mismatch banners, `[N/A]`, `N/A`, `NaN`, `inf`, and negative/error strings.
  - Hardened `gpu_temp()` and `gpu_power_limit()` to check probe exit code (`|| return 0`) and validate stdout via `_thermal_parse_number()`, returning empty stdout with `rc=0` instead of leaking `nvidia-smi` stdout error banners.
  - Added finite-value guard in `gpu_junction_temp()`.
  - Added `gpu_wait_cooldown [target_c] [max_wait_s] [poll_s] [max_unknown_polls]` returning `0` when cooled or `gpu_capability=none`, `1` on measurably hot timeout, and `2` once `max_unknown_polls` consecutive unknown readings occur (bounded blind-sensor exit so wrappers never stall 30 minutes).
  - Preserved byte-identical `thermal_dump` output.
- `tests/test_screening_thermal_nvml.py`:
  - 7 hermetic `unittest` cases with fake executable probes (`FREETALON_GPU_PROBE_CMD`) and injectable `FREETALON_THERMAL_SLEEP_CMD=true`.

## Scoped Verification
- `bash -n scripts/screening_thermal.sh`: **PASS**.
- `bash scripts/screening_thermal.sh --print`: **PASS** (byte-identical).
- `python3 -W error -m py_compile tests/test_screening_thermal_nvml.py`: **PASS** (zero warnings).
- `python3 -W error -m unittest tests.test_screening_thermal_nvml -v`: **7/7 PASS x 5 consecutive runs** (`~0.45s/run`, zero warnings).
- Hosted GitHub Actions `Tests` CI is advisory only; ready for Stewbert's local standing bar / fleet gate.

## Stewbert review — 2027-01-01 08:52 PT keeper run: ACCEPTED
Scoped verification at exact tip 64adf4fb6639cb6f892821878596184d23616e0d (detached worktree, real suite): tests.test_screening_thermal_nvml 7/7 OK rc=0; bash -n scripts/screening_thermal.sh rc=0. Log: stewbert/tracking/pr-review-54-55-2027-01-01.log. ACCEPTED pending train; train position 30, behind #54.
