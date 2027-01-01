#!/usr/bin/env bash
# Bounded-timeout nvidia-settings fan-control set-path helper.
#
# Closes the 2027-01-01 Task B screening-batch hang on the fan SET path
# (`set-gpu-fans.sh` / `nvidia-settings -a`), complementing
# `scripts/fan_verify_bounded.sh` (which bounds the `-q` readback path).
#
# Contract:
#   * Runs either the configured `FREETALON_FAN_CMD` wrapper (e.g.
#     `set-gpu-fans.sh <mode>`) OR direct `nvidia-settings -a` commands
#     inside an isolated process group under a strict bounded timeout with
#     a SIGKILL grace period (`timeout -k <kill_s> <timeout_s>`).
#   * On timeout, tears down the entire child process group so a hung
#     `nvidia-settings` subprocess spawned by a wrapper script is never
#     left orphaned.
#   * Uses `sudo -n` when sudo is enabled so it never blocks on an
#     interactive password prompt.
#   * Named fallback on timeout, missing tool, or failure:
#     logs a structured line and exits 0 by default (`proceed=true`) so
#     `bash -euo pipefail` screening wrappers never hang or abort a batch.
#     Set `FREETALON_FAN_APPLY_STRICT=1` to exit non-zero on failure.
#
# Usage:
#   scripts/fan_apply_bounded.sh [--json] [--direct] <mode>
#   # or source and call: fan_apply_bounded [--json] [--direct] <mode>
#
# Supported modes:
#   auto | default     -> GPUFanControlState=0
#   max | full | 100   -> GPUFanControlState=1, GPUTargetFanSpeed=100
#   <0..100>           -> GPUFanControlState=1, GPUTargetFanSpeed=<pct>
#
# Environment overrides (all optional):
#   FREETALON_FAN_CAPABILITY       nvidia-settings (default) | none
#   FREETALON_FAN_WAIVED           0 (default) | 1
#   FREETALON_HOST_ID              host label for log lines (default: unknown)
#   FREETALON_FAN_CMD              optional wrapper script path (e.g. set-gpu-fans.sh)
#   FREETALON_FAN_APPLY_TIMEOUT_S  seconds before SIGTERM (default: 15)
#   FREETALON_FAN_APPLY_KILL_S     seconds after SIGTERM before SIGKILL (default: 5)
#   FREETALON_FAN_APPLY_STRICT     0 (default, named fallback rc=0) | 1 (propagate rc)
#   FREETALON_FAN_GPU_INDEX        GPU index for direct mode (default: 0)
#   FREETALON_FAN_INDICES          comma-separated fan indices for direct mode (default: 0)
#   FREETALON_FAN_DISPLAY          X11 DISPLAY for direct mode (default: :0)
#   FREETALON_FAN_XAUTHORITY       X11 XAUTHORITY for direct mode (default: /var/run/lightdm/root/:0)
#   FREETALON_FAN_USE_SUDO         1 (default) | 0 (direct mode)
#   FREETALON_NVIDIA_SETTINGS_BIN  nvidia-settings executable (default: nvidia-settings)

set -u

_fan_apply_now_ms() {
    python3 -c 'import time; print(int(time.monotonic() * 1000))' 2>/dev/null || echo 0
}

_fan_apply_emit() {
    local json_mode="$1"
    local mode="$2"
    local status="$3"
    local rc="$4"
    local elapsed_ms="$5"
    local proceed="$6"
    local host_id="$7"
    local detail="$8"

    if [ "$json_mode" = "1" ]; then
        python3 - "$mode" "$status" "$rc" "$elapsed_ms" "$proceed" "$host_id" "$detail" <<'PY'
import json, sys
mode, status, rc, elapsed_ms, proceed, host_id, detail = sys.argv[1:8]
print(json.dumps({
    "mode": mode,
    "status": status,
    "rc": int(rc),
    "elapsed_ms": int(elapsed_ms),
    "proceed": proceed == "true",
    "host_id": host_id,
    "detail": detail,
}, sort_keys=True))
PY
    else
        echo "fan_apply: ${detail} (host=${host_id}, mode=${mode}, status=${status}, rc=${rc}, elapsed_ms=${elapsed_ms}, proceed=${proceed})"
    fi
}

