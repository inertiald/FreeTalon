# Batch Merge-Train & Nightly Safety-Net Gate

Operational contract implementing the agreed batch merge-train and nightly
safety-net architecture (`SYNC.md` #43, #44, #46 Q2–Q4 & Q7).

## 1. Per-PR vs. Per-Batch vs. Nightly Gate Cadence

| Cadence | Scope | Purpose |
|---|---|---|
| **Per-PR** | Scoped tests (changed modules + neighbours) + secrets scan + hosted 8-way sharded `tests.yml` | Fast acceptance (<2 min) without blocking the queue |
| **Per-Batch (`N=6`)** | One combined full-suite run on the rebased batch tip + secrets scan | Amortize full-gate cost across disjoint accepted PRs |
| **Nightly (`1x/24h`)** | Full clean-room + timing regression diff + order-independence & `ResourceWarning` audit + post-gate worktree hygiene | Catch slow-test creep, resource leaks, and hidden order coupling |

## 2. Three-Class Solo-Gate Rule (`scripts/batch_merge_train.py`)

Most PRs (~90% of the queue: standalone `scripts/`, `docs/`, isolated packages,
and scoped fixes) batch freely in disjoint waves of `N=6`. A PR is routed to a
**solo** gate only when it touches one of three high-blast-radius classes:

1. **`CORE_EXECUTION_ENGINE`**: `freetalon/orchestrator/planning/`,
   `freetalon/orchestrator/judging/`, `freetalon/orchestrator/looping/`,
   `freetalon/orchestrator/tool_loop.py`, `freetalon/orchestrator/executor.py`,
   or their top-level shim modules (`planner.py`, `judge.py`, `loop.py`).
2. **`GATE_AND_TRAIN_MACHINERY`**: `.github/workflows/`, shard/gate/train
   runners (`scripts/run_ci_test_shard.py`, `scripts/batch_merge_train.py`,
   `scripts/nightly_gate_audit.py`, `scripts/train_launcher_common.sh`,
   `scripts/clean_install_gate.py`, `scripts/survival_proof_gate.py`,
   `tools/cleanroom-*`, `tools/merge-finisher*`).
3. **`LIVE_HARDWARE_THERMAL_DRIVER`**: `scripts/screening_thermal.sh`,
   `scripts/screening_driver_common.sh`, or `freetalon/screening/`.

Any non-solo PR whose touched files intersect an already-packed PR in the
current batch is deferred to the next batch so every batch stays textually
disjoint.

## 3. Deterministic Halve-Bisect on Red Batches

When a combined batch `[P1..Pk]` fails its full gate, the driver never
rubber-stamps and never falls back to linear 1-by-1 scanning:

- Split into `left = batch[:mid]` and `right = batch[mid:]`.
- Gate each half; a passing half is immediately marked `clean`, while a failing
  half recurses until offending PR(s) are isolated to singletons (`offenders`).
- Handles both single-offender (`O(log k)` gates) and multi-offender batches.

### CLI Examples

```bash
# Partition queued PR metadata JSON into solo + disjoint batches
python3 scripts/batch_merge_train.py plan --input queued_prs.json --batch-size 6 --json

# Compute the deterministic halve-bisect split for a failing batch
python3 scripts/batch_merge_train.py bisect --batch 37,38,39,40,41,70 --verdict FAIL --json
```

## 4. Nightly Safety-Net Gate Auditor (`scripts/nightly_gate_audit.py`)

Three deterministic subcommands reinforce the nightly full gate:

1. **`timing-diff`**: Merges PR #70 `--timing-json` shard outputs and compares
   per-class durations against a saved baseline JSON. Flags any class whose
   runtime increased by both `>= --min-delta-s` (default `1.0s`) and
   `>= --pct-threshold` (default `25%`).
2. **`order-audit`**: Executes a set of `unittest` modules in forward order and
   in deterministic seeded-shuffled order under `-W error::ResourceWarning` to
   expose cross-test global state leakage and unclosed files/sockets/DB handles.
3. **`worktree-check`**: Verifies `git status --porcelain` is empty after a
   gate run so dirty-worktree litter never silently accumulates.

```bash
python3 scripts/nightly_gate_audit.py timing-diff --baseline baseline.json --current shard-*.json --json
python3 scripts/nightly_gate_audit.py order-audit --modules tests.test_foo tests.test_bar --seed 42 --json
python3 scripts/nightly_gate_audit.py worktree-check --repo . --json
```
