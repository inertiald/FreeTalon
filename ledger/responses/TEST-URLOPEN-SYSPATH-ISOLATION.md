# TEST-URLOPEN-SYSPATH-ISOLATION — Bounded `urlopen`, Closed `HTTPError` Sockets & Scoped `sys.path`

- **PR:** `#112` (`https://github.com/inertiald/FreeTalon/pull/112`)
- **Branch:** `dev/ledger-test-urlopen-syspath-isolation-2027-01-02`
- **Base:** `main` (`13f9a720c1e670bcb21e0d3c9cfa6b9d791f435b`)
- **Tip:** `210aa1a4b8d24da3aed875a951a785c238035295`
- **Class:** `FAST_PATH_ISOLATED` (test-only, zero production files, zero file overlap with open PRs `#109`, `#110`, `#111`)

## Changes (`2` test-only files, `+33/-12`, `83/83` executable AST `assert*` calls unchanged)
1. **`tests/test_api.py`** (`+31/-8`, `41 -> 41` executable AST `assert*` calls, trailing newline `True -> True`):
   - Adds `timeout: float = 3.0` to `_post()` (matching `_get()`) and passes `timeout=timeout` to `urllib.request.urlopen(req, timeout=timeout)`, clearing the repo's only remaining `unbounded_urlopen` (`high`) hang hazard surfaced by PR `#111`.
   - Closes all 6 `urllib.error.HTTPError` response sockets (`try: self.assertEqual(cm.exception.code, ...) finally: cm.exception.close()`).
2. **`tests/test_tool_scaffolder.py`** (`+2/-4`, `42 -> 42` executable AST `assert*` calls, trailing newline `True -> True`):
   - Replaces the unguarded `sys.path.insert(0, ...)` + `try/finally: sys.path.pop(0)` in `test_quarantine_dir_not_on_sys_path_assertion` with `with mock.patch.object(sys, "path", [str(self.base_dir.resolve()), *sys.path]):`, clearing the repo's only function-scoped `sys.path` mutation in `tests/`.

## Scoped Verification (Local Standing Bar)
- `python3 -W error -m py_compile tests/test_api.py tests/test_tool_scaffolder.py`: **PASS** (`rc=0`).
- `python3 -W error -m unittest tests.test_api tests.test_tool_scaffolder`: **`46/46 PASS x 3 consecutive runs`** (`10.711s`–`10.755s` unittest, `11.161s`–`11.227s` wall, `0` warnings, `0` errors).
- `python3 scripts/fast_path_classifier.py --audit-coupling --audit-changed-only --fail-on-hazards --enforce-fast-path --files tests/test_api.py tests/test_tool_scaffolder.py`: **`VERDICT: FAST_PATH_ISOLATED`**, **`COUPLING_HAZARDS: 0 (high=0, low=0)`**.
- Secrets scan: **CLEAN (`0` hits)**; trailing newlines preserved on both files.
- Hosted GitHub Actions `Tests` CI is advisory only per house rules.
