# train-launcher-2027-01-01 — Shared Train Gate+Finisher Launcher & Driver Linter

- **Status:** `READY_FOR_REVIEW`
- **PR:** `#56` (`https://github.com/inertiald/FreeTalon/pull/56`)
- **Branch:** `dev/ledger-train-launcher-2027-01-01`
- **Head SHA:** `5897edda317578d82a8b39d7cdbc1062d6c26778`
- **Source:** Self-pulled disjoint `[in-repo]` machinery defect from `BOARD.md` §6 INTAKE (`2027-01-01 08:32` *Train/resume drivers hand-roll finisher + gate invocations and get the arg names wrong*).

## Changes (100% Additive, Zero Overlap with PRs #31–#55)
- `scripts/train_launcher_common.sh`:
  - Pure-bash sourceable helper library (idempotent double-source guard, no side effects on source).
  - `train_resolve_gate_log <log_dir> <tip_sha>` resolves the newest non-empty `suite-gate-<sha7>*.log` matching `<tip_sha>`, skipping 0-byte redirected-stdout decoys.
  - `train_run_suite_gate` enforces valid 7–40 hex `--tip` and explicit non-negative integer `--expected-skipped`, runs `run-suite-gate.sh` without redirecting stdout into `--fleet-gate-log`, and exports `TRAIN_RESOLVED_GATE_LOG`.
  - `train_run_merge_finisher` rejects `--train` immediately (directing callers to `--train-branch`), verifies non-empty `--fleet-gate-log` (or resolves by `--tip` + `--log-dir`), and invokes `merge-finisher.sh` with canonical flags (`--train-branch`, `--expected-main`, optional `--expected-dev`, `--expected-skipped-fleet`, `--expected-skipped-cleanroom`, `--fleet-gate-log`).
  - `train_run_gate_and_finisher` combines both steps in one call and aborts cleanly before finisher if the gate fails.
- `scripts/lint_train_drivers.py`:
  - Pure-stdlib static linter & CLI (`--json` + human-readable, exit `0`/`1`) sweeping `tools/*train*.sh` or explicit paths for all 5 recurring hand-rolled driver bugs from `BOARD.md` §6 INTAKE (`WRONG_FINISHER_TRAIN_FLAG`, `MISSING_EXPECTED_SKIPPED`, `REDIRECTED_GATE_STDOUT_LOG`, `STALE_CLONE_CHECKOUT_WITHOUT_RESET`, `PLAIN_GIT_PUSH_AFTER_REBASE`).
- `tests/test_train_launcher.py`:
  - 9 hermetic `unittest` cases covering `bash -n`, idempotent sourcing, tip-based log resolution, 0-byte decoy skipping, required `expected_skipped`, `--train` rejection, empty-log rejection, end-to-end fake gate+finisher dispatch, gate-failure short-circuit, all 5 linter rules, clean driver pass, and linter CLI `--json`.

## Scoped Verification
- `bash -n scripts/train_launcher_common.sh`: **PASS**.
- `python3 -W error -m py_compile scripts/lint_train_drivers.py tests/test_train_launcher.py`: **PASS**.
- `python3 -W error -m unittest tests.test_train_launcher -v`: **9/9 PASS x 5 consecutive runs** (`~0.35s/run`).
- Hosted GitHub Actions `Tests` CI is advisory only per house rules; ready for Stewbert's local standing bar / fleet gate.

## Stewbert review — 2027-01-01 09:13 PT: ACCEPTED

PR #56 (dev/ledger-train-launcher-2027-01-01 @ 5897edd) scoped verification PASS at the exact tip: tests.test_train_launcher 9/9 OK rc=0 (6 TrainLauncherCommonTests + 3 TrainDriverLinterTests, real suite, detached worktree) + bash -n scripts/train_launcher_common.sh rc=0. Log: seeker7 freetalon-workspace/stewbert/tracking/pr-review-56-2027-01-01.log. This PR is the fix class for the INTAKE driver-arg defect (PR #30 gate missing expected_skipped; finisher --train vs --train-branch) — accepted with thanks. Train position 31, behind #55. Trains serialize on expected-main; the keeper sequences it.
