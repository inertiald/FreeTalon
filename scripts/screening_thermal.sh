#!/bin/bash
# Screening thermal/GPU layer (portability remediation slice S4).
#
# The shell twin of freetalon/screening/thermal.py: ONE capability-
# declaring thermal layer for the screening launchers, driven by the
# S1 host profile. It replaces the seeker7-hardwired thermal lines the
# 2026-11-30 audit flagged (category A):
#   * the launchers' fan-verify line calling nvidia-settings directly
#     (run_heldout.sh:40) -- now fan_verify() below;
#   * nvidia-smi-shaped probe calls scattered through launchers and
#     monitors -- now gpu_temp() / gpu_power_limit();
#   * the thermal thresholds duplicated across four monitors -- now
#     the FREETALON_THERMAL_* values below, as data.
#
# Capabilities are declared, never presumed:
#   FREETALON_GPU_CAPABILITY   nvidia (default) | none
#   FREETALON_FAN_CAPABILITY   nvidia-settings (default) | none
#   FREETALON_FAN_WAIVED       0 (default) | 1 -- the fan discipline is
#                              explicitly waived for this host and the
#                              waiver is what gets logged/recorded.
# A host with no GPU resolves cleanly: gpu_temp prints nothing and
# returns 0, fan_apply/fan_verify log the waived/unavailable state and
# return 0. Slice S0 (GPU node vs remote Ollama) is NOT decided here.
#
# Source AFTER screening_host_profile.sh (or via
# screening_driver_common.sh, which sources both):
#     . "$REPO/scripts/screening_thermal.sh"
# Run directly with --print for the resolved thermal layer (nothing
# executed against the GPU; the probe values are capability echoes).

_FREETALON_THERMAL_SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Thermal defaults: exactly the legacy seeker7 discipline.
export FREETALON_GPU_CAPABILITY=${FREETALON_GPU_CAPABILITY:-nvidia}
export FREETALON_FAN_CAPABILITY=${FREETALON_FAN_CAPABILITY:-nvidia-settings}
export FREETALON_FAN_WAIVED=${FREETALON_FAN_WAIVED:-0}
export FREETALON_EXPECTED_POWER_LIMIT_W=${FREETALON_EXPECTED_POWER_LIMIT_W:-300.00}
export FREETALON_THERMAL_PAUSE_C=${FREETALON_THERMAL_PAUSE_C:-85}
export FREETALON_THERMAL_RESUME_C=${FREETALON_THERMAL_RESUME_C:-78}
export FREETALON_THERMAL_KILL_C=${FREETALON_THERMAL_KILL_C:-90}
export FREETALON_THERMAL_KILL_SAMPLES=${FREETALON_THERMAL_KILL_SAMPLES:-3}
export FREETALON_THERMAL_BLIND_SAMPLES=${FREETALON_THERMAL_BLIND_SAMPLES:-3}
export FREETALON_THERMAL_PREFLIGHT_MAX_C=${FREETALON_THERMAL_PREFLIGHT_MAX_C:-70}
# Junction guard (2026-12-01, Pat-approved): pause at GDDR6X junction
# >=100C, resume below 90C, alongside the core guard above. The
# junction source is a ONE-SHOT probe command (gputemps --json --once
# on seeker7, declared by the host profile); empty declares no
# junction source and gpu_junction_temp prints nothing. One-shot is
# deliberate: the long-lived PTY reader this replaces exited after
# its first frame in four consecutive batches (SIGHUP on stdin EOF).
export FREETALON_THERMAL_JUNCTION_PAUSE_C=${FREETALON_THERMAL_JUNCTION_PAUSE_C:-100}
export FREETALON_THERMAL_JUNCTION_RESUME_C=${FREETALON_THERMAL_JUNCTION_RESUME_C:-90}
export FREETALON_JUNCTION_PROBE_CMD=${FREETALON_JUNCTION_PROBE_CMD:-}
export FREETALON_THERMAL_COOLDOWN_MAX_S=${FREETALON_THERMAL_COOLDOWN_MAX_S:-300}
export FREETALON_THERMAL_COOLDOWN_POLL_S=${FREETALON_THERMAL_COOLDOWN_POLL_S:-10}

