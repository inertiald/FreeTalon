#!/bin/bash
# Screening driver common header (portability remediation slice S2).
#
# The per-launcher/driver adoption target for the S1 host profile: a
# shell driver or launcher sources THIS file (instead of hardwiring
# /home/seeker paths and a hard-exported model name) and then uses the
# resolved FREETALON_* values plus the derived conveniences below.
#
#     . "$REPO/scripts/screening_driver_common.sh"
#     # or, for workspace launchers, the byte-identical workspace copy:
#     . "$WS/tools/screening_driver_common.sh"
#
# Resolution is exactly the S1 profile resolution (caller env >
# FREETALON_HOST_PROFILE file > seeker7 defaults, via
# screening_host_profile.sh, which lives beside this file). With no
# profile file and no caller environment, every resolved value is
# byte-identical to the legacy hardwired launchers -- pinned by
# tests/test_screening_s2_adoption.py.
#
# Slice S0 (GPU node vs remote Ollama) is NOT decided here: the Ollama
# URL/model are whatever the profile says; the fleet-node template
# keeps the model host a placeholder, exactly as S1 left it.
#
# Sourcing this file twice is harmless (all assignments are defaults).

_s2_common_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [ -f "$_s2_common_dir/screening_host_profile.sh" ]; then
    # shellcheck disable=SC1091
    . "$_s2_common_dir/screening_host_profile.sh"
else
    # Fallback: the S1 seeker7 defaults, inline (same values the S1
    # shell profile resolves when no config is present).
    export FREETALON_HOST_ID=${FREETALON_HOST_ID:-seeker7}
    export FREETALON_WS=${FREETALON_WS:-/home/seeker/freetalon-workspace}
    export FREETALON_REPO_ROOT=${FREETALON_REPO_ROOT:-/home/seeker/projects/FreeTalon}
    export FREETALON_CLONE_SOURCE=${FREETALON_CLONE_SOURCE:-$FREETALON_REPO_ROOT}
    export FREETALON_HELDOUT_DIR=${FREETALON_HELDOUT_DIR:-$FREETALON_WS/tools/heldout}
    export FREETALON_CRITIC_ENV=${FREETALON_CRITIC_ENV:-$FREETALON_WS/critic.env}
    export FREETALON_OLLAMA_BASE_URL=${FREETALON_OLLAMA_BASE_URL:-http://localhost:11434}
    export FREETALON_OLLAMA_MODEL=${FREETALON_OLLAMA_MODEL:-qwen3.8:27b}
    export FREETALON_FAN_CMD=${FREETALON_FAN_CMD:-$FREETALON_WS/tools/set-gpu-fans.sh}
    export FREETALON_GPU_PROBE_CMD=${FREETALON_GPU_PROBE_CMD:-nvidia-smi}
fi
unset _s2_common_dir

# Derived conveniences (all follow the resolved profile values).
export FREETALON_TOOLS_DIR=${FREETALON_TOOLS_DIR:-$FREETALON_WS/tools}
# BACKLOG #84: the venv python lives in the CLONE SOURCE checkout
# (it must exist before any exam worktree is cloned); on seeker7 the
# clone source resolves to the repo root, so this is unchanged there.
export FREETALON_VENV_PYTHON=${FREETALON_VENV_PYTHON:-$FREETALON_CLONE_SOURCE/.venv/bin/python}

gpu_probe() { $FREETALON_GPU_PROBE_CMD "$@"; }

# S4 thermal/GPU layer: source the capability-declaring thermal twin
# when it lives beside this header (repo or workspace copy). It adds
# gpu_temp / gpu_power_limit / fan_apply / fan_verify /
# fan_discipline_state; fan_verify replaces the legacy fan-verify line
# that called nvidia-settings directly in the launchers. The S1/S2
# resolution dump below is unchanged (pinned byte-identical).
_s4_common_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [ -f "$_s4_common_dir/screening_thermal.sh" ]; then
    # shellcheck disable=SC1091
    . "$_s4_common_dir/screening_thermal.sh"
fi
unset _s4_common_dir

# Dry resolution dump: the resolved profile as KEY=VALUE lines.
# Executes nothing, contacts no Ollama/GPU. Used to diff profile
# resolution against the legacy hardwired values.
screening_resolution_dump() {
    echo "FREETALON_HOST_ID=$FREETALON_HOST_ID"
    echo "FREETALON_WS=$FREETALON_WS"
    echo "FREETALON_REPO_ROOT=$FREETALON_REPO_ROOT"
    echo "FREETALON_HELDOUT_DIR=$FREETALON_HELDOUT_DIR"
    echo "FREETALON_CRITIC_ENV=$FREETALON_CRITIC_ENV"
    echo "FREETALON_OLLAMA_BASE_URL=$FREETALON_OLLAMA_BASE_URL"
    echo "FREETALON_OLLAMA_MODEL=$FREETALON_OLLAMA_MODEL"
    echo "FREETALON_FAN_CMD=$FREETALON_FAN_CMD"
    echo "FREETALON_GPU_PROBE_CMD=$FREETALON_GPU_PROBE_CMD"
    echo "FREETALON_TOOLS_DIR=$FREETALON_TOOLS_DIR"
    echo "FREETALON_VENV_PYTHON=$FREETALON_VENV_PYTHON"
}

if [ "${FREETALON_DRY_RUN:-0}" = "1" ] && [ "${BASH_SOURCE[0]}" != "$0" ]; then
    : # sourced by a launcher: the launcher decides when to dump/exit
fi
