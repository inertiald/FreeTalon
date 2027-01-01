"""Pure helper functions for the orchestrator loop."""
from __future__ import annotations


import asyncio
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable

from ..branches import apply_skipped, apply_waiting, branch_verdicts, build_registry
from ..contract_clauses import (
    CLAUSES_METADATA_KEY,
    PROBE_RESULTS_METADATA_KEY,
    WAIVERS_METADATA_KEY,
    clause_evidence,
    clause_states,
    clauses_from_metadata,
    node_clause_declaration,
    probe_failures,
    probe_flips,
    probe_suspect_map,
    repair_family_key,
    repair_family_scope,
    run_contract_probes,
)
from ..critic import CriticSettings, critic_settings_from_env, review_write_nodes
from ..substitutions import (
    SUBSTITUTIONS_METADATA_KEY,
    active_substitution_records,
    build_substitution_record,
    clause_substitution_cap,
    declared_substitutions,
    node_substitution_declaration,
    substitutions_from_metadata,
)
from ..escalation import render_operator_message
from ..executor import Executor
from ..gates import GateStatus, GateStore, build_packet, compute_packet_hash
from ..judge import (
    BranchDecision,
    Decision,
    Judge,
    JudgeDecision,
    _is_timeout,
    assess_approach_repeat,
    check_states,
    regressed_checks,
    timeout_diagnostics,
)
from ..lineage import (
    LineageRecorder,
    defect_id_for_record,
    drain_pending_lineage,
    lineage_sink,
)
from ..measure import (
    VERDICT_FAIL,
    VERDICT_INCONCLUSIVE,
    VERDICT_PARTIAL,
    VERDICT_PASS,
    VERDICT_UNMEASURABLE,
    _compare,
)
from ..memory import (
    ExperimentStore,
    goal_key_for,
    write_targets_for_node,
    write_targets_for_nodes,
)
from ..models import (
    ExecutionPlan,
    GoalContract,
    PlanNode,
    PlanStatus,
    TaskIntent,
)
from ..stagnation import run_stagnation_scope
from ..localized_recovery import (
    LocalizedRecoveryBlockedError,
    localized_recovery_enabled,
)
from ..planner import (
    build_execution_plan,
    drain_pending_planner_attempts,
    execute_direct_repair_obligation,
    planner_attempt_sink,
    replan_from_brief,
    try_local_repair,
    try_scoped_edit_repair,
    _record_planner_attempt,
)
from ..run_store import RunStore, new_run_id
from ..state_store import ExecutionPlanStateStore
from ..tool_registry import ToolRegistry


from .types import (
    _BEHAVIOURAL_CRITERION_TYPES,
    _CONVERTIBLE_FAILURE_CLASSES,
    _STATUS_FOR_VERDICT,
    _TREE_SNAPSHOT_FILE_CAP,
    ReplanFn,
    RunResult,
)

def _replan_repetition_failure(exc: BaseException) -> bool:
    """True when a re-planner failure is a repetition degeneration.

    QUEUE #178 (slice 2): the parse-time detector names the cause
    in the failure text ("degenerated into repetition" /
    "response_repetitive"). Such a failure is not re-briefable:
    _replan_with_rebrief re-invoking the re-planner reset the
    planner's per-call degenerate budget, and the sampled runs
    burned 3 fresh re-plan calls (6-9 full-ceiling degenerate
    generations) arriving at the same named failure.
    """
    text = str(exc)
    return "response_repetitive" in text or "degenerated into repetition" in text

def _is_localized_blocked(exc: BaseException) -> bool:
    """True when a re-planner failure is a localized-recovery blocked.

    Run-scoped blocked wiring (2026-12-18): a blocked decision is
    terminal for its branch -- it is not re-briefable while budget
    remains (that re-brief into a fresh ledger was the runs 5/6
    leak at e23e417). Detection keys on the structured class /
    outcome, with the message as fallback for wrapped errors.
    """
    return (
        isinstance(exc, LocalizedRecoveryBlockedError)
        or getattr(exc, "outcome", None) == "blocked"
        or "Localized recovery blocked" in str(exc)
    )

def _replan_failure_class(escalation: str | None) -> str:
    """The closure failure class for a re-plan escalation string.

    A blocked re-plan closes its branch with failure_class
    "blocked", distinct from "replan_failed" and from the judge's
    "timeout_retries_exhausted", so the terminal record can carry
    the blocked classification.
    """
    if escalation and escalation.startswith("blocked:"):
        return "blocked"
    return "replan_failed"

def _blocked_closure_applies(plan: ExecutionPlan, branch_id: str) -> bool:
    """Whether a blocked closure may close ``branch_id`` (QUEUE W
    W2 second sub-slice, 2026-12-29 -- the blocked-ledger blast
    radius follow-up named at the c9ae8b7 landing).

    The localized-recovery ledger is RUN-scoped: once any route
    blocks, the planner raises LocalizedRecoveryBlockedError at
    the head of every later planning call in the run, whatever
    branch that call serves (RunStagnationBudget.recovery_blocked).
    The error therefore carries no evidence about the branch whose
    re-plan it interrupted -- the actually-blocked scope is the
    route that blocked, elsewhere. Mechanism 3 of the verdict-layer
    record (2026-12-27): the ledger "closed the branch containing
    three PASS work nodes" -- a branch whose work all passed, closed
    because an unrelated scope blocked.

    So a blocked closure applies only to a branch that carries
    non-passed work of its own: a FAILED / NEEDS_TOOL node (the
    blocked node and its scope), or un-run / unfinished members
    stranded behind one. A branch whose members all stand
    COMPLETED has no blocked scope in it -- the closure does not
    apply, its record stands completed, and the run's terminal
    escalation is whatever actually belongs to that branch (a
    failing contract clause, judged on its own evidence). An
    unknown branch id keeps the historical closure: no passed
    branch is being protected by guessing.
    """
    members = build_registry(plan).branch_members(plan, branch_id)
    if not members:
        return True
    return not all(
        node.status == PlanStatus.COMPLETED for node in members
    )

