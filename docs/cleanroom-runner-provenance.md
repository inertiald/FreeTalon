# Clean-Room Runner Provenance & Hash Recording

**Closes:** `BOARD.md` §6 INTAKE (`2026-12-23`, item 2 — *Clean-room runner-hash recording gap*).

## Why This Exists
During the `c369901` clean-room variance investigation (`212632` vs `220614`), the run directories did not record the SHA-256 digest of `cleanroom-node-run.sh` (or the execution geometry). Proving that the 23–24 failures were caused by runner v3 geometry (`sys.path[0]` pointing at the work directory and `TMPDIR` nested inside it — fixed in v4) required manual node-side archaeology.

`scripts/cleanroom_provenance.py` closes that gap with a zero-dependency, `INTAKE #21`-compliant CLI that stamps runner provenance into both `driver.log` and `result.json` at launch and compares any two run directories deterministically.

## Recorded Fields

### 1. `driver.log` (append-only line)
```text
CLEANROOM_PROVENANCE runner=cleanroom-node-run.sh runner_sha256=<64-hex> runner_bytes=<N> commit=<sha> node=<node_id> geometry_ok=true recorded_at=2027-01-01T19:00:00Z
```

### 2. `result.json` (atomic merge)
Preserves all existing test keys (`ran`, `skipped`, `failures`, `errors`, `wall_s`) and adds:
- `runner_sha256`: top-level 64-char SHA-256 hex digest of `cleanroom-node-run.sh`
- `runner_provenance`: structured object containing `schema_version`, `runner_name`, `runner_path`, `runner_sha256`, `runner_bytes`, `driver_name`, `driver_sha256`, `commit_sha`, `node_id`, `recorded_at_utc`, and `geometry` (`tmpdir_outside_workdir`, `sys_path_isolated`, `geometry_ok`, `hazards`, `python_version`).

## Drop-In Integration (`seeker7` `cleanroom-gate.sh`)
At launch in `cleanroom-gate.sh` (right after creating `$RUN_DIR`):
```bash
python3 scripts/cleanroom_provenance.py stamp \
  --run-dir "$RUN_DIR" \
  --runner "$TOOLS_DIR/cleanroom-node-run.sh" \
  --driver "$TOOLS_DIR/cleanroom-gate.sh" \
  --commit "$COMMIT_SHA" \
  --node "$TARGET_NODE" \
  --work-dir "$NODE_WORK_DIR" \
  --tmpdir "$NODE_TMPDIR"
```
Exit code `2` signals a v3-class geometry hazard (`tmpdir_inside_workdir` or `sys_path_0_in_workdir`) before the suite even starts.

To classify variance between two clean-room runs on the same commit:
```bash
python3 scripts/cleanroom_provenance.py compare --run-a "$RUN_A" --run-b "$RUN_B" --json
```
Verdicts: `SAME_RUNNER_CLEAN` (exit `0`), `RUNNER_DRIFT`, `GEOMETRY_DEFECT`, `LOG_JSON_MISMATCH`, or `PROVENANCE_MISSING` (exit `2`).
