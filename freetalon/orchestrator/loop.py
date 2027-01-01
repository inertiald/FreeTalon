"""Backwards-compatibility re-export shim for freetalon.orchestrator.looping.

Decomposed in T-004 into ``freetalon.orchestrator.looping/``. Preserves every
public/private module-level symbol and propagates ``mock.patch`` /
``mock.patch.object`` mutations across all ``looping`` submodules (including
``try_local_repair``, ``replan_from_brief``, ``try_scoped_edit_repair``, and
``execute_direct_repair_obligation``).
"""
from __future__ import annotations

import sys
import types

from .localized_recovery import (
    LocalizedRecoveryBlockedError,
    localized_recovery_enabled,
)
from .planner import (
    _record_planner_attempt,
    build_execution_plan,
    drain_pending_planner_attempts,
    execute_direct_repair_obligation,
    planner_attempt_sink,
    replan_from_brief,
    try_local_repair,
    try_scoped_edit_repair,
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

_LOOPING_SUBMODULES = (
    "freetalon.orchestrator.looping",
    "freetalon.orchestrator.looping.types",
    "freetalon.orchestrator.looping.helpers",
    "freetalon.orchestrator.looping.persistence",
    "freetalon.orchestrator.looping.resume",
    "freetalon.orchestrator.looping.gates",
    "freetalon.orchestrator.looping.experiments",
    "freetalon.orchestrator.looping.repair",
    "freetalon.orchestrator.looping.evaluation",
    "freetalon.orchestrator.looping.runner",
)


class _LoopShimModule(types.ModuleType):
    """Module subclass that mirrors mock.patch/setattr onto looping submodules."""

    def __setattr__(self, name: str, value: object) -> None:
        super().__setattr__(name, value)
        if name.startswith("__") and name.endswith("__"):
            return
        for mod_name in _LOOPING_SUBMODULES:
            mod = sys.modules.get(mod_name)
            if mod is not None and name in mod.__dict__:
                mod.__dict__[name] = value

    def __delattr__(self, name: str) -> None:
        super().__delattr__(name)
        if name.startswith("__") and name.endswith("__"):
            return
        for mod_name in _LOOPING_SUBMODULES:
            mod = sys.modules.get(mod_name)
            if mod is not None and name in mod.__dict__:
                del mod.__dict__[name]


sys.modules[__name__].__class__ = _LoopShimModule

__all__ = [
    "LoopRunner",
    "ReplanFn",
    "RunResult",
    "LocalizedRecoveryBlockedError",
    "localized_recovery_enabled",
    "_record_planner_attempt",
    "build_execution_plan",
    "drain_pending_planner_attempts",
    "execute_direct_repair_obligation",
    "planner_attempt_sink",
    "replan_from_brief",
    "try_local_repair",
    "try_scoped_edit_repair",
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
