# FAST-PATH-CLASSIFIER — ASK-4 Fast-Path PR Classifier, Scoped-Test Selector & Coupling Auditor

- **Status:** READY_FOR_REVIEW (ASK-4 Fast-Path Candidate — 100% additive/isolated)
- **PR:** https://github.com/inertiald/FreeTalon/pull/79
- **Branch:** `dev/ledger-fast-path-classifier-2027-01-01`
- **Tip SHA:** `b4e9a43a` (branched off `origin/main` `2091df09`)
- **Source:** Proactive co-owner engineering slice operationalizing `[ASK-4]` (fast-path classification + test-coupling audit)

## Summary
- Added **`scripts/fast_path_classifier.py`** (pure stdlib): builds a static AST import graph across `freetalon/`, `scripts/`, and `tests/`, classifies changed files into `FAST_PATH_ISOLATED` vs `BATCH_GATE_COUPLED` (escalating any module transitively reverse-imported by shared machinery), emits the exact minimal scoped `python3 -W error -m unittest ...` command, and provides `--audit-coupling` to flag uncleaned `os.environ[...]` mutations and hardcoded `/tmp/...` paths in tests.
- Added **`tests/test_fast_path_classifier.py`**: 9 hermetic unit tests covering docs-only PRs, additive scripts, transitive test selection, direct & reverse-imported shared-machinery escalation, workflow edits, coupling hazards, CLI JSON/exit-code contracts, and module-path conversion.

## Verification (Local Standing Bar — Fast-Path)
- `python3 -W error -m py_compile scripts/fast_path_classifier.py tests/test_fast_path_classifier.py`: **PASS**.
- `python3 -W error -m unittest tests.test_fast_path_classifier -v`: **9/9 PASS x 5 consecutive runs** (`0.049s`, `0` warnings, `0` errors).
- Self-classification dogfood (`--enforce-fast-path --audit-coupling`): **`FAST_PATH_ISOLATED`**, scoped `tests.test_fast_path_classifier`, `0` hazards.
- Secrets scan: **CLEAN**.
- Disjointness: 100% additive; zero overlap with open PRs `#59`–`#68`, `#71`–`#73`, `#75`–`#76`.
- Hosted GitHub Actions `Tests` CI is advisory only per house rules.