_fan_apply_validate_mode() {
    local raw="$1"
    case "$raw" in
        auto|default)
            printf 'auto\n'
            return 0
            ;;
        max|full)
            printf '100\n'
            return 0
            ;;
        *)
            if [[ "$raw" =~ ^[0-9]+$ ]] && [ "$raw" -ge 0 ] && [ "$raw" -le 100 ]; then
                printf '%s\n' "$raw"
                return 0
            fi
            return 2
            ;;
    esac
}

# Run a command in its own process group with a strict timeout + SIGKILL grace.
# Uses Python subprocess.Popen(start_new_session=True) + os.killpg so any
# grandchildren (e.g. nvidia-settings spawned by set-gpu-fans.sh) are reaped
# cleanly on timeout regardless of GNU timeout version/flags.
_fan_apply_run_pgroup_bounded() {
    local timeout_s="$1"
    local kill_s="$2"
    shift 2
    python3 - "$timeout_s" "$kill_s" "$@" <<'PY'
import os, signal, subprocess, sys, time

timeout_s = float(sys.argv[1])
kill_s = float(sys.argv[2])
cmd = sys.argv[3:]

try:
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
except FileNotFoundError:
    sys.exit(127)
except PermissionError:
    sys.exit(126)

try:
    out, err = proc.communicate(timeout=timeout_s)
    if out:
        sys.stdout.buffer.write(out)
        sys.stdout.buffer.flush()
    sys.exit(proc.returncode if proc.returncode is not None else 1)
except subprocess.TimeoutExpired:
    pgid = proc.pid
    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    deadline = time.monotonic() + max(0.05, kill_s)
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            break
        time.sleep(0.05)
    if proc.poll() is None:
        try:
            os.killpg(pgid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            pass
        sys.exit(137)
    # Reap any lingering grandchildren in the process group even if leader exited on SIGTERM
    try:
        os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    sys.exit(124)
PY
}

fan_apply_bounded() {
    local json_mode="0"
    local force_direct="0"
    local mode=""

    while [ $# -gt 0 ]; do
        case "$1" in
            --json)
                json_mode="1"
                shift
                ;;
            --direct)
                force_direct="1"
                shift
                ;;
            --help|-h)
                echo "Usage: fan_apply_bounded [--json] [--direct] <auto|default|max|full|0..100>"
                return 0
                ;;
            --)
                shift
                break
                ;;
            -*)
                echo "fan_apply: unknown flag: $1" >&2
                return 2
                ;;
            *)
                if [ -z "$mode" ]; then
                    mode="$1"
                else
                    echo "fan_apply: unexpected extra argument: $1" >&2
                    return 2
                fi
                shift
                ;;
        esac
    done

    if [ -z "$mode" ] && [ $# -gt 0 ]; then
        mode="$1"
    fi
    if [ -z "$mode" ]; then
        mode="auto"
    fi

    local normalized=""
    if ! normalized=$(_fan_apply_validate_mode "$mode"); then
        echo "fan_apply: invalid fan mode '${mode}' (expected auto, default, max, full, or 0..100)" >&2
        return 2
    fi

    local cap="${FREETALON_FAN_CAPABILITY:-nvidia-settings}"
    local waived="${FREETALON_FAN_WAIVED:-0}"
    local host_id="${FREETALON_HOST_ID:-unknown}"
    local timeout_s="${FREETALON_FAN_APPLY_TIMEOUT_S:-15}"
    local kill_s="${FREETALON_FAN_APPLY_KILL_S:-5}"
    local strict="${FREETALON_FAN_APPLY_STRICT:-0}"
    local fan_cmd="${FREETALON_FAN_CMD:-}"
    local gpu_idx="${FREETALON_FAN_GPU_INDEX:-0}"
    local fan_indices="${FREETALON_FAN_INDICES:-0}"
    local display="${FREETALON_FAN_DISPLAY:-:0}"
    local xauth="${FREETALON_FAN_XAUTHORITY:-/var/run/lightdm/root/:0}"
    local use_sudo="${FREETALON_FAN_USE_SUDO:-1}"
    local nv_bin="${FREETALON_NVIDIA_SETTINGS_BIN:-nvidia-settings}"

    local start_ms end_ms elapsed_ms
    start_ms=$(_fan_apply_now_ms)

    if [ "$cap" = "none" ]; then
        end_ms=$(_fan_apply_now_ms)
        elapsed_ms=$((end_ms - start_ms))
        if [ "$waived" = "1" ]; then
            _fan_apply_emit "$json_mode" "$mode" "waived" 0 "$elapsed_ms" "true" "$host_id" "fan discipline waived (fan_capability=none)"
        else
            _fan_apply_emit "$json_mode" "$mode" "unavailable" 0 "$elapsed_ms" "true" "$host_id" "fan discipline unavailable (fan_capability=none)"
        fi
        return 0
    fi

    local -a cmd=()
    if [ "$force_direct" = "0" ] && [ -n "$fan_cmd" ]; then
        if [ ! -x "$fan_cmd" ] && ! command -v "$fan_cmd" >/dev/null 2>&1; then
            end_ms=$(_fan_apply_now_ms)
            elapsed_ms=$((end_ms - start_ms))
            local proceed="true"
            local ret=0
            if [ "$strict" = "1" ]; then proceed="false"; ret=127; fi
            _fan_apply_emit "$json_mode" "$mode" "unavailable" 127 "$elapsed_ms" "$proceed" "$host_id" "fan wrapper '${fan_cmd}' not executable"
            return "$ret"
        fi
        cmd=("$fan_cmd" "$mode")
    else
        if ! command -v "$nv_bin" >/dev/null 2>&1; then
            end_ms=$(_fan_apply_now_ms)
            elapsed_ms=$((end_ms - start_ms))
            local proceed="true"
            local ret=0
            if [ "$strict" = "1" ]; then proceed="false"; ret=127; fi
            _fan_apply_emit "$json_mode" "$mode" "unavailable" 127 "$elapsed_ms" "$proceed" "$host_id" "${nv_bin} not found"
            return "$ret"
        fi

        if [ "$use_sudo" = "1" ]; then
            if ! command -v sudo >/dev/null 2>&1 || ! sudo -n true >/dev/null 2>&1; then
                end_ms=$(_fan_apply_now_ms)
                elapsed_ms=$((end_ms - start_ms))
                local proceed="true"
                local ret=0
                if [ "$strict" = "1" ]; then proceed="false"; ret=1; fi
                _fan_apply_emit "$json_mode" "$mode" "unavailable" 1 "$elapsed_ms" "$proceed" "$host_id" "passwordless sudo unavailable"
                return "$ret"
            fi
            cmd=(sudo -n "DISPLAY=${display}" "XAUTHORITY=${xauth}" "$nv_bin")
        else
            cmd=(env "DISPLAY=${display}" "XAUTHORITY=${xauth}" "$nv_bin")
        fi

        if [ "$normalized" = "auto" ]; then
            cmd+=(-a "[gpu:${gpu_idx}]/GPUFanControlState=0")
        else
            cmd+=(-a "[gpu:${gpu_idx}]/GPUFanControlState=1")
            local IFS=','
            local fidx
            for fidx in $fan_indices; do
                fidx="${fidx// /}"
                if [ -n "$fidx" ]; then
                    cmd+=(-a "[fan:${fidx}]/GPUTargetFanSpeed=${normalized}")
                fi
            done
        fi
    fi

    local rc=0
    _fan_apply_run_pgroup_bounded "$timeout_s" "$kill_s" "${cmd[@]}" >/dev/null || rc=$?

    end_ms=$(_fan_apply_now_ms)
    elapsed_ms=$((end_ms - start_ms))
    if [ "$elapsed_ms" -lt 0 ]; then elapsed_ms=0; fi

    if [ "$rc" -eq 0 ]; then
        _fan_apply_emit "$json_mode" "$mode" "applied" 0 "$elapsed_ms" "true" "$host_id" "fan mode applied"
        return 0
    fi

    local status="failed"
    local detail="fan set command failed"
    if [ "$rc" -eq 124 ] || [ "$rc" -eq 137 ]; then
        status="timed_out"
        detail="fan set command timed out after ${timeout_s}s and process group was reaped"
    fi

    if [ "$strict" = "1" ]; then
        _fan_apply_emit "$json_mode" "$mode" "$status" "$rc" "$elapsed_ms" "false" "$host_id" "$detail"
        return "$rc"
    fi

    _fan_apply_emit "$json_mode" "$mode" "$status" "$rc" "$elapsed_ms" "true" "$host_id" "${detail}; proceeding with unverified fan state"
    return 0
}

if [[ "${BASH_SOURCE[0]}" == "${0}" ]]; then
    fan_apply_bounded "$@"
    exit $?
fi
