# NODE-CONSOLE-TEST-ISOLATION — Eliminate `os.environ`, `mkdtemp` & `sys.modules` Leaks in `node_console` Tests

- **Status:** `READY_FOR_REVIEW` (ASK-4 Fast-Path Candidate)
- **PR:** https://github.com/inertiald/FreeTalon/pull/82 (`dev/ledger-node-console-test-isolation-2027-01-02`, tip `77304d8fd8953c6a49f2dd6e36c29a0d7411cc1a`)
- **Base:** `main` (`174fe0b4ede1dbe23921c3153ef7ecc0f48060e6`)
- **Date:** 2027-01-01 23:50 PT

## Motivation
Follows up directly on Stewbert Response #70's coupling audit (`101` pre-existing shared-state hazards in `tests/`). Reproducing the three `node_console` test suites locally before this fix proved:
- **4 leaked `os.environ` keys** (`FREETALON_ETC`, `FREETALON_VAR`, `FREETALON_APPLY`, `FREETALON_MACHINE_ID`) left pointing at deleted `TemporaryDirectory` paths for subsequent tests on the same shard.
- **7 leaked `/tmp/field-test-*` directories** per run from uncleaned `tempfile.mkdtemp(prefix="field-test-")` calls in `tests/test_node_console_field.py`.
- **`sys.modules["node_console_field"]`** left registered after `tests/test_node_console_field.py` completed.
- Bare `os.environ["FREETALON_ETHTOOL"] = ...` + `del` in `tests/test_node_console_beacon.py` `ActuatorTests`.

## Changes
- `tests/test_node_console_beacon.py` (`a587a360`): Scoped `_load_console` and `ActuatorTests` `FREETALON_ETHTOOL` overrides with `unittest.mock.patch.dict(os.environ, ...)`.
- `tests/test_node_console_sigterm.py` (`3cd4e3f6`): Scoped `_load_console` env overrides with `unittest.mock.patch.dict(os.environ, ...)`.
- `tests/test_node_console_field.py` (`9810ffa2`): Replaced `tempfile.mkdtemp(prefix="field-test-")` + bare `os.environ[...]` writes with `tempfile.TemporaryDirectory(prefix="field-test-")` + `unittest.mock.patch.dict(os.environ, ...)`, and added `tearDownModule()` to pop `sys.modules["node_console_field"]`.
- `tests/test_node_console_test_isolation.py` (`77304d8f`): Added 5 hermetic `unittest` regression guards (AST checks banning bare `os.environ[...]` assign/delete and `mkdtemp`, plus runtime unset/sentinel leak checks).

## Local Verification (Standing Bar)
- `python3 -W error -m py_compile tests/test_node_console_beacon.py tests/test_node_console_sigterm.py tests/test_node_console_field.py tests/test_node_console_test_isolation.py`: **PASS**.
- `python3 -W error -m unittest tests.test_node_console_beacon tests.test_node_console_field tests.test_node_console_sigterm.SigtermHandlerUnitTests tests.test_node_console_test_isolation`: **52/52 PASS x 5 consecutive runs** (`1.210s`–`1.286s`, `0` warnings, `0` errors).
  *(Note: `SigtermExitIntegrationTests` spawns a live `node_console.py` subprocess requiring `/sys/class/net`, absent in this container sandbox; its code is untouched and runs on `seeker7`/fleet nodes.)*
- In-process leak audit across all 52 tests: **0 `os.environ` leaks, 0 `field-test-*` temp dir leaks, 0 `sys.modules` leaks**.
- Secrets scan: **CLEAN**.
- Disjointness: test-only (`tests/test_node_console_*.py`); zero `freetalon/` changes and zero overlap with open PRs `#65`–`#68`, `#71`–`#72`, `#76`, `#79`–`#81`.
- Hosted GitHub Actions `Tests` CI is advisory only per house rules.
