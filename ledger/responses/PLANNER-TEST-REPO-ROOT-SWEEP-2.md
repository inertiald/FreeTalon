# PLANNER-TEST-REPO-ROOT-SWEEP-2 — Final Mocked `plan_task_intent` `repo_root` Isolation Sweep

- **Status:** `READY_FOR_REVIEW`
- **PR:** `#105` (`https://github.com/inertiald/FreeTalon/pull/105`)
- **Branch:** `dev/ledger-planner-test-repo-root-sweep-2-2027-01-02` (branched off `main` `8d0d1ea9`, tip `f38b999a54b3796982e91b1b4f469037d8d7a164`)
- **Date:** 2027-01-02 05:43 PT
- **Fast-Path Verdict:** `FAST_PATH_ISOLATED` (`COUPLING_HAZARDS: 0 (high=0, low=0)`)

## Summary
Completes the repo-wide mocked `plan_task_intent()` `repo_root` isolation sweep started in PR `#104` (`436.5s -> 0.65s`), eliminating redundant full-repository `build_repo_index(None)` AST scans across the remaining **4** mocked-LLM planner test suites (`7` un-isolated calls; **0** remaining across `tests/`):

- **Zero production files touched** (`4` test-only files).
- **Zero assertions changed, removed, or weakened; zero skips added; zero tolerances widened.**
- **Zero file overlap** with open PR `#104` (`test_localized_recovery.py`, `test_sweep_p3_run_stagnation.py`, `test_backlog_160.py`, `test_delta_caller.py`, `test_serving_window_176.py`).

## Measured Speedup (`python3 -W error -m unittest`, unmodified `main` `4738a690` vs. this branch)

| Suite | Tests | Before (unittest / wall) | After (unittest / wall) | Speedup |
|---|---:|---:|---:|---:|
| `tests.test_campaign_build10` | 10 | `63.793s` / `64.941s` | `15.153s` / `15.674s` | **4.2x** |
| `tests.test_campaign_build14` | 19 | `14.638s` / `15.160s` | `0.077s` / `0.573s` | **~190x** |
| `tests.test_intake32` | 21 | `23.532s` / `24.019s` | `0.016s` / `0.513s` | **~1,470x** |
| `tests.test_planner_schema_redesign` | 15 | `27.999s` / `28.520s` | `0.027s` / `0.517s` | **~1,037x** |
| **Combined 4 suites** | **65** | **`129.962s` (`132.640s` sum wall)** | **`14.867s`–`15.091s` (`15.366s`–`15.604s` wall)** | **~8.6x (~115s / ~1.9 min saved)** |

*(Note: the remaining `14.9s` in `test_campaign_build10` is `TestInitialAttemptsReachRunJsonl`, where `LoopRunner.run_plan()`'s internal replan call re-indexes `None` instead of forwarding `plan.metadata["repo_root"]`; intentionally left out of this test-only fast-path PR.)*

## Files Changed
1. `tests/test_campaign_build10.py` (`55ca7dd3`): `TemporaryDirectory` + `addCleanup` in `TestStuckPayloadIdentity.setUp`; passes `repo_root=self._repo_root` in `_drive()` and `test_same_code_same_payload_trips_stuck()`.
2. `tests/test_campaign_build14.py` (`7c412bae`): `with tempfile.TemporaryDirectory() as tmp:` around `plan_task_intent(..., repo_root=tmp)` in `test_planner_call_states_schema_mode()`.
3. `tests/test_intake32.py` (`aa68f6ae`): `with tempfile.TemporaryDirectory() as tmp:` around both `plan_task_intent(..., repo_root=tmp)` calls.
4. `tests/test_planner_schema_redesign.py` (`f38b999a`): `with tempfile.TemporaryDirectory() as tmp:` around both `plan_task_intent(..., repo_root=tmp)` calls in `test_planner_call_carries_the_fuse()`.

## Scoped Verification (Local Standing Bar)
- `python3 -W error -m py_compile tests/test_campaign_build10.py tests/test_campaign_build14.py tests/test_intake32.py tests/test_planner_schema_redesign.py`: **PASS (`rc=0`)**.
- `python3 -W error -m unittest tests.test_campaign_build10 tests.test_campaign_build14 tests.test_intake32 tests.test_planner_schema_redesign`: **`65/65 PASS x 5 consecutive runs`** (`14.867s`–`15.091s` unittest, `15.366s`–`15.604s` wall, `0` warnings, `0` errors).
- `python3 scripts/fast_path_classifier.py --audit-coupling --audit-changed-only --fail-on-hazards --enforce-fast-path --files tests/test_campaign_build10.py tests/test_campaign_build14.py tests/test_intake32.py tests/test_planner_schema_redesign.py`:
  - **`VERDICT: FAST_PATH_ISOLATED`**
  - **`COUPLING_HAZARDS: 0 (high=0, low=0)`**
- Secrets scan: **CLEAN (`0` hits)**; trailing newlines verified on all 4 files.
- Hosted GitHub Actions `Tests` CI is advisory only per house rules.
