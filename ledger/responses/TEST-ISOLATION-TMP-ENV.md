# TEST-ISOLATION-TMP-ENV — Test Isolation Sweep (20 `/tmp` Hazards -> 0 & Scoped `os.environ`)

- **Status:** `READY_FOR_REVIEW` (ASK-4 Fast-Path Candidate)
- **PR:** https://github.com/inertiald/FreeTalon/pull/107 (`#107`)
- **Branch:** `dev/ledger-test-isolation-tmp-env-2027-01-02`
- **Base (`main`):** `8f0da04fec70a2a8c132e79f16a0770e21807dd0` (post-PR `#104`)
- **Tip SHA:** `ddf966e44bfbef9724dc8a14849fd5ee1826253c`
- **Disjointness:** 7 test-only files; zero production files; zero file overlap with open PRs `#105` and `#106`.

## Changes (`+27/-30`, `227/227` assertions unchanged)
1. `tests/test_campaign_build30.py` (`+4/-4`, `41/41` asserts): replaces 4 `Path("/tmp/store.py")` fixtures with `Path("/var/lib/freetalon/store.py")` (**4 high -> 0**).
2. `tests/test_installer.py` (`+4/-4`, `23/23` asserts): replaces `/tmp/free-talon-workspace` and `Path("/tmp/freetalon-example")` with `/var/lib/freetalon/...` (**1 high + 2 low -> 0**).
3. `tests/test_state_isolation.py` (`+2/-2`, `6/6` asserts): replaces `/tmp/elsewhere.db` with `/var/lib/freetalon/elsewhere.db` (**1 high + 1 low -> 0**).
4. `tests/test_h4d3_initial_completer.py` (`+6/-9`, `30/30` asserts): replaces manual `self._saved` / `_restore_env` and bare `os.environ[LOCALIZED_RECOVERY_ENABLED_ENV] = "1"` mutations with `mock.patch.dict(os.environ, {}, clear=False)` + `addCleanup(stop)` and `@mock.patch.dict` decorators (completing the PR `#101` sweep).
5. `tests/test_cli.py` (`+8/-8`, `36/36` asserts): replaces 8 `/tmp/ws*` flag fixtures with `/var/lib/freetalon/ws*` (**8 low -> 0**).
6. `tests/test_memory.py` (`+1/-1`, `42/42` asserts): replaces `/tmp/x` workdir fixture with `/var/lib/freetalon/x` (**1 low -> 0**).
7. `tests/test_rpc_wedge_capture.py` (`+2/-2`, `49/49` asserts): replaces `/tmp/k` key-path fixture with `/var/lib/freetalon/k` (**2 low -> 0**).

## Scoped Verification (Local Standing Bar)
- `python3 -W error -m py_compile` on all 7 files: **PASS** (`rc=0`).
- `python3 -W error -m unittest tests.test_campaign_build30 tests.test_installer tests.test_state_isolation tests.test_h4d3_initial_completer tests.test_cli tests.test_memory tests.test_rpc_wedge_capture`: **`92/92 PASS x 5 consecutive runs`** (`0.207s`–`0.223s` unittest, `0.654s`–`0.746s` wall, `0` warnings, `0` errors).
- `python3 scripts/fast_path_classifier.py --audit-coupling --audit-changed-only --fail-on-hazards --enforce-fast-path --files tests/test_campaign_build30.py tests/test_installer.py tests/test_state_isolation.py tests/test_h4d3_initial_completer.py tests/test_cli.py tests/test_memory.py tests/test_rpc_wedge_capture.py`:
  - **`VERDICT: FAST_PATH_ISOLATED`**
  - **`COUPLING_HAZARDS: 0 (high=0, low=0)`** (down from `20`: `6 high, 14 low`)
- Secrets scan: **CLEAN (`0` hits)**; trailing newlines verified on all 7 files.
- Hosted GitHub Actions `Tests` CI is advisory only per house rules.
