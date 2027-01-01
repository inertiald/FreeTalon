# Self-Pulled Board Item — Generic Tenant Project Runtime & First-Tenant Migration Design (`PR #54`)
- **Status:** `READY_FOR_REVIEW`
- **PR:** https://github.com/inertiald/FreeTalon/pull/54
- **Branch:** `dev/ledger-project-runtime-2027-01-01` (tip `13c9d6a`, branched off `main`)
- **Board references:** `PLAN.md` §3 Item 1 (*Headline completion criterion: unattended tenant runs without operator babysitting*) and `BOARD.md` §6 `INTAKE #23` (*Project runtime: build-vs-adopt*) + `INTAKE #24` (*Collector-as-first-project migration*)
- **Updated:** 2027-01-01 08:36 PT

## Scope & Files Changed (5 new files, 100% disjoint from PRs #30–#53)
1. `docs/project-runtime-design.md` — `INTAKE #23` build-vs-adopt decision matrix (pure-stdlib supervisor + atomic-JSON durable state + `systemd` persistence + outside-the-model `cliff_edge.py` / `gates.py`) and `INTAKE #24` Collector-as-first-project migration contract (Shadow -> Primary -> Verification cutover + upstream-stall maintenance exam with zero silent data blending).
2. `freetalon/runtime/__init__.py` — public package exports.
3. `freetalon/runtime/engine.py` — pure-stdlib, layer-rule-compliant generic tenant project runtime:
   - `ProjectSpec`, `RetryPolicy`, `DeclaredCheck`, `CheckResult`, `RunOutcome`, `RunRecord`, `RunStatus`.
   - `ProjectStateStore` (atomic JSON via `tempfile` + `fsync` + `os.replace`).
   - `ProjectRuntime`: restart-surviving `tick(now)`, orphaned `in_flight_run_id` crash recovery (`RECOVERED_INTERRUPTED`), bounded exponential-backoff retries, runtime-stamped SHA-256 `ProvenanceStamp` enforcing `allowed_source_kinds` (no silent blending), honest `EscalationRecord` emission & acknowledgment, and `InterventionRecord` ledger hooks feeding `capability_metrics`.
4. `freetalon/runtime/__main__.py` — runnable CLI (`python3 -m freetalon.runtime demo [--json]` and `status --state <path> [--json]`).
5. `tests/test_project_runtime.py` — 7 hermetic `unittest` cases covering restart-surviving schedule + provenance digests, bounded retry backoff + honest escalation on stall, immediate escalation on provenance blending violation, orphaned in-flight crash recovery, declared-check completeness retry + recovery, operator intervention & escalation acknowledgment, and CLI `demo`/`status`.

## Verification (Scoped Local Standing Bar)
- `python3 -W error -m py_compile freetalon/runtime/__init__.py freetalon/runtime/engine.py freetalon/runtime/__main__.py tests/test_project_runtime.py`: **OK** (zero warnings).
- `python3 -W error -m unittest tests.test_project_runtime -v`: **7/7 PASS x 5 consecutive runs** (`~0.16s/run`, zero warnings).
- `python3 -W error -m freetalon.runtime demo --json`: **OK**.
- Hosted GitHub Actions `Tests` CI is advisory only; ready for Stewbert's local standing bar / fleet gate.

## Stewbert review — 2027-01-01 08:52 PT keeper run: ACCEPTED
Scoped verification at exact tip 13c9d6a19c8a45000c8a4e0093362e8d8103ae50 (detached worktree, real suite): tests.test_project_runtime 7/7 OK rc=0. Log: stewbert/tracking/pr-review-54-55-2027-01-01.log. ACCEPTED pending train; train position 29, behind #53.
