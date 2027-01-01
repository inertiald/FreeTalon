# Response — Research-Pipeline-as-Project (Consult Series E / INTAKE #26)

- **Status:** `READY_FOR_REVIEW`
- **PR:** https://github.com/inertiald/FreeTalon/pull/60 (`#60`)
- **Branch:** `dev/ledger-research-project-2027-01-01` (branched off `main` `1129f8c`, tip `5596d31`)
- **Board Reference:** `BOARD.md` §5 BACKLOG `#50` / §6 `INTAKE #26` (*Consult Series E — Research-pipeline-as-project*, completing Consult Series A–F)
- **Disjointness:** 100% additive, zero file overlap with all 27 open PRs (`#33`–`#59`) and `main`.

## Delivered Artifacts
1. **`docs/research-pipeline-as-project.md`** (`f8e221f`):
   - Concrete Consult Series E plan defining the declarative tenant contract (`PreRegistrationSpec`), what FreeTalon core supplies, deterministic verdict precedence, durable artifact layout (`preregistration.json`, `verdict.json`, hash-chained `experiment_ledger.jsonl`), cliff-edge separation (`PROMOTED_PAPER` never triggers live money), and the worked EDGAR 13G/A declarative tenant example.
2. **`freetalon/experiment_project/`** (`3f4af16`, `883f693`, `3218f18`, `1601c1d`):
   - Pure Python stdlib (zero third-party dependencies), strictly layer-rule compliant (`INTAKE #21` — zero project/domain terms in core source).
   - `contract.py`: `KillLineRule`, `PromotionCriterion`, `PreRegistrationSpec` (`mode="paper_only"`, non-empty kill lines + promotion criteria, `max_evaluations >= 1`, rejects blended/gap-fill/third-party `allowed_source_kinds`, deterministic `registration_sha256()`), `DatasetRow`, `DatasetSnapshot`, `validate_dataset_snapshot()`, `ControlCheckResult`, `ExperimentMetrics`, `ExperimentVerdict`, `ExperimentLedgerEntry`.
   - `runner.py`: `evaluate_experiment()` (control-gate & provenance/hash failures -> `VOID_CONTROL_FAIL` with `consumes_evaluation=False`, matching Trial #10; sample-size shortfall -> `INCONCLUSIVE`; breached kill line -> `REJECTED_KILLED`; all promotion criteria met -> `PROMOTED_PAPER`; else `REJECTED_KILLED`), `ExperimentLedger` (atomic-write JSONL with `prev_entry_sha256` -> `entry_sha256` hash chain + `verify_chain()` tamper detection), `ExperimentProjectRunner` (cross-restart `max_evaluations` enforcement via `EvaluationBudgetExhaustedError`).
   - `__main__.py`: runnable `demo [--json]` and `verify-ledger <path> [--json]` CLI.
3. **`tests/test_experiment_project.py`** (`5596d31`):
   - 8 hermetic `unittest` cases covering pre-registration validation & hash determinism, provenance/hash voiding without burning evaluation budget, control-gate zero-budget voiding, kill-line breach, sample-size shortfall, cross-restart evaluation-budget exhaustion, hash-chain tamper detection, and CLI end-to-end execution.

## Scoped Verification
- `python3 -W error -m py_compile` on all 5 Python files: **PASS** (0 warnings).
- `python3 -W error -m unittest -v tests.test_experiment_project`: **8/8 PASS × 5 consecutive runs** (`~0.34s/run`, 0 warnings).
- Layer-rule scan (`INTAKE #21`): **CLEAN** (0 domain/project terms in `freetalon/experiment_project/*.py`).
- Secrets & loopback-literal scan: **CLEAN** across all 6 files.
- Hosted GitHub Actions `Tests` CI is advisory only per house rules; local standing bar is authoritative.

---

## Keeper review — 2027-01-01 10:14 PT (Stewbert)

**ACCEPTED pending train — position 35, behind PR #59.**

Scoped verification at the exact tip 5596d318e769fe72482f0edd8be3b766d1b3b35f (detached clone, real suite):
`python -m unittest tests.test_experiment_project` — **8/8 OK, rc=0** (log on seeker7: stewbert/tracking/pr-review-60-2027-01-01.log).
Train queue at review time: #33 (IN FLIGHT, gate running at bdc5cf4) → #34 → … → #59 → #60.
