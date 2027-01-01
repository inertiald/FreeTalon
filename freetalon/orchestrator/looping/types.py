"""Core types and constants for the orchestrator loop."""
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



ReplanFn = Callable[[dict[str, Any]], list[PlanNode]]


_CONVERTIBLE_FAILURE_CLASSES = frozenset({"timeout_retries_exhausted"})


_TREE_SNAPSHOT_FILE_CAP = 8 * 1024 * 1024


_STATUS_FOR_VERDICT: dict[str, PlanStatus] = {
    VERDICT_PASS: PlanStatus.COMPLETED,
    VERDICT_PARTIAL: PlanStatus.FAILED,
    VERDICT_INCONCLUSIVE: PlanStatus.INCONCLUSIVE,
    VERDICT_FAIL: PlanStatus.FAILED,
}


_BEHAVIOURAL_CRITERION_TYPES = frozenset(
    {"exit_code", "tests_pass", "custom_check"}
)


@dataclass
class RunResult:
    """Outcome of one loop run."""

    run_id: str
    plan: ExecutionPlan
    contract: GoalContract
    measurements: list[dict[str, Any]] = field(default_factory=list)
    goal_verdict: str = VERDICT_FAIL
    goal_detail: str = ""
    elapsed_s: float = 0.0
    summary_path: str = ""
    plan_versions: int = 1
    attempts: list[dict[str, Any]] = field(default_factory=list)
    escalation: str | None = None
    # BACKLOG #167 step 5: the operator message rendered from
    # the persisted branch record at finish (escalation.py).
    # None when the run did not escalate — every branch
    # completed and no stand-in in force — or when no
    # run_state exists (the M4 gate-only resume path).
    operator_message: str | None = None
    decision_history: list[dict[str, Any]] = field(default_factory=list)
    gate_packet_id: str | None = None
    # Campaign build #18: the version whose tree the run shipped
    # and the shipping record (rank facts + what the final version
    # lost, when it lost). None for runs the shipping step never
    # judged — single-version runs and gate pauses — whose
    # behavior is exactly as before.
    shipped_version: int | None = None
    shipping: dict[str, Any] | None = None
    # BACKLOG #141: the honest terminal label for THIS finished
    # call. A gate pause leaves plan.status AWAITING_APPROVAL --
    # a non-terminal state the stored plan must keep so
    # resume_run can reload and resume it -- but a run that
    # finishes in _finish_run without being resumed must not be
    # recorded under that non-terminal label: its terminal_status
    # is "gate_unresolved". For every other finish it is the
    # plan's own status value.
    terminal_status: str | None = None
