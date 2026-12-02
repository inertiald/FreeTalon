#!/bin/bash
# Screening host profile (portability remediation slice S1).
#
# Source this from a held-out launcher BEFORE it resolves any paths:
#     . "$(dirname "$0")/screening_host_profile.sh"
# or point FREETALON_REPO_ROOT at a checkout and source by path.
#
# Resolution order, highest precedence first:
#   1. caller environment (the existing FREETALON_* seams),
#   2. the profile file named by FREETALON_HOST_PROFILE (a KEY=VALUE
#      env file; see scripts/screening_profiles/ for templates),
#   3. the seeker7 defaults below.
#
# With no profile file and no caller environment, every value resolved
# here is exactly what the launchers hard-coded before this slice --
# including the model, which is now an override-able default instead of
# the unconditional export the audit flagged at run_heldout.sh:24.
#
# Run directly with --print to see the resolved profile (KEY=VALUE
# lines, nothing executed, no Ollama/GPU contact):
#     scripts/screening_host_profile.sh --print

# A profile file supplies DEFAULTS only: values already in the caller
# environment win, so snapshot them before sourcing the profile.
_freetalon_profile_pre=""
if [ -n "${FREETALON_HOST_PROFILE:-}" ] && [ -f "$FREETALON_HOST_PROFILE" ]; then
    for _k in FREETALON_HOST_ID FREETALON_WS FREETALON_REPO_ROOT \
              FREETALON_CLONE_SOURCE \
              FREETALON_HELDOUT_DIR FREETALON_CRITIC_ENV \
              FREETALON_OLLAMA_BASE_URL FREETALON_OLLAMA_MODEL \
              FREETALON_FAN_CMD FREETALON_GPU_PROBE_CMD; do
        if [ -n "${!_k:-}" ]; then
            _freetalon_profile_pre="$_freetalon_profile_pre $_k=${!_k}"
        fi
    done
    # shellcheck disable=SC1090
    . "$FREETALON_HOST_PROFILE"
    for _pair in $_freetalon_profile_pre; do
        export "${_pair%%=*}=${_pair#*=}"
    done
    unset _k _pair _freetalon_profile_pre
fi

export FREETALON_HOST_ID=${FREETALON_HOST_ID:-seeker7}
export FREETALON_WS=${FREETALON_WS:-/home/seeker/freetalon-workspace}
export FREETALON_REPO_ROOT=${FREETALON_REPO_ROOT:-/home/seeker/projects/FreeTalon}
# BACKLOG #84: clone source is separate from the grounding root
# (FREETALON_REPO_ROOT). Default: the resolved repo root, so a fleet
# profile pointing FREETALON_REPO_ROOT at the node's own checkout
# clones from that checkout; an explicit FREETALON_CLONE_SOURCE wins.
# Kept out of --print, whose nine lines are pinned by the S1 tests.
export FREETALON_CLONE_SOURCE=${FREETALON_CLONE_SOURCE:-$FREETALON_REPO_ROOT}
export FREETALON_HELDOUT_DIR=${FREETALON_HELDOUT_DIR:-$FREETALON_WS/tools/heldout}
export FREETALON_CRITIC_ENV=${FREETALON_CRITIC_ENV:-$FREETALON_WS/critic.env}
export FREETALON_OLLAMA_BASE_URL=${FREETALON_OLLAMA_BASE_URL:-http://localhost:11434}
export FREETALON_OLLAMA_MODEL=${FREETALON_OLLAMA_MODEL:-qwen3.8:27b}
export FREETALON_FAN_CMD=${FREETALON_FAN_CMD:-$FREETALON_WS/tools/set-gpu-fans.sh}
export FREETALON_GPU_PROBE_CMD=${FREETALON_GPU_PROBE_CMD:-nvidia-smi}

# Thermal/GPU layer defaults (slice S4; see screening_thermal.sh).
# Declared here so any launcher sourcing this profile carries the
# capability + policy values; deliberately NOT added to --print,
# whose nine lines are pinned byte-identical by the S1 tests.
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
# Junction guard defaults (2026-12-01): the seeker7 junction source
# is the gputemps one-shot JSON probe (the MMIO sensor reader run
# once per sample; see thermal.py's probe_junction for why one-shot
# replaced the long-lived PTY reader). Also kept out of --print.
export FREETALON_THERMAL_JUNCTION_PAUSE_C=${FREETALON_THERMAL_JUNCTION_PAUSE_C:-100}
export FREETALON_THERMAL_JUNCTION_RESUME_C=${FREETALON_THERMAL_JUNCTION_RESUME_C:-90}
export FREETALON_JUNCTION_PROBE_CMD=${FREETALON_JUNCTION_PROBE_CMD:-sudo -n /home/seeker/freetalon-workspace/tools/gputemps-build/gputemps --json --once}

if [ "${1:-}" = "--print" ]; then
    echo "FREETALON_HOST_ID=$FREETALON_HOST_ID"
    echo "FREETALON_WS=$FREETALON_WS"
    echo "FREETALON_REPO_ROOT=$FREETALON_REPO_ROOT"
    echo "FREETALON_HELDOUT_DIR=$FREETALON_HELDOUT_DIR"
    echo "FREETALON_CRITIC_ENV=$FREETALON_CRITIC_ENV"
    echo "FREETALON_OLLAMA_BASE_URL=$FREETALON_OLLAMA_BASE_URL"
    echo "FREETALON_OLLAMA_MODEL=$FREETALON_OLLAMA_MODEL"
    echo "FREETALON_FAN_CMD=$FREETALON_FAN_CMD"
    echo "FREETALON_GPU_PROBE_CMD=$FREETALON_GPU_PROBE_CMD"
fi
