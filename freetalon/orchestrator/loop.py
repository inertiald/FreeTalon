"""Backwards-compatibility re-export shim for freetalon.orchestrator.looping.

Decomposed in T-004 into ``freetalon.orchestrator.looping/``. Preserves every
public/private module-level symbol and the ``try_local_repair`` /
``replan_from_brief`` mock.patch.object seams.
"""
from __future__ import annotations

from .localized_recovery import (
    LocalizedRecoveryBlockedError,
    localized_recovery_enabled,
    try_local_repair,
)
from .planner import (
    build_execution_plan,
    drain_pending_planner_attempts,
    execute_direct_repair_obligation,
    replan_from_brief,
)
from .looping import (
    LoopRunner,
    ReplanFn,
    RunResult,
    _BEHAVIOURAL_CRITERION_TYPES,
    _CONVERTIBLE_FAILURE_CLASSES,
    _STATUS_FOR_VERDICT,
    _TREE_SNAPSHOT_FILE_CAP,
    _best_version_outcome,
    _blocked_closure_applies,
    _clause_state_records,
    _is_localized_blocked,
    _node_behaviourally_passed,
    _node_is_behavioural,
    _repair_noop_record,
    _replan_failure_class,
    _replan_repetition_failure,
    _resume_bundle,
    _shipped_override_gap,
    _version_rank_key,
)

__all__ = [
    "LoopRunner",
    "ReplanFn",
    "RunResult",
    "LocalizedRecoveryBlockedError",
    "localized_recovery_enabled",
    "try_local_repair",
    "build_execution_plan",
    "drain_pending_planner_attempts",
    "execute_direct_repair_obligation",
    "replan_from_brief",
    "_BEHAVIOURAL_CRITERION_TYPES",
    "_CONVERTIBLE_FAILURE_CLASSES",
    "_STATUS_FOR_VERDICT",
    "_TREE_SNAPSHOT_FILE_CAP",
    "_best_version_outcome",
    "_blocked_closure_applies",
    "_clause_state_records",
    "_is_localized_blocked",
    "_node_behaviourally_passed",
    "_node_is_behavioural",
    "_repair_noop_record",
    "_replan_failure_class",
    "_replan_repetition_failure",
    "_resume_bundle",
    "_shipped_override_gap",
    "_version_rank_key",
]
