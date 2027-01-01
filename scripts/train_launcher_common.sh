#!/bin/bash
# Shared merge-train gate + finisher launcher library.
#
# Eliminates hand-rolled `run-suite-gate.sh` and `merge-finisher.sh`
# invocations in `tools/*train*` drivers (BOARD.md §6 INTAKE 2027-01-01):
#   1. Always passes an explicit numeric `expected_skipped` to
#      `run-suite-gate.sh` (never omitted).
#   2. Resolves the gate's OWN newest non-empty timestamped log
#      (`suite-gate-<sha7>-<ts>.log`) by tip SHA instead of redirecting
#      stdout to an empty file and passing that to `--fleet-gate-log`.
#   3. Always invokes `merge-finisher.sh` with canonical flag names
#      (`--train-branch`, NEVER `--train`), validated up front before
#      launching.
#
# Usage (source from a train/resume driver):
#   . "$REPO/scripts/train_launcher_common.sh"
#   train_run_gate_and_finisher \
#       --train-branch "dev/ledger-..." \
#       --tip "$TIP_SHA" \
#       --expected-main "$MAIN_SHA" \
#       --expected-skipped-fleet 13 \
#       --expected-skipped-cleanroom 14 \
#       --log-dir "$FREETALON_WS/logs"
#
# Sourcing this file multiple times is safe and has no side effects.

if [ -n "${_FREETALON_TRAIN_LAUNCHER_COMMON_LOADED:-}" ]; then
    return 0 2>/dev/null || exit 0
fi
_FREETALON_TRAIN_LAUNCHER_COMMON_LOADED=1

_train_validate_sha() {
    local label="$1"
    local sha="$2"
    if ! [[ "$sha" =~ ^[0-9a-fA-F]{7,40}$ ]]; then
        printf 'train_launcher_common: invalid %s SHA: %q (expected 7-40 hex chars)\n' "$label" "$sha" >&2
        return 2
    fi
    return 0
}

_train_validate_nonneg_int() {
    local label="$1"
    local val="$2"
    if ! [[ "$val" =~ ^[0-9]+$ ]]; then
        printf 'train_launcher_common: %s must be a non-negative integer, got: %q\n' "$label" "$val" >&2
        return 2
    fi
    return 0
}

# train_resolve_gate_log <log_dir> <tip_sha>
# Prints the newest non-empty suite-gate-<sha7>*.log matching <tip_sha>.
# Rejects missing directories, missing logs, and 0-byte redirected files.
train_resolve_gate_log() {
    local log_dir="${1:-}"
    local tip_sha="${2:-}"

    if [ -z "$log_dir" ] || [ ! -d "$log_dir" ]; then
        printf 'train_resolve_gate_log: log directory does not exist: %q\n' "$log_dir" >&2
        return 2
    fi
    _train_validate_sha "tip" "$tip_sha" || return 2

    local sha7="${tip_sha:0:7}"
    local sha7_lower="${sha7,,}"
    local best=""
    local best_mtime=-1
    local candidate mtime

    shopt -s nullglob
    local candidates=( "$log_dir"/suite-gate-"${sha7}"*.log )
    if [ "${sha7_lower}" != "${sha7}" ]; then
        candidates+=( "$log_dir"/suite-gate-"${sha7_lower}"*.log )
    fi
    shopt -u nullglob

    for candidate in "${candidates[@]}"; do
        [ -f "$candidate" ] || continue
        # Skip 0-byte empty files (e.g. redirected stdout decoys).
        [ -s "$candidate" ] || continue
        if mtime=$(stat -c '%Y' "$candidate" 2>/dev/null); then
            :
        elif mtime=$(stat -f '%m' "$candidate" 2>/dev/null); then
            :
        else
            mtime=0
        fi
        if [ "$mtime" -gt "$best_mtime" ] || { [ "$mtime" -eq "$best_mtime" ] && [[ "$candidate" > "$best" ]]; }; then
            best="$candidate"
            best_mtime="$mtime"
        fi
    done

    if [ -z "$best" ]; then
        printf 'train_resolve_gate_log: no non-empty suite-gate-%s*.log found in %s\n' "$sha7" "$log_dir" >&2
        return 1
    fi

    printf '%s\n' "$best"
    return 0
}

