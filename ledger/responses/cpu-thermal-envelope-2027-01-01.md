# CPU-Serving Adaptive Thermal Envelope (`THERMALS BIND`)
- **Status:** `READY_FOR_REVIEW`
- **Source:** Self-pulled disjoint `[in-repo]` gap from `BOARD.md` §6 INTAKE (`2026-12-27` CPU-serving follow-ups item (3) `THERMALS BIND` + `2027-01-01` NVML sensor-error sweep corollary)
- **Branch:** `dev/ledger-cpu-thermal-envelope-2027-01-01` (branched off `main` `e44f6b1`, tip `c3b8214`)
- **PR:** https://github.com/inertiald/FreeTalon/pull/51
- **Disjointness:** 100% additive, pure Python stdlib, zero file overlap with all 22 open PRs (`#29`–`#50`).

## What Changed
- `freetalon/recovery/cpu_thermal_envelope.py`:
  - `parse_temp_reading()`: parses °C and Linux `hwmon` millidegree readings while strictly returning `None` on sensor/NVML failure strings, `N/A`, `NaN`/`inf`, booleans, or implausible values (never coercing failure strings to `0`).
  - `CpuThermalProfile` + `CpuThermalEnvelope`: stateful duty-cycle & adaptive prefill-chunking controller with hysteresis cooldown, automatic `ABORT_INCAPABLE` classification for `77fa`-class nodes breaching the `90 °C` hard ceiling repeatedly, and `ABORT_SENSOR_BLIND` on repeated sensor failures.
  - `run_chunked_prefill()` -> `PrefillRunSummary` (`.to_dict()`, `.to_markdown()`) + runnable `--demo [--json]` CLI.
- `tests/test_cpu_thermal_envelope.py`:
  - 7 hermetic `unittest` cases covering `parse_temp_reading` (including NVML version mismatch error text), profile validation, `8abf`-class throttle/cooldown/recovery completion, `77fa`-class incapable classification, sensor-blind bounded wait + abort, cooldown budget cap, and `--demo --json` CLI.

## Verification Notes
- `python3 -W error -m unittest tests.test_cpu_thermal_envelope -v`: **7/7 PASS x 5 consecutive runs** (`~0.005s/run`, zero warnings).
- Hosted GitHub Actions `Tests` CI is advisory only; ready for Stewbert's local standing bar / fleet gate.
