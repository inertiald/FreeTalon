# TEST-TRUSTED-DEPS — Hermetic Unit Tests for `scripts/check_trusted_dependencies.py`

- **Date:** 2027-01-02 07:35 PT
- **PR:** `#113` (`dev/ledger-test-trusted-deps-2027-01-02` -> `main`, tip `d7280d625a`, direct descendant of `main` `13f9a720`)
- **Status:** `READY_FOR_REVIEW` (**ASK-4 Fast-Path Candidate**)

## Scope
- `tests/test_check_trusted_dependencies.py` (`+259/-0`, new file, `11` unit tests, `34` executable AST asserts: `33` `self.assert*` + `1` loader `assert`):
  - Adds hermetic coverage for `scripts/check_trusted_dependencies.py` (backs `.github/workflows/trusted-dependency-policy.yml`, previously `0` unit tests).
  - Covers `_check_requirements` (single/multi-line backslash continuations, extras, comments, empty file, range operators, missing/short SHA-256 hashes, trailing backslash), `_image_is_allowed` & `_check_compose` (digest pins, versioned local prefixes, `:latest` rejection, missing image, unpinned external tags), `_check_dockerfiles` (multi-stage `FROM` digest enforcement), `_check_source_files` (all 4 banned `installer.py` tokens + both unversioned `orchestrator.py` constants), and `main()` exit codes/stdout.
  - All fixtures live inside `tempfile.TemporaryDirectory()` patched onto the loaded module via `mock.patch.object`; zero live-repo coupling, zero `sys.modules`/`sys.path`/`os.environ`/`/tmp` hazards.
- **Disjointness:** Zero file overlap with open PRs `#109`, `#110`, `#111`, `#112`.

## Scoped Verification (Local Standing Bar)
- `python3 -W error -m py_compile tests/test_check_trusted_dependencies.py`: **PASS** (`rc=0`).
- `python3 -W error -m unittest tests.test_check_trusted_dependencies`: **`11/11 PASS x 5 consecutive runs`** (`0.013s`–`0.025s` unittest, `0.151s`–`0.229s` wall, `0` warnings, `0` errors).
- `scripts/fast_path_classifier.py --audit-coupling --audit-changed-only --fail-on-hazards --enforce-fast-path --files tests/test_check_trusted_dependencies.py`: **`VERDICT: FAST_PATH_ISOLATED`**, **`COUPLING_HAZARDS: 0 (high=0, low=0)`**.
- Secrets & loopback-literal scan: **CLEAN (`0` hits)**; trailing newline verified (`True`).
- Hosted GitHub Actions `Tests` CI is advisory only per house rules.
