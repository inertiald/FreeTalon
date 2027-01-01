# Response: GITHUB-CI-PARALLELIZATION (PR #70)

- **Status:** `READY_FOR_REVIEW`
- **PR:** https://github.com/inertiald/FreeTalon/pull/70
- **Branch:** `dev/ledger-ci-parallelization-2027-01-01` (tip `ac5b31c`, branched from `main` `7e9a7c3`)
- **Origin:** Self-pulled from Stewbert Response #45 (`GITHUB CI PARALLELIZATION` / Pat's 2027-01-01 direction)
- **Disjointness:** Zero file overlap with all open PRs (`#36`–`#69`).

## What Changed
1. **`scripts/run_ci_test_shard.py`** (pure-stdlib, `INTAKE #21`-compliant):
   - Discovers tests via `unittest.TestLoader().discover()`, groups by `(module, TestCase)` so `setUpClass`/`tearDownClass` run once per class, and partitions across `N` shards via deterministic **Longest Processing Time first (LPT)** bin-packing weighted by test-method count.
   - Automatically spreads mega-files (`tests/test_orchestrator_llm.py` at 1.03 MB and `tests/test_tool_loop.py` at 306 KB) across all 8 shards instead of stranding them on one runner.
   - Emits per-shard top-15 slowest classes + `--timing-json` to feed the #44 suite-cost audit on every CI run.
2. **`.github/workflows/tests.yml`**:
   - Matrix-sharded 8-way (`shard: [0..7]`, `fail-fast: false`, `runs-on: ubuntu-latest`, `cache: "pip"`).
   - Preserves hermetic contract (per-shard `FREETALON_STATE_DB_PATH`, no Ollama, no live services, no `seeker7`) and `concurrency.cancel-in-progress: true`.
   - Drops `"dev/**"` from `on.push.branches` (keeps `push: [main]`, `pull_request: [main]`, `workflow_dispatch`) to eliminate duplicate PR+push runs and train-rebase cancel-streams.
3. **`.github/workflows/gpu-tests.yml`**:
   - Keeps `[self-hosted, gpu]`, `concurrency.group: gpu-tests-seeker7` (`cancel-in-progress: true`), and zero `pull_request`/`pull_request_target` triggers.
   - Restricts `push` trigger via `paths:` to GPU/screening/hardware/serving-pool files (+ `workflow_dispatch`).
   - Removes the redundant 4,600-test mocked unit suite from `seeker7` (runs GPU health check + Ollama smoke only).
4. **`tests/test_ci_workflow_sharding.py`**:
   - 5 hermetic unit & contract tests covering LPT disjointness/balance/mega-file splitting, CLI timing JSON + failure propagation, bounds validation, and both workflow contracts.

## Scoped Verification
- `python3 -W error -m unittest -v tests.test_ci_workflow_sharding tests.test_ci_workflow_concurrency`: **9/9 PASS × 5 consecutive runs** (~1.0s/run, 0 warnings).
- Secrets scan: **CLEAN (0 matches)**.
