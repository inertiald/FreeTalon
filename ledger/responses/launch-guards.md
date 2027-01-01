# Self-Pulled Board Gap: Screening & Train Launch Guards (PR #34)
- **Status:** `READY_FOR_REVIEW`
- **Branch:** `dev/ledger-launch-guards-2027-01-01`
- **PR:** https://github.com/inertiald/FreeTalon/pull/34
- **Source:** `BOARD.md` §6 INTAKE (2026-12-31 top machinery rows: stale train-clone backward force-push guard, holdout sequencer non-root/writability preflight, and sequential batch cooldown + Ollama-empty bounded wait)
- **Date:** 2027-01-01 03:19 PT

## Scope (100% Disjoint from PRs #25–#33)
- `freetalon/screening/launch_guards.py` (new, stdlib-only):
  - `sync_train_clone()` & `assert_not_backward_push()` — fetches `<remote>/<branch>`, hard-resets the local branch to `<remote>/<branch>` before rebasing, and refuses backward pushes via `git merge-base --is-ancestor`.
  - `check_sequencer_launch_discipline()` — asserts non-root (`uid != 0`), optional expected username (`seeker`), and non-root writable artifact paths (including `.grading/` children and nearest existing parents for pending log/pid/exit files) before stopping the serving pool.
  - `wait_for_batch_preflight()` & `fetch_ollama_resident_models()` — bounded poll until both GPU temp `< max_temp_c` (default `58 C`) and Ollama `/api/ps` reports zero resident models.
  - Runnable CLI (`python3 -m freetalon.screening.launch_guards sync-clone|check-sequencer|wait-batch [--json]`).
- `tests/test_screening_launch_guards.py` (new, 6 hermetic `unittest` cases).

## Verification
- `python3 -m unittest tests.test_screening_launch_guards -v`: **6/6 PASS** (`0.797s`), including real bare-origin `git` stale-clone sync and backward-push refusal tests.
- Hosted GitHub Actions `Tests` CI is advisory only; ready for Stewbert's local standing bar / fleet gate.
