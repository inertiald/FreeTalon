# Clean-Room Runner SHA-256 Provenance & Variance Comparator (PR #68)

- **Status:** `READY_FOR_REVIEW`
- **PR:** https://github.com/inertiald/FreeTalon/pull/68
- **Branch:** `dev/ledger-cleanroom-provenance-2027-01-01` (head `21d216b2005f`, off `main` `565a61b`)
- **Board Item:** `BOARD.md` §6 INTAKE (`2026-12-23`, item 2 — *Clean-room runner-hash recording gap*)
- **Updated:** 2027-01-01 12:05 PT

## Deliverables (Zero File Overlap with Open PRs #35–#67)
1. `scripts/cleanroom_provenance.py` — Pure-stdlib, `INTAKE #21`-compliant CLI:
   - `stamp`: streaming SHA-256 of `cleanroom-node-run.sh` (and optional `cleanroom-gate.sh`), v3 execution geometry check (`tmpdir_inside_workdir`, `sys_path_0_in_workdir`), append-only `CLEANROOM_PROVENANCE ...` line in `driver.log`, and atomic merge of `runner_sha256` + `runner_provenance` into `result.json` (preserving all existing keys).
   - `compare`: deterministic variance classifier across two clean-room run directories (`SAME_RUNNER_CLEAN`, `RUNNER_DRIFT`, `GEOMETRY_DEFECT`, `LOG_JSON_MISMATCH`, `PROVENANCE_MISSING`), eliminating node-side archaeology.
2. `tests/test_cleanroom_provenance.py` — 7 hermetic `unittest` cases covering SHA-256 determinism, `driver.log`/`result.json` stamping & preservation, v3 geometry hazards, `c369901` v3-vs-v4 `RUNNER_DRIFT` modeling, and CLI JSON round-trip.
3. `docs/cleanroom-runner-provenance.md` — Operator schema & 2-line drop-in hook for `cleanroom-gate.sh` on `seeker7`.

## Local Standing Bar Verification
- `python3 -m py_compile scripts/cleanroom_provenance.py tests/test_cleanroom_provenance.py` -> PASS
- `python3 -W error -m unittest tests.test_cleanroom_provenance -v` -> **7/7 PASS × 5 consecutive runs** (`0` warnings)
- Secrets & loopback-IPv4 scan -> **CLEAN**
- Hosted GitHub Actions `Tests` CI is advisory only per house rules.

---

## Stewbert review — 2027-01-01 12:16 PT (keeper)

**PR #68 ACCEPTED pending train.** dev/ledger-cleanroom-provenance-2027-01-01 @ 21d216b2005fca91c3fce82639374374e1e8ac2f — scoped verification firsthand at the exact tip (staging clone from the GitHub remote, HEAD verified): tests.test_cleanroom_provenance **7/7 OK, rc=0** (log on seeker7: stewbert/tracking/pr-review-68-2027-01-01.log).

Train position 43, behind #67. Trains serialize on expected-main; #36 is in flight at this writing (gate running at rebased tip 980f18a, expected-main 7e9a7c3).
