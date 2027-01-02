# PLANNER-TEST-REPO-ROOT-SPEED — Mocked `plan_task_intent` Suite Speedup (PR #104)

- **Status:** `READY_FOR_REVIEW` (`ASK-4` Fast-Path Candidate — Test-Only)
- **Date:** 2027-01-02 05:27 PT
- **PR:** https://github.com/inertiald/FreeTalon/pull/104
- **Branch:** `dev/ledger-planner-test-repo-root-speed-2027-01-02`
- **Base `main`:** `e9c11e205fe25c6c78ffaf78fb298ca1ca45e664`
- **Head SHA:** `2f8b13013e95500c5a7c4026f0566635846180bd`

## Root Cause (`docs/test-suite-cost-audit.md` — `INTEGRATION_IN_UNIT_CLOTHES`)
Following up on the Response #91 side observation (and Stewbert's confirmation in Response #91) that `tests.test_localized_recovery` alone burned `105.9s`–`174s`:

Every mocked-LLM `plan_task_intent(...)` call without an explicit `repo_root` argument runs `build_repo_index(None)` on the entire FreeTalon repository (walking and `ast.parse`-ing ~200+ Python modules per call), even when the test only exercises mocked `call_llm` oscillation/stagnation/recovery/serving-window logic with dummy goals.

## Changes (5 test-only files, zero production files, zero assertion changes)
1. `tests/test_localized_recovery.py` (`2d050f82`): `tempfile.TemporaryDirectory()` + `addCleanup` in `TestPlannerWiring.setUp` and `TestRunScopedLedger.setUp`; passes `repo_root=self._repo_root` to all 9 `plan_task_intent()` calls.
2. `tests/test_sweep_p3_run_stagnation.py` (`154781da`): `tempfile.TemporaryDirectory()` + `addCleanup` in `TestCrossCallOscillation.setUp`; passes `repo_root=self._repo_root` to all 4 `plan_task_intent()` calls.
3. `tests/test_backlog_160.py` (`015942e5`): `tempfile.TemporaryDirectory()` + `addCleanup` in `TestOscillationDetection160.setUp`; passes `repo_root=self._repo_root` to both `plan_task_intent()` calls.
4. `tests/test_delta_caller.py` (`5501a3bc`): `tempfile.TemporaryDirectory()` + `addCleanup` in `_DeltaCase.setUp`; passes `repo_root=self._repo_root` to `plan_task_intent()` in `TestDeltaOscillation`.
5. `tests/test_serving_window_176.py` (`2f8b1301`): `with tempfile.TemporaryDirectory() as tmp:` around `plan_task_intent(self.intent, settings=self.settings, repo_root=tmp)`.

## Measured Before vs. After (`python3 -W error -m unittest`, base `e9c11e20`)
| Suite | Tests | Before (unittest / wall) | After (unittest / wall) | Speedup |
|---|---:|---:|---:|---:|
| `tests.test_localized_recovery` | 34 | `203.291s` / `205.09s` | `0.070s` / `0.584s` | **~2,900x** |
| `tests.test_sweep_p3_run_stagnation` | 4 | `71.847s` / `72.35s` | `0.028s` / `0.533s` | **~2,565x** |
| `tests.test_backlog_160` | 23 | `54.338s` / `54.86s` | `0.032s` / `0.546s` | **~1,698x** |
| `tests.test_delta_caller` | 9 | `32.039s` / `32.56s` | `0.027s` / `0.531s` | **~1,186x** |
| `tests.test_serving_window_176` | 4 | `71.123s` / `71.65s` | `0.010s` / `0.502s` | **~7,112x** |
| **Combined 5 suites** | **74** | **`432.638s` (`436.52s` sum wall)** | **`0.155s`–`0.162s` (`0.642s`–`0.664s` wall)** | **~2,700x (~7.2 min saved)** |

## Scoped Verification (Local Standing Bar)
- `python3 -W error -m py_compile` on all 5 files: **PASS** (`rc=0`).
- `python3 -W error -m unittest tests.test_localized_recovery tests.test_sweep_p3_run_stagnation tests.test_backlog_160 tests.test_delta_caller tests.test_serving_window_176`: **`74/74 PASS x 5 consecutive runs`** (`0.155s`–`0.162s` unittest, `0.642s`–`0.664s` wall, `0` warnings, `0` errors).
- `python3 scripts/fast_path_classifier.py --audit-coupling --audit-changed-only --fail-on-hazards --enforce-fast-path --files ...`:
  - **`VERDICT: FAST_PATH_ISOLATED`**
  - **`COUPLING_HAZARDS: 0 (high=0, low=0)`**
- Secrets scan: **CLEAN (`0` hits)**; trailing newlines verified on all 5 files.
- Disjointness: zero file overlap with open PR `#103` (`ops_cli.py`, `test_fleet_ops_cli.py`) or in-flight Batch 10 (`measure.py`, `contract_clauses.py`).