# train_run_suite_gate --tip <sha> --expected-skipped <int> [--log-dir <dir>]
#                      [--gate-script <path>] [--dry-run] [--extra-arg <arg>...]
# Runs run-suite-gate.sh with an explicit expected_skipped argument, never
# redirecting stdout into the finisher's gate-log path, and sets
# TRAIN_RESOLVED_GATE_LOG to the gate's own timestamped log on success.
train_run_suite_gate() {
    local tip=""
    local expected_skipped=""
    local log_dir="${FREETALON_WS:-/home/seeker/freetalon-workspace}/logs"
    local gate_script="${FREETALON_SUITE_GATE_BIN:-${FREETALON_WS:-/home/seeker/freetalon-workspace}/tools/run-suite-gate.sh}"
    local dry_run=0
    local extra_args=()

    while [ "$#" -gt 0 ]; do
        case "$1" in
            --tip)
                tip="${2:-}"; shift 2 ;;
            --expected-skipped)
                expected_skipped="${2:-}"; shift 2 ;;
            --log-dir)
                log_dir="${2:-}"; shift 2 ;;
            --gate-script)
                gate_script="${2:-}"; shift 2 ;;
            --dry-run)
                dry_run=1; shift ;;
            --extra-arg)
                extra_args+=( "${2:-}" ); shift 2 ;;
            *)
                printf 'train_run_suite_gate: unknown option: %q\n' "$1" >&2
                return 2 ;;
        esac
    done

    _train_validate_sha "tip" "$tip" || return 2
    _train_validate_nonneg_int "expected_skipped" "$expected_skipped" || return 2

    local cmd=( "$gate_script" "$tip" "$expected_skipped" "${extra_args[@]}" )
    if [ "$dry_run" -eq 1 ]; then
        printf 'DRY_RUN:'
        printf ' %q' "${cmd[@]}"
        printf '\n'
        return 0
    fi

    if [ ! -x "$gate_script" ]; then
        printf 'train_run_suite_gate: gate script not executable: %q\n' "$gate_script" >&2
        return 2
    fi

    "${cmd[@]}"
    local rc=$?
    if [ "$rc" -ne 0 ]; then
        printf 'train_run_suite_gate: gate failed (rc=%d) for tip %s\n' "$rc" "$tip" >&2
        return "$rc"
    fi

    local resolved
    resolved="$(train_resolve_gate_log "$log_dir" "$tip")" || return $?
    TRAIN_RESOLVED_GATE_LOG="$resolved"
    export TRAIN_RESOLVED_GATE_LOG
    return 0
}

# train_run_merge_finisher --train-branch <branch> --expected-main <sha>
#                          --expected-skipped-fleet <int>
#                          --expected-skipped-cleanroom <int>
#                          (--fleet-gate-log <path> | --tip <sha> [--log-dir <dir>])
#                          [--expected-dev <sha>] [--finisher-script <path>]
#                          [--dry-run] [--extra-arg <arg>...]
# Invokes merge-finisher.sh using canonical flags (--train-branch, never --train).
train_run_merge_finisher() {
    local train_branch=""
    local expected_main=""
    local expected_dev=""
    local expected_skipped_fleet=""
    local expected_skipped_cleanroom=""
    local fleet_gate_log=""
    local tip=""
    local log_dir="${FREETALON_WS:-/home/seeker/freetalon-workspace}/logs"
    local finisher_script="${FREETALON_MERGE_FINISHER_BIN:-${FREETALON_WS:-/home/seeker/freetalon-workspace}/tools/merge-finisher.sh}"
    local dry_run=0
    local extra_args=()

    while [ "$#" -gt 0 ]; do
        case "$1" in
            --train-branch)
                train_branch="${2:-}"; shift 2 ;;
            --train)
                printf 'train_run_merge_finisher: --train is invalid; use --train-branch\n' >&2
                return 2 ;;
            --expected-main)
                expected_main="${2:-}"; shift 2 ;;
            --expected-dev)
                expected_dev="${2:-}"; shift 2 ;;
            --expected-skipped-fleet)
                expected_skipped_fleet="${2:-}"; shift 2 ;;
            --expected-skipped-cleanroom)
                expected_skipped_cleanroom="${2:-}"; shift 2 ;;
            --fleet-gate-log)
                fleet_gate_log="${2:-}"; shift 2 ;;
            --tip)
                tip="${2:-}"; shift 2 ;;
            --log-dir)
                log_dir="${2:-}"; shift 2 ;;
            --finisher-script)
                finisher_script="${2:-}"; shift 2 ;;
            --dry-run)
                dry_run=1; shift ;;
            --extra-arg)
                extra_args+=( "${2:-}" ); shift 2 ;;
            *)
                printf 'train_run_merge_finisher: unknown option: %q\n' "$1" >&2
                return 2 ;;
        esac
    done

    if [ -z "$train_branch" ]; then
        printf 'train_run_merge_finisher: --train-branch is required\n' >&2
        return 2
    fi
    _train_validate_sha "expected_main" "$expected_main" || return 2
    if [ -n "$expected_dev" ]; then
        _train_validate_sha "expected_dev" "$expected_dev" || return 2
    fi
    _train_validate_nonneg_int "expected_skipped_fleet" "$expected_skipped_fleet" || return 2
    _train_validate_nonneg_int "expected_skipped_cleanroom" "$expected_skipped_cleanroom" || return 2

    if [ -z "$fleet_gate_log" ]; then
        if [ -n "$tip" ]; then
            fleet_gate_log="$(train_resolve_gate_log "$log_dir" "$tip")" || return $?
        else
            printf 'train_run_merge_finisher: --fleet-gate-log (or --tip + --log-dir) is required\n' >&2
            return 2
        fi
    fi

    if [ "$dry_run" -eq 0 ] && [ ! -s "$fleet_gate_log" ]; then
        printf 'train_run_merge_finisher: fleet gate log is missing or empty: %q\n' "$fleet_gate_log" >&2
        return 2
    fi

    local cmd=(
        "$finisher_script"
        --train-branch "$train_branch"
        --expected-main "$expected_main"
        --expected-skipped-fleet "$expected_skipped_fleet"
        --expected-skipped-cleanroom "$expected_skipped_cleanroom"
        --fleet-gate-log "$fleet_gate_log"
    )
    if [ -n "$expected_dev" ]; then
        cmd+=( --expected-dev "$expected_dev" )
    fi
    if [ "${#extra_args[@]}" -gt 0 ]; then
        cmd+=( "${extra_args[@]}" )
    fi

    if [ "$dry_run" -eq 1 ]; then
        printf 'DRY_RUN:'
        printf ' %q' "${cmd[@]}"
        printf '\n'
        return 0
    fi

    if [ ! -x "$finisher_script" ]; then
        printf 'train_run_merge_finisher: finisher script not executable: %q\n' "$finisher_script" >&2
        return 2
    fi

    "${cmd[@]}"
}

