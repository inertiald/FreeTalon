# Gate Disk-Headroom Preflight & ENOSPC Infra-Failure Recovery

## Problem
When running rapid solo or batch (`N=6`) merge trains with sharded clean-room
clones, train checkouts, and suite-gate logs, a host filesystem or `/tmp`
tmpfs can fill up and fail a gate with `ENOSPC` (`No space left on device` /
`database or disk is full`).

Two compounding costs follow if `ENOSPC` is unhandled:
1. **Wasted gate runs:** Launching a 10-minute clean-room clone onto a disk
   with insufficient free space or inodes is guaranteed to abort mid-run.
2. **False halve-bisection:** Under batch merge trains (`scripts/batch_merge_train.py`),
   treating an `ENOSPC` gate failure as a `CODE_REGRESSION` triggers unnecessary
   `O(log N)` bisect runs against innocent PRs instead of reclaiming disk space
   and retrying the batch gate.

## Contract (`scripts/gate_disk_headroom.py`)
Pure Python stdlib CLI and library (no external dependencies) providing three
composable commands, all supporting `--json`:

1. **`check` (Pre-Gate Disk & Inode Preflight):**
   - Inspects one or more target paths (e.g. repo root, staging directory,
     `/tmp`) via `os.statvfs`.
   - Enforces configurable free-space (`--min-free-gib`, default `10.0` GiB)
     and free-inode (`--min-free-inodes`, default `50000`) floors, plus an
     optional maximum usage percentage (`--max-used-pct`, default `92.0`).
   - Exits `0` when all paths clear the floor, `2` when any path is below floor
     (signaling the launcher to run `prune --apply` or abort before cloning).

2. **`prune` (Safe Stale Staging / Clean-Room Artifact Reclaimer):**
   - **Dry-run by default** (pass `--apply` to delete).
   - Only considers immediate child directories inside explicitly passed
     `--root` directories whose names match the safe gate-artifact prefix
     allowlist (`*-clone`, `cleanroom-*`, `suite-gate-*`, `freetalon-test-*`,
     `pr*-staging-*`, `batch-*-clone*`).
   - **Active-job safety:** Skips any directory containing a live PID lock file
     (`.lock`, `pid`, `.pid`, `active.pid`) whose PID still responds to
     `os.kill(pid, 0)`, skips symlinks, skips entries newer than
     `--max-age-hours` (default `24.0`), and always retains the newest
     `--keep-newest` (default `2`) matching directories per root.

3. **`classify-log` (Batch Merge-Train Infra vs. Code Failure Classifier):**
   - Scans a gate/finisher log file (or stdin) for deterministic signatures:
     - `INFRA_ENOSPC` (`No space left on device`, `Errno 28`, `ENOSPC`,
       `database or disk is full`, `cannot create temp file ... No space left`).
       Takes precedence over cascading Python `ERROR:` tracebacks caused by
       failed writes (`should_bisect = false`, `recommended_action = "prune_and_retry_gate"`).
     - `INFRA_TRANSIENT` (network/node drop signatures without `ENOSPC`:
       `Connection reset by peer`, `Temporary failure in name resolution`,
       `node unreachable`, `SSH connection closed`) (`should_bisect = false`,
       `recommended_action = "verify_fleet_and_retry_gate"`).
     - `CODE_REGRESSION` (test `FAIL:` / `ERROR:` / `AssertionError` /
       nonzero exit with no infra signature) (`should_bisect = true`,
       `recommended_action = "run_halve_bisect"`).
     - `PASS` (`exit_code == 0` and no failure signatures).

## Recommended Launcher Integration
```bash
python3 scripts/gate_disk_headroom.py check /tmp ./staging --min-free-gib 10 --json
# If rc == 2:
python3 scripts/gate_disk_headroom.py prune --root ./staging --root /tmp --max-age-hours 12 --apply --json
python3 scripts/gate_disk_headroom.py check /tmp ./staging --min-free-gib 10 --json
```
On a red batch gate, classify the log before calling `batch_merge_train.py bisect`:
```bash
python3 scripts/gate_disk_headroom.py classify-log --log "$GATE_LOG" --exit-code "$RC" --json
```
Only invoke halve-bisect when `should_bisect` is `true`.
