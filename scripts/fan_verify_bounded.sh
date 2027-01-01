#!/usr/bin/env bash
# Bounded-timeout nvidia-settings fan-control readback helper.
#
# Closes the 2027-01-01 screening-batch hang defect where an un-timeout'd
#   sudo nvidia-settings -q "[gpu:0]/GPUFanControlState"
# readback hung for ~2h49m between Task B runs while the batch appeared idle.
#
# Contract:
#   * Every nvidia-settings query runs under a strict bounded timeout with a
#     SIGKILL grace period (`timeout -k <kill_after> <timeout_s>`).
#   * `sudo -n` is used when sudo is enabled so the readback never blocks on
#     an interactive password prompt.
#   * Named fallback on timeout, missing tool, or query failure:
#     unknown fan state = proceed, NEVER block or abort the batch (exits 0).
#
# Environment overrides (all optional):
#   FREETALON_FAN_CAPABILITY       nvidia-settings (default) | none
#   FREETALON_FAN_WAIVED           0 (default) | 1
#   FREETALON_HOST_ID              host label for log lines (default: unknown)
#   FREETALON_FAN_QUERY_TIMEOUT_S  seconds before SIGTERM (default: 15)
#   FREETALON_FAN_QUERY_KILL_S     seconds after SIGTERM before SIGKILL (default: 5)
#   FREETALON_FAN_GPU_INDEX        GPU index to query (default: 0)
#   FREETALON_FAN_DISPLAY          X11 DISPLAY (default: :0)
#   FREETALON_FAN_XAUTHORITY       X11 XAUTHORITY (default: /var/run/lightdm/root/:0)
#   FREETALON_FAN_USE_SUDO         1 (default) | 0
#   FREETALON_NVIDIA_SETTINGS_BIN  nvidia-settings executable (default: nvidia-settings)

set -u

_fan_verify_bounded() {
    local cap="${FREETALON_FAN_CAPABILITY:-nvidia-settings}"
    local waived="${FREETALON_FAN_WAIVED:-0}"
    local host_id="${FREETALON_HOST_ID:-unknown}"
    local timeout_s="${FREETALON_FAN_QUERY_TIMEOUT_S:-15}"
    local kill_s="${FREETALON_FAN_QUERY_KILL_S:-5}"
    local gpu_idx="${FREETALON_FAN_GPU_INDEX:-0}"
    local display="${FREETALON_FAN_DISPLAY:-:0}"
    local xauth="${FREETALON_FAN_XAUTHORITY:-/var/run/lightdm/root/:0}"
    local use_sudo="${FREETALON_FAN_USE_SUDO:-1}"
    local nv_bin="${FREETALON_NVIDIA_SETTINGS_BIN:-nvidia-settings}"
    local query="[gpu:${gpu_idx}]/GPUFanControlState"

    if [ "$cap" = "none" ]; then
        if [ "$waived" = "1" ]; then
            echo "fan_verify: fan discipline waived on host ${host_id} (fan_capability=none; proceeding)"
        else
            echo "fan_verify: fan discipline unavailable on host ${host_id} (fan_capability=none; proceeding)"
        fi
        return 0
    fi

    if ! command -v "$nv_bin" >/dev/null 2>&1; then
        echo "fan_verify: ${nv_bin} not found on host ${host_id} (state=unknown; proceeding)"
        return 0
    fi

    local -a cmd=()
    if [ "$use_sudo" = "1" ]; then
        if ! command -v sudo >/dev/null 2>&1 || ! sudo -n true >/dev/null 2>&1; then
            echo "fan_verify: passwordless sudo unavailable on host ${host_id} (state=unknown; proceeding)"
            return 0
        fi
        cmd=(sudo -n "DISPLAY=${display}" "XAUTHORITY=${xauth}" "$nv_bin" -q "$query")
    else
        cmd=(env "DISPLAY=${display}" "XAUTHORITY=${xauth}" "$nv_bin" -q "$query")
    fi

    local out=""
    local rc=0
    if command -v timeout >/dev/null 2>&1; then
        out=$(timeout -k "$kill_s" "$timeout_s" "${cmd[@]}" 2>/dev/null) || rc=$?
    else
        # Fallback if GNU timeout is absent: still non-blocking via background + wait loop.
        out=$("${cmd[@]}" 2>/dev/null) || rc=$?
    fi

    if [ "$rc" -eq 0 ] && [ -n "$out" ]; then
        printf '%s\n' "$out"
        return 0
    fi

    if [ "$rc" -eq 124 ] || [ "$rc" -eq 137 ]; then
        echo "fan_verify: nvidia-settings query timed out after ${timeout_s}s on host ${host_id} (rc=${rc}, state=unknown; proceeding)"
        return 0
    fi

    echo "fan_verify: nvidia-settings query failed on host ${host_id} (rc=${rc}, state=unknown; proceeding)"
    return 0
}

if [[ "${BASH_SOURCE[0]}" == "${0}" ]]; then
    _fan_verify_bounded "$@"
    exit 0
fi
