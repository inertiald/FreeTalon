# FAST-PATH-SYSPATH-URLOPEN — PR #111 Coupling Audit Upgrade

- **Status:** `READY_FOR_REVIEW` (ASK-4 Fast-Path Candidate)
- **PR:** https://github.com/inertiald/FreeTalon/pull/111
- **Branch:** `dev/ledger-fast-path-syspath-urlopen-2027-01-02`
- **Tip SHA:** `48bce6925686f9af7300259b44cfb0716fbe0fce`
- **Base `main`:** `13f9a720c1e670bcb21e0d3c9cfa6b9d791f435b`
- **Disjointness:** Touches only `scripts/fast_path_classifier.py` (`+155/-12`) and `tests/test_fast_path_classifier.py` (`+72/-0`). Zero overlap with open accepted PRs `#109` (`ops_cli.py`, `test_fleet_ops_cli.py`) and `#110` (`test_ci_shard_isolation.py`).

## Summary
Adds two high-severity static AST detectors to `scripts/fast_path_classifier.py` (`_TestCouplingVisitor`):
1. `uncleaned_sys_path` (`severity="high"`): flags function-scoped `sys.path.{insert,append,extend,pop,remove,clear,reverse,sort}(...)`, `sys.path[...] = ...`, and `del sys.path[...]` without `mock.patch.object(sys, "path", ...)`, `mock.patch("sys.path", ...)`, `try...finally`, `addCleanup`, `monkeypatch`, or `tearDown`/`tearDownClass`. Module-level `sys.path.insert(0, REPO_ROOT)` bootstrap lines remain allowed (zero false positives).
2. `unbounded_urlopen` (`severity="high"`): flags `urllib.request.urlopen(...)`, `request.urlopen(...)`, and bare `urlopen(...)` missing an explicit non-`None` `timeout=` (or 3rd positional arg), while conservatively allowing dynamic `**kwargs` wrappers. Verified zero false positives across 23 sampled repo test files while catching real latent hang hazard `tests/test_api.py:L32`.

## Scoped Verification (Local Standing Bar)
- `python3 -W error -m py_compile scripts/fast_path_classifier.py tests/test_fast_path_classifier.py`: **PASS** (`rc=0`).
- `python3 -W error -m unittest tests.test_fast_path_classifier`: **`18/18 PASS x 5 consecutive runs`** (`0.085s`–`0.094s` unittest, `0.250s`–`0.264s` wall, `0` warnings, `0` errors) + post-newline re-verify PASS (`0.125s`).
- `python3 scripts/fast_path_classifier.py --audit-coupling --audit-changed-only --fail-on-hazards --enforce-fast-path --files scripts/fast_path_classifier.py tests/test_fast_path_classifier.py`:
  - **`VERDICT: FAST_PATH_ISOLATED`**
  - **`SCOPED_CMD: python3 -W error -m unittest tests.test_fast_path_classifier`**
  - **`COUPLING_HAZARDS: 0 (high=0, low=0)`**
- Assert count: `48 -> 54` executable AST `assert*` calls (zero existing assertions removed or weakened).
- Secrets & loopback-literal scan: **CLEAN (`0` hits)**; trailing newlines preserved on both files.
- Hosted GitHub Actions `Tests` CI is advisory only per house rules.
