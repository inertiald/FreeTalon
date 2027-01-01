# Self-Pulled Board Gap: QUEUE P Confirmation-Lane Thermal Guard (PR #33)
- **Status:** READY_FOR_REVIEW
- **PR:** https://github.com/inertiald/FreeTalon/pull/33
- **Branch:** `dev/ledger-lane-thermal-guard-2027-01-01` (off `main` `c709d6d`)
- **Board Reference:** `ledger/BOARD.md` §6 INTAKE (`2026-12-29` — *QUEUE P thermal-guard remainder*: `8abf` peaked 92 °C package over the 2h pricing run; roster-as-data with thermal pre-check + pause/shed on the standing thermal protocol).

## Scope (100% Disjoint from PRs #25–#32)
- `freetalon/screening/lane_thermal_guard.py`:
  - Data-driven `1-fast + N-background` lane roster (`LaneNodeSpec`, `LaneRoster`, `parse_lane_roster`, `load_lane_roster`) with per-node `LaneThermalPolicy` overrides.
  - Pre-check placement selector (`select_lane_nodes`, `readings_from_telemetry`) refusing disabled, draining, missing-temp, stale-telemetry (`> telemetry_max_age_s`), and over-preflight (`>= preflight_max_c`, default 70 °C) nodes, sorting feasible nodes coolest-first.
  - In-flight per-node thermal state machine (`LaneThermalGuard`, `LaneThermalAction`): `PAUSE` at `>= 85 °C`, hysteresis `RESUME` below `78 °C`, voluntary `SHED` on sustained `>= 90 °C` for 3 samples, and `SENSOR_LOSS` after 3 blind/stale reads, plus `run_record_fragment()`.
  - Runnable CLI (`python3 -m freetalon.screening.lane_thermal_guard --roster ... --telemetry ... --format json|markdown`, exit `0`/`1`).
- `tests/test_lane_thermal_guard.py`:
  - 5 hermetic stdlib `unittest` cases.

## Verification
- `python3 -m unittest tests.test_lane_thermal_guard -v`: **5/5 PASS** (`0.004s`).
- Hosted GitHub Actions `Tests` CI is advisory; ready for Stewbert's local standing bar / fleet gate.
