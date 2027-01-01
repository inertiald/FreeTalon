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
    export FREETALON_OLLAMA_MODEL=${FREETALON_OLLAMA_MODEL:-bms2-s22}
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

# ---------------------------------------------------------------------------
# INTAKE #31: Screening batch-driver child-reaping & worktree-orphan guards.
#
# Prevents orphaned children (e.g., unittest discover sleeping in a deleted
# exam worktree or lingering ssh waiters) from outliving a completed or
# interrupted screening batch driver. All helpers are pure bash + /proc
# (with ps fallback), safe to double-source, and leave screening_resolution_dump
# untouched.
# ---------------------------------------------------------------------------

_screening_is_safe_pid() {
    local pid="${1:-}"
    [[ "$pid" =~ ^[0-9]+$ ]] && [ "$pid" -gt 1 ]
}

_screening_pid_alive() {
    local pid="${1:-}"
    _screening_is_safe_pid "$pid" || return 1
    if [ -r "/proc/$pid/stat" ]; then
        local stat_line after_comm state
        IFS= read -r stat_line < "/proc/$pid/stat" 2>/dev/null || return 1
        after_comm="${stat_line##*) }"
        state="${after_comm%% *}"
        [ "$state" != "Z" ] && [ "$state" != "X" ]
        return $?
    fi
    kill -0 "$pid" 2>/dev/null
}