# train_run_gate_and_finisher --train-branch <branch> --tip <sha>
#                             --expected-main <sha>
#                             --expected-skipped-fleet <int>
#                             --expected-skipped-cleanroom <int>
#                             [--expected-dev <sha>] [--log-dir <dir>]
#                             [--gate-script <path>] [--finisher-script <path>]
#                             [--dry-run]
train_run_gate_and_finisher() {
    local train_branch=""
    local tip=""
    local expected_main=""
    local expected_dev=""
    local expected_skipped_fleet=""
    local expected_skipped_cleanroom=""
    local log_dir="${FREETALON_WS:-/home/seeker/freetalon-workspace}/logs"
    local gate_script="${FREETALON_SUITE_GATE_BIN:-${FREETALON_WS:-/home/seeker/freetalon-workspace}/tools/run-suite-gate.sh}"
    local finisher_script="${FREETALON_MERGE_FINISHER_BIN:-${FREETALON_WS:-/home/seeker/freetalon-workspace}/tools/merge-finisher.sh}"
    local dry_run=0

    while [ "$#" -gt 0 ]; do
        case "$1" in
            --train-branch)
                train_branch="${2:-}"; shift 2 ;;
            --train)
                printf 'train_run_gate_and_finisher: --train is invalid; use --train-branch\n' >&2
                return 2 ;;
            --tip)
                tip="${2:-}"; shift 2 ;;
            --expected-main)
                expected_main="${2:-}"; shift 2 ;;
            --expected-dev)
                expected_dev="${2:-}"; shift 2 ;;
            --expected-skipped-fleet)
                expected_skipped_fleet="${2:-}"; shift 2 ;;
            --expected-skipped-cleanroom)
                expected_skipped_cleanroom="${2:-}"; shift 2 ;;
            --log-dir)
                log_dir="${2:-}"; shift 2 ;;
            --gate-script)
                gate_script="${2:-}"; shift 2 ;;
            --finisher-script)
                finisher_script="${2:-}"; shift 2 ;;
            --dry-run)
                dry_run=1; shift ;;
            *)
                printf 'train_run_gate_and_finisher: unknown option: %q\n' "$1" >&2
                return 2 ;;
        esac
    done

    local gate_opts=(
        --tip "$tip"
        --expected-skipped "$expected_skipped_fleet"
        --log-dir "$log_dir"
        --gate-script "$gate_script"
    )
    if [ "$dry_run" -eq 1 ]; then
        gate_opts+=( --dry-run )
    fi
    train_run_suite_gate "${gate_opts[@]}" || return $?

    local fin_opts=(
        --train-branch "$train_branch"
        --expected-main "$expected_main"
        --expected-skipped-fleet "$expected_skipped_fleet"
        --expected-skipped-cleanroom "$expected_skipped_cleanroom"
        --finisher-script "$finisher_script"
        --log-dir "$log_dir"
    )
    if [ -n "$expected_dev" ]; then
        fin_opts+=( --expected-dev "$expected_dev" )
    fi
    if [ "$dry_run" -eq 1 ]; then
        fin_opts+=( --fleet-gate-log "$log_dir/suite-gate-${tip:0:7}-<resolved>.log" --dry-run )
    else
        fin_opts+=( --fleet-gate-log "$TRAIN_RESOLVED_GATE_LOG" )
    fi

    train_run_merge_finisher "${fin_opts[@]}"
}
