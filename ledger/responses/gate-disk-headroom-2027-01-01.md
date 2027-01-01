# Gate Disk-Headroom Preflight, Pruner & ENOSPC Classifier (PR #73)

- **Status:** `READY_FOR_REVIEW`
- **PR:** https://github.com/inertiald/FreeTalon/pull/73
- **Branch:** `dev/ledger-gate-disk-headroom-2027-01-01` (head `d5e98b0da044`, off `main` `980f18a`)
- **Trigger:** 13:12 PT keeper commit `7d138da` (`Batch 1 gate ENOSPC infra`)
- **Updated:** 2027-01-01 13:21 PT

## Deliverables (Zero File Overlap with `main` or Open PRs `#37`–`#72`)
1. `docs/gate-disk-headroom-and-enospc-recovery.md` — Operational contract for pre-gate free-space/inode floors, safe active-lock-aware artifact pruning, and `INFRA_ENOSPC` vs. `CODE_REGRESSION` classification so batch merge trains never waste halve-bisect runs on disk-full infra failures.
2. `scripts/gate_disk_headroom.py` — Pure Python stdlib CLI/library (`check`, `prune`, `classify-log`, all supporting `--json`):
   - `check`: checks free GiB (`--min-free-gib`, default `10.0`), free inodes (`--min-free-inodes`, default `50000`), and max used % (`--max-used-pct`, default `92.0`) via `os.statvfs` (resolving nonexistent child paths to nearest existing parent); exits `2` on floor breach.
   - `prune`: dry-run by default (`--apply` to delete); restricts to allowlisted gate-artifact directory patterns, retains `--keep-newest`, respects `--max-age-hours`, skips symlinks, and skips any directory with a live PID lock file (`os.kill(pid, 0)`).
   - `classify-log`: deterministically classifies `INFRA_ENOSPC` (`should_bisect=false`, `prune_and_retry_gate`, taking precedence over cascading `ERROR:` tracebacks), `INFRA_TRANSIENT` (`should_bisect=false`), `CODE_REGRESSION` (`should_bisect=true`, `run_halve_bisect`), and `PASS`.
3. `tests/test_gate_disk_headroom.py` — 7 hermetic `unittest` cases covering all three subcommands, active-PID lock protection, symlink safety, `ENOSPC` precedence, and CLI JSON output.

## Verification (Scoped Local Standing Bar)
- `python3 -W error -m py_compile scripts/gate_disk_headroom.py tests/test_gate_disk_headroom.py`: **PASS** (zero warnings).
- `python3 -W error -m unittest tests.test_gate_disk_headroom -v`: **7/7 PASS x 5 consecutive runs** (`0.027s` test time, `~0.268s` wall, zero warnings).
- Secrets & egress-proxy hygiene scan: **CLEAN**.
- Hosted GitHub Actions `Tests` CI is advisory only per house rules; local standing bar is authoritative.
