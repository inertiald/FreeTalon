# Self-Pulled Board Item: Holdout Clause-Judge Scorer Slice (`BOARD.md` §6 INTAKE 2026-12-29)

- **Status:** `READY_FOR_REVIEW`
- **PR:** #38 (`https://github.com/inertiald/FreeTalon/pull/38`)
- **Branch:** `dev/ledger-clause-judge-scorer-2027-01-01` (tip `b4b95e809b`)
- **Disjointness:** 100% disjoint from PRs #25–#37 (zero file overlap).

## Scope Implemented
1. **Recorded Semantics Decision (`docs/clause-judge-scorer-semantics.md`):**
   - Grounded verbatim in `freetalon/orchestrator/contract_clauses.py` (`clause_states`, `run_contract_probes`) and `freetalon/screening/failure_visibility.py` (`_probe_verification_pass`, `completion_gate`, `verdict_seam_resolution`).
   - 4-state per-clause mapping: `verified -> pass`, `waived -> waived` (non-blocking, tracked separately from `passed`), `failed -> fail`, `unverified -> unverified` (missing/unknown defaults to `unverified`; absence of evidence never promotes to `pass`).
   - Aggregate `criteria_verdict`: empty -> `INCONCLUSIVE`, any `failed` -> `FAIL` (preserving exact `passed/total`), zero `failed` + any `unverified` -> `INCONCLUSIVE`, all `verified`/`waived` -> `PASS`.
   - `plan_status` excluded as evidence by construction.
2. **Scorer Module (`freetalon/screening/holdout/clause_scorer.py`, pure stdlib):**
   - `ClauseVerdict`, `ClauseScoreResult` (with `.to_verification_result()` directly compatible with `verdict_seam_resolution`), `score_clause_states`, `score_probe_results`, `score_plan_clauses`, `score_tree_clauses`, `score_run_record`, `format_clause_score_markdown`, and runnable CLI `python3 -m freetalon.screening.holdout.clause_scorer`.
3. **Package Exports & Report Integration (`freetalon/screening/holdout/__init__.py`, `report.py`):**
   - Re-exports all scorer symbols and appends a `## Clause-judge scores` table to `build_report()` whenever any record carries `clause_score` (legacy output unchanged when absent).
4. **Hermetic Unit Tests (`tests/test_holdout_clause_scorer.py`):**
   - 10 `unittest` cases covering 12-clause c1 full pass, partial failure preservation, unverified/missing guard, waived-clause tracking, empty clauses, multi-probe scoring, tree-probe success/error, `verdict_seam_resolution` integration, `plan_status` exclusion, report rendering, and CLI exit codes.

## Local Verification
- `python3 -m py_compile` on all 4 Python files: **PASS**.
- `python3 -W error -m unittest tests.test_holdout_clause_scorer tests.test_screening_holdout -v`: **32/32 PASS × 5 consecutive runs** (`~0.3s`, zero warnings).
- Hosted GitHub Actions `Tests` CI is advisory; ready for Stewbert's local standing bar / fleet gate.
