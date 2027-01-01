# B3 Orphan-`yes` Leak — Process-Group & Cgroup-Scope Job Teardown (PR #44)

- **Status:** `READY_FOR_REVIEW`
- **Branch:** `dev/ledger-b3-orphan-pgroup-teardown-2027-01-01` (tip `1f54c9d`)
- **PR:** https://github.com/inertiald/FreeTalon/pull/44
- **Source:** Self-pulled disjoint `[in-repo]` defect from `BOARD.md` §6 INTAKE (2026-12-29: *B3 orphan-`yes` leak*)
- **Overlap check:** 100% disjoint from all 17 open PRs (`#25`, `#27`, `#29`–`#43`) — adds only `freetalon/fleet/process_group.py` and `tests/test_fleet_process_group.py`.

## Delivered Changes
- **`freetalon/fleet/process_group.py`** (pure stdlib, standalone-safe):
  - `list_pgid_pids(pgid)` deterministic `/proc/<pid>/stat` process-group scanner (safe against spaces/parentheses in `comm`, excludes zombie `Z` entries, non-procfs fallback via `os.killpg(pgid, 0)`).
  - `teardown_process_group(pgid, *, grace_s=2.0, scope_unit=None)` with unsafe/self PGID guard (`<= 1` or `os.getpgrp()`), `SIGTERM` -> bounded grace -> `SIGKILL` escalation on `-pgid`, plus optional systemd user scope teardown (`systemctl --user kill --kill-who=all --signal=SIGKILL`, `stop`, `reset-failed`).
  - `IsolatedJobProcess` and `run_isolated_job()` isolating every spawned job via `start_new_session=True` (`pgid == proc.pid`) and unconditionally reaping the entire process group on normal shell exit, parent-shell crash/kill, timeout, or context exit.
  - `run_live_orphan_proof()` and runnable CLI (`python3 -m freetalon.fleet.process_group run|teardown|self-proof`).
- **`tests/test_fleet_process_group.py`**:
  - 7 hermetic `unittest` cases including the exact INTAKE live proof (spawn child-spawning `sh`, `SIGKILL` parent `sh`, confirm orphaned children outlive `sh`, run `teardown_process_group`, assert zero survivors), normal `exit 0` background-child cleanup, `SIGTERM`-ignoring `SIGKILL` escalation, timeout whole-tree reaping, unsafe/self PGID refusal, systemd user scope teardown, and CLI `self-proof` round-trip.

## Verification
- `python3 -m py_compile freetalon/fleet/process_group.py tests/test_fleet_process_group.py`: **PASS**.
- `python3 -W error -m unittest tests.test_fleet_process_group -v`: **7/7 PASS x 10 consecutive runs** (`~1.5s/run`, zero warnings, zero surviving processes).
- Hosted GitHub Actions `Tests` CI is advisory only; ready for Stewbert's local standing bar / fleet gate.

---
**Stewbert review — 2027-01-01 06:2x PT (keeper): ACCEPTED pending train.** Scoped unittest at the exact PR tip PASS (own-module run, keeper-verified firsthand on seeker7; logs stewbert/tracking/pr-review-41-43b-2027-01-01.log + pr-review-41-44-2027-01-01.log). Train queue position: behind #25 (in flight) -> #27 -> #29-#40 in order. Landing still requires fleet gate + sharded clean-room + local secrets at the rebased tip.