def _version_rank_key(outcome: dict[str, Any]) -> tuple[int, int, int, int]:
    """The deterministic best-version order (campaign build #18).

    Most contract probe flows green first — the probes are the
    system's own checks, outside the model's tests — then fewest
    failed nodes, then fewest failed measured criteria, then the
    LATER version: recency wins exact ties, so the shipped tree
    changes only when a later version is measurably worse than an
    earlier one.
    """
    return (
        -int(outcome.get("probe_green", 0)),
        int(outcome.get("failed_nodes", 0)),
        int(outcome.get("failed_criteria", 0)),
        -int(outcome.get("version", 0)),
    )

def _node_is_behavioural(node: Any) -> bool:
    if (node.inputs or {}).get("command"):
        return True
    return any(
        isinstance(c, dict)
        and str(c.get("type", "")) in _BEHAVIOURAL_CRITERION_TYPES
        for c in (node.criteria or [])
    )

def _node_behaviourally_passed(node: Any) -> bool:
    return (
        node.status == PlanStatus.COMPLETED
        and _node_is_behavioural(node)
        and (node.measurement or {}).get("verdict") != "FAIL"
    )

def _best_version_outcome(
    outcomes: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """The outcome record of the version a run should ship."""
    if not outcomes:
        return None
    return min(outcomes, key=_version_rank_key)

def _clause_state_records(
    states: dict[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """A storable copy of one version's clause accounting (#161).

    The run records each executed version's clause states (that
    version's nodes/probes only) so the verdict can judge the
    SHIPPED version's own evidence at run end (F-C below) instead
    of only the final version's.
    """
    return {
        cid: {
            "state": info["state"],
            "reasons": list(info.get("reasons") or []),
            "verify_nodes": list(info.get("verify_nodes") or []),
        }
        for cid, info in states.items()
    }

def _shipped_override_gap(
    final_states: dict[str, dict[str, Any]],
    shipped_states: dict[str, dict[str, Any]] | None,
    shipped_version: int | None,
) -> str | None:
    """Why the #90 override must not fire for a restored tree (#161).

    None when no earlier version's tree was restored
    (``shipped_version`` is None -- the ordinary case, premise
    unchanged) or when the shipped version's own clause accounting
    shows every clause verified or waived. A clause counts toward
    the premise when the final accounting waives it (a waiver is a
    version-independent operator/system record) or the shipped
    version's own accounting verifies/waives it. Otherwise a
    human-readable gap suffix for the verdict detail.
    """
    if shipped_version is None:
        return None
    if shipped_states is None:
        return (
            f" -- shipped version {shipped_version} was restored, "
            "but no clause accounting was recorded for it; the "
            "terminal escalation does not override the completed "
            "verification"
        )
    offenders = sorted(
        cid
        for cid, info in final_states.items()
        if info["state"] != "waived"
        and (shipped_states.get(cid) or {}).get("state")
        not in ("verified", "waived")
    )
    if not offenders:
        return None
    return (
        f" -- shipped version {shipped_version} was restored, and "
        "its own clause accounting does not support the completed "
        "verification (not verified in the shipped version: "
        f"{', '.join(offenders)}); the terminal escalation does "
        "not override"
    )

def _repair_noop_record(
    version: int,
    targets: list[str],
    previous: dict[str, bytes | None],
    current: dict[str, bytes | None],
) -> dict[str, Any] | None:
    """BACKLOG #164 (A-1): the no-op record for one accepted delta
    version, or None when the version's materialized diff is not
    provably empty on the delta's declared targets.

    The comparison is the #163 materialized-diff machinery's tree
    view: the loop's per-version snapshots of the produced files.
    A version is a no-op repair only when EVERY target the delta
    declared is present in both snapshots with identical bytes
    (a target missing from either snapshot, or changed in either
    direction -- created, deleted, edited -- defeats the proof,
    and a version whose targets never materialized at all proves
    nothing either). The record carries the materialized-diff
    hash: a digest over the (unchanged) target bytes, so the
    accounting names WHICH standing content was resubmitted.
    """
    import hashlib

    if not targets:
        return None
    for target in targets:
        if target not in previous or target not in current:
            return None
        if previous[target] != current[target]:
            return None
    if not any(current[target] is not None for target in targets):
        return None
    digest = hashlib.sha256()
    for target in sorted(targets):
        data = current[target]
        digest.update(target.encode("utf-8"))
        digest.update(b"\0")
        digest.update(
            hashlib.sha256(data).digest()
            if data is not None
            else b"<absent>"
        )
    return {
        "version": version,
        "targets": sorted(targets),
        "materialized_diff_hash": digest.hexdigest(),
    }
