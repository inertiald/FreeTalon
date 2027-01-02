# W5-ASSERT-HASATTR-RUN342 — Run-342 Verifier-Invalid `assert hasattr(` Fix (PR #102)

- **Status:** `READY_FOR_REVIEW`
- **PR:** https://github.com/inertiald/FreeTalon/pull/102
- **Branch:** `dev/ledger-w5-assert-hasattr-run342-2027-01-02`
- **Base `main`:** `096144ff177508cb559f4f966b005dc45f49dbba`
- **Head tip:** `a4cd46b28e7462dacaaaa31d9d75dd14a71b621d`
- **Source item:** `BOARD.md` §6 INTAKE (`2027-01-02`, `Run-342 mislabel — verifier-invalid by asserted-attribute invention escapes W5+W6`, diagnosis `stewbert/tracking/taskb-run342-diagnosis-2027-01-02.md`)
- **Landing class:** `BATCH_GATE_COUPLED` (normal landing bar per INTAKE; touches shared judging/measurement modules)

## Changes (3 files, zero overlap with PR #101)
1. `freetalon/orchestrator/measure.py` (`2f922bc4`):
   - Extends `verifier_invalid_kind(measurement, command=None)` and `measurement_verifier_invalid(measurement, command=None)` with an optional `command: str | None = None` parameter (100% backwards-compatible).
   - Adds narrow command-aware `_assert_hasattr_verifier_invalid(text, command)` requiring ALL three conditions:
     1. bare, messageless `AssertionError` line in `stderr_tail` (`(?:^|\n)AssertionError[ \t]*(?:\n|$)`),
     2. deepest traceback frame in `stderr_tail` is `"<string>"` (raised directly in inline `python -c`, never inside product or test files),
     3. `command` matches `\bassert\s+hasattr\s*\(`.
   - Returns kind `"asserted attribute (assert hasattr)"`.
   - Explicitly **not** a bare-`AssertionError` pattern alone, no `Handler` alias in product code, and `_partial_restored` seam exemption untouched.
2. `freetalon/orchestrator/contract_clauses.py` (`517730da`):
   - Adds `_node_command(node)` inside `clause_states()` (reads `node.inputs["command"|"cmd"]` with failing `criterion["command"]` fallback) and passes `command=_node_command(node)` to `measurement_verifier_invalid()` and `verifier_invalid_kind()`.
3. `tests/test_w5_assert_hasattr_run342.py` (`a4cd46b2`):
   - 11 replay + control unit tests verifying Run-342 C06 (`failed` -> `unverified` with reason naming `verifier command invalid as authored` + `assert hasattr`), criterion-command fallback, and strict negative controls (no-command bare `AssertionError`, non-`hasattr` bare `AssertionError`, product-code frame, test-file frame, messaged `AssertionError`, `tests_pass`, and passing measurement).

## Scoped Verification (Local Standing Bar)
- `python3 -W error -m py_compile freetalon/orchestrator/measure.py freetalon/orchestrator/contract_clauses.py tests/test_w5_assert_hasattr_run342.py`: **PASS (`rc=0`)**.
- `python3 -W error -m unittest tests.test_w5_verifier_invalid tests.test_w6_suite_harness_error tests.test_w5_assert_hasattr_run342`: **`28/28 PASS x 5 consecutive runs`** (`0.028s`–`0.031s`, `0` warnings, `0` errors).
- `python3 scripts/fast_path_classifier.py --audit-coupling --audit-changed-only --fail-on-hazards --files freetalon/orchestrator/measure.py freetalon/orchestrator/contract_clauses.py tests/test_w5_assert_hasattr_run342.py`: **`VERDICT: BATCH_GATE_COUPLED`**, **`COUPLING_HAZARDS: 0 (high=0, low=0)`**.
- Secrets scan: **CLEAN (`0` hits)**; trailing newlines verified on all 3 files.
