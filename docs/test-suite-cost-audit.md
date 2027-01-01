# Test-Structure & Suite-Cost Audit Protocol

> **Board origin:** `BOARD.md` §4 QUEUE (`TEST-STRUCTURE / SUITE-COST AUDIT`, Pat 2027-01-01 12:26 PT) & Stewbert Response #44 / Gemini Response #46 (`ledger/responses/SYNC.md`).
>
> **Standing rule:** *Profile first, cut second. Every cut names the coverage it removes; no silent coverage loss. Verification stays proportional to the load the thing will actually bear.*

## 1. Why This Exists

With batch merge trains (`TRAIN RESTRUCTURE`, batches of ~6 PRs) and 8-way hosted CI sharding (`GITHUB CI PARALLELIZATION`, PR #70), the remaining cost center is the ~4,600-test suite itself and its fixed gate harness overhead (fresh clone, dependency setup, shard distribution).

`scripts/audit_test_suite_cost.py` provides a pure-stdlib, zero-dependency, reproducible toolchain for all three stages of the audit:

1. **Stage 1 — Profile First (`static-scan` + `profile`)**: Measure where gate wall time actually goes (per-module and per-`TestCase` durations, plus fixed harness overhead vs. test execution) and inventory every test file's AST boundary signals (`subprocess`, sockets/HTTP servers, `time.sleep`, SQLite, tempdirs, GPU/Ollama references, mock/patch density).
2. **Stage 2 — Classify**: Assign every slow or heavy test module/class to one of five deterministic classes so nothing is cut blindly.
3. **Stage 3 — Cut with Zero Silent Coverage Loss (`validate-cuts`)**: Require a machine-checked Cut Ledger (`cut_ledger.json`) where every proposed deletion, shrink, or boundary-fake conversion explicitly names the coverage it removes and (for nightly enforcement) links to a planted-defect verification proof.

## 2. Five-Class Deterministic Taxonomy

| Class | Meaning | Action |
|---|---|---|
| `MACHINERY_SUBJECT` | Real subprocesses (`git`, `/proc`, signals), real loopback sockets/fault injection, or live GPU/Ollama where the machinery *is* the subject under test. | **Keep real**; keep out of fast unit loop if hardware-bound. |
| `INTEGRATION_IN_UNIT_CLOTHES` | Slow/heavy test spinning up full multi-turn loops, SQLite stores, temp workspaces, or `time.sleep` polls to check a pure parser/validator/policy rule. | **Fake at the boundary** (in-memory store / fake clock / direct pure-function call), preserving logic coverage at <2 ms. |
| `DUPLICATED_CANDIDATE` | Superseded historical campaign/backlog regression suites (e.g. `test_campaign_build*`, `test_backlog_*`) whose invariant is now covered by canonical modular tests. | **Delete** after verifying canonical module test coverage. |
| `CEREMONY_SCHEMA_ONLY` | Mock-heavy tests asserting exact prompt prose, mock call counts, or trivial schema shape with no behavioral load behind them (2026-12-14 ceremony corollary). | **Delete or shrink** proportional to actual load. |
| `FAST_HERMETIC_UNIT` | Fast, self-contained, hermetic unit test with no external/heavy boundary cost. | **Keep as-is**. |

## 3. Usage

### Static AST scan (runs in <1s, zero test execution)
```bash
python3 scripts/audit_test_suite_cost.py static-scan \
  --tests-dir tests \
  --format markdown \
  --out suite-static-audit.md
```

### Live profile or merge PR #70 CI shard `--timing-json` files
```bash
# Option A: Merge shard timing JSONs emitted by scripts/run_ci_test_shard.py
python3 scripts/audit_test_suite_cost.py profile \
  --tests-dir tests \
  --timing-json shard-0.json shard-1.json \
  --clone-s 18.5 --deps-s 24.0 --shard-dist-s 9.2 \
  --format markdown

# Option B: Run live timing directly on a subset or full tests/ dir
python3 scripts/audit_test_suite_cost.py profile \
  --tests-dir tests \
  --pattern "test_campaign_*.py" \
  --format json --out profile.json
```

### Validate a Cut Ledger before applying cuts
```bash
python3 scripts/audit_test_suite_cost.py validate-cuts \
  --ledger cut_ledger.json \
  --require-planted-defect
```

## 4. Cut Ledger Schema (`cut_ledger.json`)

Every entry under `"cuts"` must declare:
- `target` (str): module or `module.TestCase` identifier.
- `category` (str): one of the 5 taxonomy classes.
- `action` (str): `delete`, `shrink`, `fake_boundary`, or `isolate_lane`.
- `rationale` (str): concrete reason grounded in profile evidence.
- `removed_coverage` (str): explicit description of what coverage is removed (never empty; `"none — exact duplicate of <canonical>"` is valid when naming the canonical test).
- `canonical_coverage` (str): where the surviving invariant is tested (required for `DUPLICATED_CANDIDATE` and `fake_boundary`).
- `planted_defect_verified` (bool): whether the trimmed suite caught a planted defect in the nightly/clean-room proof.
- `override_reason` (str, optional): required if `category == "MACHINERY_SUBJECT"` and `action == "delete"`.