# _thermal_parse_number <raw_output>: print the first line if and only
# if it is a finite non-negative decimal number (e.g. "64", "300.00").
# Rejects nvidia-smi NVML mismatch banners, "[N/A]", "NaN", "inf", and
# any other non-numeric error text so callers never treat an error
# string as a parseable sensor reading.
_thermal_parse_number() {
    local raw="${1:-}" first=""
    IFS= read -r first <<< "$raw" || true
    # Strip leading/trailing whitespace without spawning subprocesses.
    first="${first#"${first%%[![:space:]]*}"}"
    first="${first%"${first##*[![:space:]]}"}"
    if [[ "$first" =~ ^[0-9]+(\.[0-9]+)?$ ]]; then
        printf '%s\n' "$first"
        return 0
    fi
    return 1
}

# gpu_temp: print the GPU temperature (C, integer or float as probed),
# or nothing when this host has no GPU, the probe is absent, or the
# probe fails / emits non-numeric text (e.g. NVML driver/library
# version mismatch on stdout). rc=0 in every non-error case: "no GPU"
# and "unknown temp" are first-class states, never a raw error string.
gpu_temp() {
    if [ "$FREETALON_GPU_CAPABILITY" = "none" ]; then return 0; fi
    local probe="${FREETALON_GPU_PROBE_CMD:-nvidia-smi}" out=""
    if ! command -v "$probe" >/dev/null 2>&1; then return 0; fi
    out=$("$probe" --query-gpu=temperature.gpu --format=csv,noheader,nounits 2>/dev/null) || return 0
    _thermal_parse_number "$out" || true
    return 0
}

# gpu_junction_temp: print the GDDR6X junction temperature (C) from
# the declared one-shot junction probe, or nothing when this host
# declares no junction source / the probe fails. The probe's stdout
# is gputemps-style JSON ({"gpus":[{"junction":58,...}]}) or a bare
# number. rc=0 in every non-error case: "no junction source" is a
# first-class state the caller records, never a silent zero.
gpu_junction_temp() {
    if [ "$FREETALON_GPU_CAPABILITY" = "none" ]; then return 0; fi
    if [ -z "${FREETALON_JUNCTION_PROBE_CMD:-}" ]; then return 0; fi
    local out
    out=$($FREETALON_JUNCTION_PROBE_CMD 2>/dev/null) || return 0
    if [ -z "$out" ]; then return 0; fi
    printf '%s' "$out" | python3 -c '
import json, math, sys
text = sys.stdin.read().strip()
if not text:
    raise SystemExit(0)
try:
    v = float(text.splitlines()[0].strip())
    if math.isfinite(v) and v >= 0:
        print(int(v))
    raise SystemExit(0)
except ValueError:
    pass
try:
    payload = json.loads(text)
    value = (payload.get("gpus") or [{}])[0].get("junction")
    if value is not None:
        v = float(value)
        if math.isfinite(v) and v >= 0:
            print(int(v))
except Exception:
    pass
' 2>/dev/null || true
}

# gpu_power_limit: print the configured power limit (W), or nothing
# under the same no-GPU / non-numeric-output rules as gpu_temp.
gpu_power_limit() {
    if [ "$FREETALON_GPU_CAPABILITY" = "none" ]; then return 0; fi
    local probe="${FREETALON_GPU_PROBE_CMD:-nvidia-smi}" out=""
    if ! command -v "$probe" >/dev/null 2>&1; then return 0; fi
    out=$("$probe" --query-gpu=power.limit --format=csv,noheader,nounits 2>/dev/null) || return 0
    _thermal_parse_number "$out" || true
    return 0
}

# gpu_wait_cooldown [target_c] [max_wait_s] [poll_s] [max_unknown_polls]:
# Bounded preflight cooldown helper for screening batch wrappers.
# Treats nvidia-smi failures / NVML mismatch strings as unknown-temp
# with a bounded blind-poll cap so wrappers never stall for 30+ minutes
# when GPU telemetry is unavailable.
# Exit codes:
#   0  ready (temp <= target_c, or host declares FREETALON_GPU_CAPABILITY=none)
#   1  timed out while GPU remained measurably above target_c
#   2  sensor blind (consecutive unknown readings reached max_unknown_polls)
gpu_wait_cooldown() {
    local target_c="${1:-$FREETALON_THERMAL_PREFLIGHT_MAX_C}"
    local max_wait_s="${2:-$FREETALON_THERMAL_COOLDOWN_MAX_S}"
    local poll_s="${3:-$FREETALON_THERMAL_COOLDOWN_POLL_S}"
    local max_unknown="${4:-$FREETALON_THERMAL_BLIND_SAMPLES}"
    local sleep_cmd="${FREETALON_THERMAL_SLEEP_CMD:-sleep}"

    if [ "$FREETALON_GPU_CAPABILITY" = "none" ]; then
        echo "gpu_wait_cooldown: no GPU declared; skipping cooldown"
        return 0
    fi
    if [ "$poll_s" -le 0 ] 2>/dev/null; then poll_s=1; fi
    if [ "$max_unknown" -le 0 ] 2>/dev/null; then max_unknown=1; fi

    local elapsed_s=0 unknown_streak=0 temp="" last_temp=""
    while true; do
        temp=$(gpu_temp)
        if [ -n "$temp" ]; then
            unknown_streak=0
            last_temp="$temp"
            if awk -v t="$temp" -v lim="$target_c" 'BEGIN { exit !(t <= lim) }'; then
                echo "gpu_wait_cooldown: ready (temp=${temp}C <= ${target_c}C, elapsed=${elapsed_s}s)"
                return 0
            fi
        else
            unknown_streak=$((unknown_streak + 1))
            if [ "$unknown_streak" -ge "$max_unknown" ]; then
                echo "gpu_wait_cooldown: sensor blind after ${unknown_streak} consecutive unknown readings (elapsed=${elapsed_s}s); stopping bounded wait"
                return 2
            fi
        fi

        if [ "$elapsed_s" -ge "$max_wait_s" ]; then
            if [ -n "$last_temp" ]; then
                echo "gpu_wait_cooldown: timeout after ${elapsed_s}s (last_temp=${last_temp}C > ${target_c}C)"
                return 1
            fi
            echo "gpu_wait_cooldown: sensor blind timeout after ${elapsed_s}s"
            return 2
        fi

        "$sleep_cmd" "$poll_s"
        elapsed_s=$((elapsed_s + poll_s))
    done
}

# fan_discipline_state: applied | waived | unavailable (for run records).
fan_discipline_state() {
    if [ "$FREETALON_FAN_CAPABILITY" != "none" ]; then echo applied; return 0; fi
    if [ "$FREETALON_FAN_WAIVED" = "1" ]; then echo waived; return 0; fi
    echo unavailable
}

# fan_apply <mode>: set fans via scripts/fan_apply_bounded.sh (strict
# process-group timeout + SIGKILL grace + named fallback) when this
# host has fan control; otherwise log the waived/unavailable state.
# Always rc=0 by default -- a GPU-less node resolves cleanly and a
# hung set-gpu-fans.sh / nvidia-settings subprocess is reaped rather
# than stalling a screening batch. Set FREETALON_FAN_APPLY_STRICT=1
# to propagate non-zero failures.
fan_apply() {
    local mode="${1:-auto}" state
    state=$(fan_discipline_state)
    if [ "$state" != "applied" ]; then
        echo "fan_apply: fan discipline $state on host ${FREETALON_HOST_ID:-unknown} (mode=$mode, fan_capability=$FREETALON_FAN_CAPABILITY)"
        return 0
    fi
    local fan_cmd
    if [ "${FREETALON_FAN_CMD+set}" = "set" ]; then
        fan_cmd="$FREETALON_FAN_CMD"
    else
        fan_cmd="${FREETALON_WS:-/home/seeker/freetalon-workspace}/tools/set-gpu-fans.sh"
    fi
    local helper="${_FREETALON_THERMAL_SCRIPT_DIR}/fan_apply_bounded.sh"
    if [ -r "$helper" ]; then
        FREETALON_FAN_CMD="$fan_cmd" bash "$helper" "$mode"
        return $?
    fi
    local timeout_s="${FREETALON_FAN_APPLY_TIMEOUT_S:-15}"
    local kill_s="${FREETALON_FAN_APPLY_KILL_S:-5}"
    if [ -n "$fan_cmd" ] && command -v timeout >/dev/null 2>&1; then
        timeout -k "$kill_s" "$timeout_s" "$fan_cmd" "$mode" || \
            echo "fan_apply: bounded fan command failed or timed out (mode=$mode; proceeding)"
    elif [ -n "$fan_cmd" ]; then
        "$fan_cmd" "$mode" || \
            echo "fan_apply: fan command failed (mode=$mode; proceeding)"
    fi
    return 0
}

# fan_verify: bounded-timeout fan-control readback delegating to
# scripts/fan_verify_bounded.sh (strict timeout + SIGKILL grace +
# sudo -n + named fallback). Replaces the legacy unbounded
# nvidia-settings readback that could hang screening batches.
# Always rc=0.
fan_verify() {
    local state
    state=$(fan_discipline_state)
    if [ "$state" != "applied" ]; then
        echo "fan_verify: fan discipline $state on host ${FREETALON_HOST_ID:-unknown} (fan_capability=$FREETALON_FAN_CAPABILITY)"
        return 0
    fi
    local helper="${_FREETALON_THERMAL_SCRIPT_DIR}/fan_verify_bounded.sh"
    if [ -r "$helper" ]; then
        bash "$helper"
        return 0
    fi
    local timeout_s="${FREETALON_FAN_QUERY_TIMEOUT_S:-15}"
    local kill_s="${FREETALON_FAN_QUERY_KILL_S:-5}"
    if ! [[ "$timeout_s" =~ ^[0-9]+(\.[0-9]+)?$ ]]; then timeout_s=15; fi
    if ! [[ "$kill_s" =~ ^[0-9]+(\.[0-9]+)?$ ]]; then kill_s=5; fi
    local display="${FREETALON_FAN_DISPLAY:-:0}"
    local xauth="${FREETALON_FAN_XAUTHORITY:-/var/run/lightdm/root/:0}"
    if command -v nvidia-settings >/dev/null 2>&1 && sudo -n true >/dev/null 2>&1; then
        timeout -k $kill_s $timeout_s sudo -n "DISPLAY=${display}" "XAUTHORITY=${xauth}" nvidia-settings -q "[gpu:0]/GPUFanControlState" 2>/dev/null || \
            echo "fan_verify: nvidia-settings query unavailable or timed out; fan state unverified"
    else
        echo "fan_verify: fan control declared but nvidia-settings/sudo unavailable; fan state unverified"
    fi
    return 0
}

thermal_dump() {
    echo "FREETALON_GPU_CAPABILITY=$FREETALON_GPU_CAPABILITY"
    echo "FREETALON_FAN_CAPABILITY=$FREETALON_FAN_CAPABILITY"
    echo "FREETALON_FAN_WAIVED=$FREETALON_FAN_WAIVED"
    echo "FREETALON_EXPECTED_POWER_LIMIT_W=$FREETALON_EXPECTED_POWER_LIMIT_W"
    echo "FREETALON_THERMAL_PAUSE_C=$FREETALON_THERMAL_PAUSE_C"
    echo "FREETALON_THERMAL_RESUME_C=$FREETALON_THERMAL_RESUME_C"
    echo "FREETALON_THERMAL_KILL_C=$FREETALON_THERMAL_KILL_C"
    echo "FREETALON_THERMAL_KILL_SAMPLES=$FREETALON_THERMAL_KILL_SAMPLES"
    echo "FREETALON_THERMAL_BLIND_SAMPLES=$FREETALON_THERMAL_BLIND_SAMPLES"
    echo "FREETALON_THERMAL_PREFLIGHT_MAX_C=$FREETALON_THERMAL_PREFLIGHT_MAX_C"
    echo "FREETALON_THERMAL_JUNCTION_PAUSE_C=$FREETALON_THERMAL_JUNCTION_PAUSE_C"
    echo "FREETALON_THERMAL_JUNCTION_RESUME_C=$FREETALON_THERMAL_JUNCTION_RESUME_C"
    echo "FREETALON_JUNCTION_PROBE_CMD=$FREETALON_JUNCTION_PROBE_CMD"
    echo "FREETALON_FAN_DISCIPLINE=$(fan_discipline_state)"
}

if [ "${1:-}" = "--print" ] && [ "${BASH_SOURCE[0]}" = "$0" ]; then
    thermal_dump
fi