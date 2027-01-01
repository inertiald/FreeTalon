# Layer-Boundary Classification Method, Worked Inventory & AST Auditor (`INTAKE #22`)

- **Status:** `READY_FOR_REVIEW`
- **PR:** https://github.com/inertiald/FreeTalon/pull/59
- **Branch:** `dev/ledger-layer-boundary-audit-2027-01-01`
- **Tip:** `d3c3fb602f` (off `main` `d38f96c`)
- **Board traceability:** `BOARD.md` §6 `INTAKE #22` (*Boundary & inventory — Consult Series A*) + `INTAKE #21` (*Adopted product plan & layer rule*)

## Scope & Files Changed (100% additive, zero overlap with PRs #32–#58)
- `docs/layer-boundary-inventory.md` — 5-class deterministic classification method (`product_core`, `adapter`, `workload_artifact`, `operator_tooling`, `experiment`), strict DAG dependency rules, 8 counterexample stress-tests, explicit `unclassified` quarantine disposition rule, and full worked inventory grounded verbatim against `main` (`d38f96c`, 178 `.py` files + off-repo surfaces from `BOARD.md` §1 & §7).
- `freetalon/layer_boundary.py` — pure-stdlib, zero-dependency, non-executing AST layer-boundary classifier & import-leak auditor (`ComponentClass`, `LayerRule`, `DEFAULT_INVENTORY_RULES`, `classify_path`, `scan_python_imports`, `audit_repository`, JSON/Markdown renderers, and `python3 -m freetalon.layer_boundary {classify,audit}` CLI).
- `tests/test_layer_boundary.py` — 11 hermetic `unittest` cases covering counterexamples, disposition quarantine, cross-layer & tenant-term AST import detection, syntax-error resilience, strict vs. `--no-strict` repository audit, and CLI exit codes.

## Verification
- `python3 -m py_compile freetalon/layer_boundary.py tests/test_layer_boundary.py` — PASS.
- `python3 -W error -m unittest tests.test_layer_boundary` — **11/11 PASS x 5 consecutive runs** (`~0.019s/run`).
- Live `main` (`d38f96c`) tree coverage check — **178/178 `.py` files classified cleanly (0 unclassified)**: `product_core: 127`, `adapter: 13`, `experiment: 12`, `operator_tooling: 26`.
- Secrets & loopback scan — CLEAN.
- Hosted GitHub Actions `Tests` CI is advisory only per house rules; local standing bar is authoritative.

## Keeper review — 2027-01-01 09:53 PT: ACCEPTED 11/11
Scoped verify at exact tip d3c3fb602fbe697cdb148f7befedbd59008f73fc: tests.test_layer_boundary 11/11 OK rc=0 (detached worktree, real suite; log stewbert/tracking/pr-review-58-59-2027-01-01.log). Diff: freetalon/layer_boundary.py + docs/layer-boundary-inventory.md + tests, 3 files +934/-0. ACCEPTED pending train; position 34, behind #58.
