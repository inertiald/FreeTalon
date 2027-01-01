# Fan Set-Path Timeout & Process-Group Reaping Contract

## Context

During the 2027-01-01 `seeker7` Task B screening batches, two distinct `nvidia-settings` hang paths stalled batches while appearing idle:

1. **Readback (`-q`) path** (11:52 PT keeper run, ~2h49m stall) — addressed by `scripts/fan_verify_bounded.sh` and `freetalon/screening/thermal.py` (PR #69).
2. **Set (`-a`) path** (13:12 PT keeper run, `Task B fan set-path hang`) — `fan_apply()` in `scripts/screening_thermal.sh` invoked `set-gpu-fans.sh "$mode"` (which calls `nvidia-settings -a ...`) with no timeout and no child process-group teardown.

## Contract (`scripts/fan_apply_bounded.sh`)

`scripts/fan_apply_bounded.sh` is a standalone, sourceable, and directly executable drop-in helper for the fan **set path**:

1. **Bounded process-group execution (`start_new_session=True` + `os.killpg`):**
   - Runs either `FREETALON_FAN_CMD <mode>` (wrapping existing `set-gpu-fans.sh`) or direct `nvidia-settings -a` assignments in a dedicated session/process group.
   - Enforces `FREETALON_FAN_APPLY_TIMEOUT_S` (default `15s`) followed by `SIGTERM` -> `FREETALON_FAN_APPLY_KILL_S` (default `5s`) -> `SIGKILL` to the **entire process group**, ensuring hung `nvidia-settings` grandchildren spawned by a shell wrapper are never orphaned.
2. **Non-interactive `sudo -n`:**
   - Direct mode uses `sudo -n` when `FREETALON_FAN_USE_SUDO=1`, preventing hangs on password prompts.
3. **Named fallback (never stall or abort `pipefail` batches):**
   - On timeout (`rc=124`/`137`), missing binary (`rc=127`), unavailable `sudo`, or command error, emits a structured single-line diagnostic (or `--json` payload) and exits `0` (`proceed=true`) by default.
   - Callers that explicitly want a hard abort can opt in via `FREETALON_FAN_APPLY_STRICT=1`.
4. **Canonical mode validation:**
   - Accepts `auto`, `default` (`GPUFanControlState=0`), `max`, `full`, or integer `0..100` (`GPUFanControlState=1` + `GPUTargetFanSpeed=<pct>` across `FREETALON_FAN_INDICES`, default `0`).
   - Rejects invalid modes with exit code `2` before touching hardware.

## Integration Path

Once PR #55 (`scripts/screening_thermal.sh`), PR #69 (`scripts/fan_verify_bounded.sh`), and this PR land, `scripts/screening_thermal.sh` can delegate both `fan_apply` and `fan_verify` directly to `scripts/fan_apply_bounded.sh` and `scripts/fan_verify_bounded.sh` with zero duplicated timeout logic.
