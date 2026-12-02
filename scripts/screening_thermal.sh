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

# gpu_temp: print the GPU temperature (C, integer or float as probed),
# or nothing when this host has no GPU / the probe is absent. rc=0 in
# every non-error case: "no GPU" is a first-class state, not a failure.
gpu_temp() {
    if [ "$FREETALON_GPU_CAPABILITY" = "none" ]; then return 0; fi
    if ! command -v "${FREETALON_GPU_PROBE_CMD:-nvidia-smi}" >/dev/null 2>&1; then return 0; fi
    "${FREETALON_GPU_PROBE_CMD:-nvidia-smi}" --query-gpu=temperature.gpu --format=csv,noheader,nounits 2>/dev/null || true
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
import json, sys
text = sys.stdin.read().strip()
if not text:
    raise SystemExit(0)
try:
    print(int(float(text.splitlines()[0].strip())))
    raise SystemExit(0)
except ValueError:
    pass
try:
    payload = json.loads(text)
    value = (payload.get("gpus") or [{}])[0].get("junction")
    if value is not None:
        print(int(float(value)))
except Exception:
    pass
' 2>/dev/null || true
}

# gpu_power_limit: print the configured power limit (W), or nothing
# under the same no-GPU rules as gpu_temp.
gpu_power_limit() {
    if [ "$FREETALON_GPU_CAPABILITY" = "none" ]; then return 0; fi
    if ! command -v "${FREETALON_GPU_PROBE_CMD:-nvidia-smi}" >/dev/null 2>&1; then return 0; fi
    "${FREETALON_GPU_PROBE_CMD:-nvidia-smi}" --query-gpu=power.limit --format=csv,noheader,nounits 2>/dev/null || true
}

# fan_discipline_state: applied | waived | unavailable (for run records).
fan_discipline_state() {
    if [ "$FREETALON_FAN_CAPABILITY" != "none" ]; then echo applied; return 0; fi
    if [ "$FREETALON_FAN_WAIVED" = "1" ]; then echo waived; return 0; fi
    echo unavailable
}

# fan_apply <mode>: set fans via the profile fan command when this
# host has fan control; otherwise log the waived/unavailable state.
# Always rc=0 -- a GPU-less node must resolve cleanly, and the state
# line is what a run record carries (never a silent assumption).
fan_apply() {
    local mode="${1:-auto}" state
    state=$(fan_discipline_state)
    if [ "$state" = "applied" ]; then
        ${FREETALON_FAN_CMD:-${FREETALON_WS:-/home/seeker/freetalon-workspace}/tools/set-gpu-fans.sh} "$mode"
        return $?
    fi
    echo "fan_apply: fan discipline $state on host ${FREETALON_HOST_ID:-unknown} (mode=$mode, fan_capability=$FREETALON_FAN_CAPABILITY)"
    return 0
}

# fan_verify: the S4 replacement for the legacy fan-verify line
#   sudo DISPLAY=:0 XAUTHORITY=... nvidia-settings -q "[gpu:0]/GPUFanControlState"
# which hardwired sudo + X11 + nvidia-settings into every launcher.
# With fan control, verify through nvidia-settings when available;
# without it, log the waived/unavailable state. Always rc=0.
fan_verify() {
    local state
    state=$(fan_discipline_state)
    if [ "$state" != "applied" ]; then
        echo "fan_verify: fan discipline $state on host ${FREETALON_HOST_ID:-unknown} (fan_capability=$FREETALON_FAN_CAPABILITY)"
        return 0
    fi
    if command -v nvidia-settings >/dev/null 2>&1 && sudo -n true >/dev/null 2>&1; then
        sudo DISPLAY=:0 XAUTHORITY=/var/run/lightdm/root/:0 nvidia-settings -q "[gpu:0]/GPUFanControlState" 2>/dev/null || \
            echo "fan_verify: nvidia-settings query unavailable; fan state unverified"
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
