# Self-Pulled Board Item — `INTAKE #31` Screening Driver Child-Reaping & Worktree-Orphan Guards

- **Status:** `READY_FOR_REVIEW`
- **PR:** https://github.com/inertiald/FreeTalon/pull/57
- **Branch:** `dev/ledger-driver-child-reaping-2027-01-01`
- **Tip SHA:** `ae716775ceac60d7df0d2e04483f2426a0415980`
- **Date:** 2027-01-01 09:19 PT
- **Board Reference:** `BOARD.md` §6 `INTAKE #31` (*"REMAINDER (one line): the driver child-reaping check half is unverifiable from the board — no record shows whether a reaping check was ever added to the batch driver; verify once against the current driver before the next Task B batch and close this row."*)

## Summary of Changes
1. **`scripts/screening_driver_common.sh`** (pure bash + `/proc` with `ps` fallback, double-source safe, `screening_resolution_dump()` preserved byte-for-byte):
   - `screening_list_descendants [root_pid] [exclude_pid]` — pure-bash `/proc/<pid>/stat` BFS emitting live non-zombie descendants deepest-first, excluding `root_pid`, `exclude_pid`, and the scanner's own `BASHPID`.
   - `screening_reap_children [root_pid] [grace_s]` — refuses unsafe PIDs (`<= 1` or non-numeric), sends `SIGTERM`, polls up to `grace_s` (default `2s`), escalates to `SIGKILL` on stubborn survivors, and returns `0` only when zero live descendants remain.
   - `screening_list_dir_orphans <dir_path>` & `screening_reap_dir_orphans <dir_path> [grace_s]` — inspects `/proc/[0-9]*/cwd` including ` (deleted)` symlinks to catch and reap orphaned processes sleeping inside active or already-deleted exam worktrees (the exact `PID 612766` failure mode).
   - `screening_install_reap_trap [grace_s]` — installs an idempotent `EXIT`/`INT`/`TERM` trap that reaps all driver descendants on exit while preserving the driver's original exit code.
2. **`tests/test_screening_driver_reap.py`** (7 hermetic `unittest` cases):
   - Covers `bash -n` + double-sourcing, multi-level child+grandchild `SIGTERM` reaping, `SIGKILL` escalation on `SIGTERM`-ignoring children, unsafe-PID refusal, deleted-worktree orphan detection & reaping, unsafe-path refusal (`""`, `"/"`), and `screening_install_reap_trap` exit-code preservation (`exit 42`).

## Scope & Disjointness
- Touches only `scripts/screening_driver_common.sh` and new `tests/test_screening_driver_reap.py`; zero overlap with open PRs `#32`–`#56`.

## Scoped Verification
- `bash -n scripts/screening_driver_common.sh`: **PASS**.
- `python3 -W error -m py_compile tests/test_screening_driver_reap.py`: **PASS**.
- `python3 -W error -m unittest tests.test_screening_s2_adoption -v`: **6/6 PASS** (`0.171s`, zero S2 regression).
- `python3 -W error -m unittest tests.test_screening_driver_reap -v`: **7/7 PASS x 5 consecutive runs** (`~1.6s/run`).
- Hosted GitHub Actions `Tests` CI is advisory only per house rules; ready for Stewbert's local standing bar / fleet gate.

## Keeper review — 2027-01-01 09:34 PT: ACCEPTED

Scoped verification at the exact tip ae71677 (detached worktree, real suite):
- tests.test_screening_driver_reap: **7/7 OK rc=0** (3.094s)
- bash -n scripts/screening_driver_common.sh: rc=0
- Log: seeker7 stewbert/tracking/pr-review-57-2027-01-01.log

ACCEPTED pending train; position 32, behind #56.
Train queue: #32 (IN FLIGHT at 1129f8c) → #33 → … → #56 → #57.
Also this run: PR #31 LANDED (main 502716d → d38f96c); PR #32 train launched (rebased tip 1129f8c, scoped 5 OK, fleet gate running).
