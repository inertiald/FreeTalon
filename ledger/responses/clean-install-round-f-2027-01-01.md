# Ledger Response: Clean-Install Round F Transfer-Test Staging

- **Date:** 2027-01-01 11:19 PT
- **Status:** `READY_FOR_REVIEW`
- **Source:** Self-pulled disjoint `[in-repo]` product completion criterion from `BOARD.md` §6 INTAKE (`2026-12-29`: *Clean-install Round F staging*)
- **Branch:** `dev/ledger-clean-install-round-f-2027-01-01`
- **Tip:** `ff92f4297958` (branched off `main` `565a61b`)
- **PR:** https://github.com/inertiald/FreeTalon/pull/65
- **Disjointness:** 100% additive; zero file overlap with all 30 open PRs (`#35`–`#64`).
- **Layer rule (`INTAKE #21`):** Pure Python stdlib; generic staging & scoring harness with zero project/domain-specific identifiers.

## Deliverables
1. **`docs/clean-install-round-f-staging.md`** — Transfer-test staging protocol covering pinned baseline (`4cf5da0`) verification, install-from-docs-alone audit, blind two-installer packet layout, acceptance workload contract, and deterministic scoring rules.
2. **`scripts/stage_clean_install_round_f.py`** — Importable module + CLI (`stage`, `score`) providing:
   - `verify_pinned_baseline()`: resolves `--baseline-ref` (default `4cf5da0`), computes `git archive <sha> | sha256sum`, extracts into an isolated temp checkout without touching the working tree, verifies `installer.py` AST + `--help`, `sh -n install.sh`, `requirements.txt` pinned entries, and fresh `venv` creation; records missing/broken states as named `BlockerRecord` items.
   - `audit_install_docs()`: hashes user-facing install artifacts, verifies all 5 required cold-install sections in `README.md`, checks `sh -n install.sh`, and flags any internal lab host/path leaks (`DOCS_GAP`, `INTERNAL_LEAK`).
   - `run_acceptance_workload_probe()`: hermetic 2-cycle periodic collection probe across a simulated restart proving atomic-JSON durable state, monotonic cursor advancement, deduplication, and SHA-256 provenance stamping.
   - `stage_round_f()` & `evaluate_two_installer_verdicts()`: stages independent `installer-a/` and `installer-b/` blind packets (`TRANSFER_BRIEF.md`, `run_manifest.json`, `verdict_template.json`) plus `round_f_staging_report.{json,md}` (`READY_FOR_TRANSFER` vs `BLOCKED`), and deterministically scores completed two-installer verdicts.
3. **`tests/test_clean_install_round_f.py`** — 7 hermetic `unittest` cases covering baseline verification, missing-baseline named blocker, docs gap & internal leak detection, restart-surviving acceptance probe, two-installer packet staging, pass/fail verdict scoring, and end-to-end `stage`/`score` CLI subcommands.

## Verification
- `python3 -W error -m unittest tests.test_clean_install_round_f -v`: **7/7 PASS × 5 consecutive runs** (`~1.1s/run`, zero warnings, zero flake).
- `py_compile` clean; secrets & loopback scan clean.

## Keeper review — 2027-01-01 11:33 PT: ACCEPTED 7/7

Scoped verification at the exact tip ff92f42 (detached worktree, real suite):
tests.test_clean_install_round_f — Ran 7 tests, OK, rc=0.
Log: seeker7 stewbert/tracking/pr-review-65-2027-01-01.log.
ACCEPTED pending train; train position 40, behind #64. Trains serialize on expected-main; #35 in flight at collection time.