# List all live non-zombie descendant PIDs of root_pid (default $$),
# deepest-first (post-order), one PID per line.
screening_list_descendants() {
    local root_pid="${1:-$$}"
    local exclude_pid="${2:-${BASHPID:-$$}}"
    local my_pid="${BASHPID:-$$}"
    _screening_is_safe_pid "$root_pid" || return 1

    local -A children_map=()
    local stat_file pid stat_line after_comm state ppid

    if [ -d /proc ]; then
        for stat_file in /proc/[0-9]*/stat; do
            [ -r "$stat_file" ] || continue
            pid="${stat_file#/proc/}"
            pid="${pid%/stat}"
            IFS= read -r stat_line < "$stat_file" 2>/dev/null || continue
            after_comm="${stat_line##*) }"
            read -r state ppid _ <<< "$after_comm"
            [ "$state" = "Z" ] || [ "$state" = "X" ] && continue
            [[ "$ppid" =~ ^[0-9]+$ ]] || continue
            children_map["$ppid"]+="${children_map[$ppid]:+ }$pid"
        done
    else
        while read -r pid ppid state; do
            [[ "$pid" =~ ^[0-9]+$ ]] && [[ "$ppid" =~ ^[0-9]+$ ]] || continue
            case "$state" in Z*|X*) continue ;; esac
            children_map["$ppid"]+="${children_map[$ppid]:+ }$pid"
        done < <(ps -eo pid=,ppid=,stat= 2>/dev/null)
    fi

    # Iterative BFS to collect levels, then emit deepest-first.
    # Never descend into my_pid (e.g. process-substitution subshell).
    local -a queue=("$root_pid")
    local -a order=()
    local -A seen=(["$root_pid"]=1 ["$my_pid"]=1)
    local idx=0 cur child
    while [ "$idx" -lt "${#queue[@]}" ]; do
        cur="${queue[$idx]}"
        idx=$((idx + 1))
        for child in ${children_map[$cur]:-}; do
            if [ -z "${seen[$child]:-}" ]; then
                seen["$child"]=1
                queue+=("$child")
                if [ "$child" != "$exclude_pid" ] && [ "$child" != "$my_pid" ] && _screening_is_safe_pid "$child"; then
                    order+=("$child")
                fi
            fi
        done
    done

    local i
    for (( i=${#order[@]}-1; i>=0; i-- )); do
        echo "${order[$i]}"
    done
}

# Reap all live descendants of root_pid (default $$): SIGTERM -> poll up to
# grace_s (default 2) -> SIGKILL -> verify zero survivors.
# Returns 0 if no live descendants remain, 1 if any survivor persists or
# root_pid is invalid.
screening_reap_children() {
    local root_pid="${1:-$$}"
    local grace_s="${2:-2}"
    if ! _screening_is_safe_pid "$root_pid"; then
        echo "screening_reap_children: refusing unsafe root_pid '$root_pid'" >&2
        return 1
    fi
    if ! [[ "$grace_s" =~ ^[0-9]+([.][0-9]+)?$ ]]; then
        grace_s=2
    fi

    local self_pid="${BASHPID:-$$}"
    local -a targets=()
    local p
    while IFS= read -r p; do
        [ -n "$p" ] && targets+=("$p")
    done < <(screening_list_descendants "$root_pid" "$self_pid")

    if [ "${#targets[@]}" -eq 0 ]; then
        return 0
    fi

    for p in "${targets[@]}"; do
        [ "$p" = "$root_pid" ] || [ "$p" = "$self_pid" ] && continue
        kill -TERM "$p" 2>/dev/null || true
    done

    # Poll in 0.1s increments up to grace_s.
    local max_polls
    max_polls="$(awk -v g="$grace_s" 'BEGIN { n = int(g * 10 + 0.5); if (n < 1) n = 1; print n }')"
    local poll=0
    local -a alive=()
    while [ "$poll" -lt "$max_polls" ]; do
        alive=()
        while IFS= read -r p; do
            [ -n "$p" ] && alive+=("$p")
        done < <(screening_list_descendants "$root_pid" "$self_pid")
        if [ "${#alive[@]}" -eq 0 ]; then
            return 0
        fi
        sleep 0.1
        poll=$((poll + 1))
    done

    # Escalate to SIGKILL for any stubborn survivors.
    for p in "${alive[@]}"; do
        [ "$p" = "$root_pid" ] || [ "$p" = "$self_pid" ] && continue
        kill -KILL "$p" 2>/dev/null || true
    done

    # Brief post-SIGKILL settle check (up to 1.0s).
    poll=0
    while [ "$poll" -lt 10 ]; do
        alive=()
        while IFS= read -r p; do
            [ -n "$p" ] && alive+=("$p")
        done < <(screening_list_descendants "$root_pid" "$self_pid")
        if [ "${#alive[@]}" -eq 0 ]; then
            return 0
        fi
        sleep 0.1
        poll=$((poll + 1))
    done

    echo "screening_reap_children: survivors remain under pid $root_pid: ${alive[*]}" >&2
    return 1
}

# List live non-zombie PIDs whose /proc/<pid>/cwd is dir_path, under
# dir_path/, or pointing to a deleted worktree under dir_path (" (deleted)").
screening_list_dir_orphans() {
    local dir_path="${1:-}"
    local exclude_pid="${2:-${BASHPID:-$$}}"
    local my_pid="${BASHPID:-$$}"
    if [ -z "$dir_path" ] || [ "$dir_path" = "/" ]; then
        echo "screening_list_dir_orphans: refusing empty or root dir_path" >&2
        return 1
    fi
    dir_path="${dir_path%/}"
    [ -d /proc ] || return 0

    local cwd_link pid target clean_target
    for cwd_link in /proc/[0-9]*/cwd; do
        [ -L "$cwd_link" ] || continue
        pid="${cwd_link#/proc/}"
        pid="${pid%/cwd}"
        [ "$pid" = "$$" ] || [ "$pid" = "$exclude_pid" ] || [ "$pid" = "$my_pid" ] && continue
        _screening_pid_alive "$pid" || continue
        target="$(readlink "$cwd_link" 2>/dev/null)" || continue
        clean_target="${target% (deleted)}"
        if [ "$clean_target" = "$dir_path" ] || [[ "$clean_target" == "$dir_path/"* ]]; then
            echo "$pid"
        fi
    done
}

# Reap any live processes anchored in dir_path (including deleted worktrees).
screening_reap_dir_orphans() {
    local dir_path="${1:-}"
    local grace_s="${2:-2}"
    if [ -z "$dir_path" ] || [ "$dir_path" = "/" ]; then
        echo "screening_reap_dir_orphans: refusing empty or root dir_path" >&2
        return 1
    fi
    if ! [[ "$grace_s" =~ ^[0-9]+([.][0-9]+)?$ ]]; then
        grace_s=2
    fi

    local self_pid="${BASHPID:-$$}"
    local -a targets=()
    local p
    while IFS= read -r p; do
        [ -n "$p" ] && targets+=("$p")
    done < <(screening_list_dir_orphans "$dir_path" "$self_pid")

    if [ "${#targets[@]}" -eq 0 ]; then
        return 0
    fi

    for p in "${targets[@]}"; do
        [ "$p" = "$$" ] || [ "$p" = "$self_pid" ] && continue
        kill -TERM "$p" 2>/dev/null || true
    done

    local max_polls
    max_polls="$(awk -v g="$grace_s" 'BEGIN { n = int(g * 10 + 0.5); if (n < 1) n = 1; print n }')"
    local poll=0
    local -a alive=()
    while [ "$poll" -lt "$max_polls" ]; do
        alive=()
        while IFS= read -r p; do
            [ -n "$p" ] && alive+=("$p")
        done < <(screening_list_dir_orphans "$dir_path" "$self_pid")
        if [ "${#alive[@]}" -eq 0 ]; then
            return 0
        fi
        sleep 0.1
        poll=$((poll + 1))
    done

    for p in "${alive[@]}"; do
        [ "$p" = "$$" ] || [ "$p" = "$self_pid" ] && continue
        kill -KILL "$p" 2>/dev/null || true
    done

    poll=0
    while [ "$poll" -lt 10 ]; do
        alive=()
        while IFS= read -r p; do
            [ -n "$p" ] && alive+=("$p")
        done < <(screening_list_dir_orphans "$dir_path" "$self_pid")
        if [ "${#alive[@]}" -eq 0 ]; then
            return 0
        fi
        sleep 0.1
        poll=$((poll + 1))
    done

    echo "screening_reap_dir_orphans: survivors remain in $dir_path: ${alive[*]}" >&2
    return 1
}

# Install an idempotent EXIT/INT/TERM trap that reaps all descendants of $$
# while preserving the caller's exit status.
_screening_reap_on_exit() {
    local rc=$?
    trap - EXIT
    screening_reap_children "$$" "${_FREETALON_REAP_GRACE_S:-2}" || true
    return "$rc"
}

screening_install_reap_trap() {
    local grace_s="${1:-2}"
    if ! [[ "$grace_s" =~ ^[0-9]+([.][0-9]+)?$ ]]; then
        grace_s=2
    fi
    _FREETALON_REAP_GRACE_S="$grace_s"
    trap '_screening_reap_on_exit' EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM
}

if [ "${FREETALON_DRY_RUN:-0}" = "1" ] && [ "${BASH_SOURCE[0]}" != "$0" ]; then
    : # sourced by a launcher: the launcher decides when to dump/exit
fi