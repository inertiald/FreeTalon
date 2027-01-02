# SYS-MODULES-TEST-ISOLATION — Restore `sys.modules` in Remaining Script-Loader Tests

- **Status:** `READY_FOR_REVIEW`
- **PR:** https://github.com/inertiald/FreeTalon/pull/91
- **Branch:** `dev/ledger-sys-modules-test-isolation-2027-01-02` (branched off `main` `21fb33a5`, tip `e027e498`)
- **Classification:** `FAST_PATH_ISOLATED` (test-only; zero production files touched; zero file overlap with open PRs `#86`–`#90`)
- **Updated:** 2027-01-02 02:04 PT

## Summary
Eliminates all **4 remaining `uncleaned_sys_modules` (`high` severity)** coupling hazards across `tests/` flagged by `scripts/fast_path_classifier.py --audit-coupling` (landed on `main` in PR #84). Paired with PR #89's `test_ci_shard_isolation.py` fix, this burns repo-wide `uncleaned_sys_modules` hazards in `tests/` down to **0** and prevents `--fail-on-leak` failures once PR #89's `sys.modules` shard isolation runs in clean-room gates.

## Touched Files
1. `tests/test_ci_workflow_sharding.py` (`099c62d3`): restore `sys.modules[spec.name]` in `try/finally` inside `_load_shard_module()`.
2. `tests/test_completion_gates.py` (`a5da078a`): restore `sys.modules[name]` in `try/finally` inside `_load_script()` (`survival_proof_gate`, `clean_install_gate`).
3. `tests/test_fleet_llama_cpp_build.py` (`e9e10de7`): extract `_load_build_module()` with `try/finally` restoration of `sys.modules["build_fleet_llama_cpp"]`.
4. `tests/test_suite_cost_audit.py` (`e027e498`): restore `sys.modules[spec.name]` in `try/finally` inside `_load_audit_module()` (`audit_test_suite_cost`).

## Scoped Verification (Local Standing Bar)
- `python3 -W error -m py_compile tests/test_ci_workflow_sharding.py tests/test_completion_gates.py tests/test_fleet_llama_cpp_build.py tests/test_suite_cost_audit.py`: **PASS**.
- `python3 scripts/fast_path_classifier.py --audit-coupling --audit-changed-only --fail-on-hazards --enforce-fast-path --files ...`: **`VERDICT: FAST_PATH_ISOLATED`**, **`COUPLING_HAZARDS: 0 (high=0, low=0)`** (down from 4 high-severity hazards).
- `python3 -W error -m unittest tests.test_ci_workflow_sharding tests.test_completion_gates tests.test_fleet_llama_cpp_build tests.test_suite_cost_audit`: **23/23 PASS x 5 consecutive runs** (`1.853s`–`1.986s` unittest time, `2.113s`–`2.267s` wall, `0` warnings, `0` errors).
- Runtime `sys.modules` zero-leak check after running all 23 tests: **PASS (`leaked=[]`)**.
- Secrets & loopback literal scan: **CLEAN (0 hits)**.
