"""The autonomous loop runner (design doc Stages 1-6).

M0: one pass — build the plan, execute it with measurement (via the
executor), record everything in the run directory, and evaluate the goal
contract. M1: the judge loop — after each executor pass the judge decides
CONTINUE / RETRY / REPLAN / ESCALATE from the measurements; re-plans are
delta plans from a structured brief, numbered and kept in the run
directory; the run ends honestly when the budget is spent.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable

from .branches import apply_skipped, apply_waiting, branch_verdicts, build_registry
from .contract_clauses import (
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
from .critic import CriticSettings, critic_settings_from_env, review_write_nodes
from .substitutions import (
    SUBSTITUTIONS_METADATA_KEY,
    active_substitution_records,
    build_substitution_record,
    clause_substitution_cap,
    declared_substitutions,
    node_substitution_declaration,
    substitutions_from_metadata,
)
from .escalation import render_operator_message
from .executor import Executor
from .gates import GateStatus, GateStore, build_packet, compute_packet_hash
from .judge import (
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
from .lineage import (
    LineageRecorder,
    defect_id_for_record,
    drain_pending_lineage,
    lineage_sink,
)
from .measure import (
    VERDICT_FAIL,
    VERDICT_INCONCLUSIVE,
    VERDICT_PARTIAL,
    VERDICT_PASS,
    VERDICT_UNMEASURABLE,
    _compare,
)
from .memory import (
    ExperimentStore,
    goal_key_for,
    write_targets_for_node,
    write_targets_for_nodes,
)
from .models import (
    ExecutionPlan,
    GoalContract,
    PlanNode,
    PlanStatus,
    TaskIntent,
)
from .stagnation import run_stagnation_scope
from .localized_recovery import (
    LocalizedRecoveryBlockedError,
    localized_recovery_enabled,
)
from .planner import (
    build_execution_plan,
    drain_pending_planner_attempts,
    execute_direct_repair_obligation,
    planner_attempt_sink,
    replan_from_brief,
    try_local_repair,
    try_scoped_edit_repair,
    _record_planner_attempt,
)
from .run_store import RunStore, new_run_id
from .state_store import ExecutionPlanStateStore
from .tool_registry import ToolRegistry

if True:  # TYPE_CHECKING-friendly import for audit logger
    from freetalon.audit import AuditLogger

# A re-plan function takes a brief dict and returns delta-plan nodes.
ReplanFn = Callable[[dict[str, Any]], list[PlanNode]]

# Campaign build #6: the failure classes whose ESCALATE the loop
# converts into a re-plan while re-plan budget remains. The set is
# deliberately a single class — conversion is for failures a
# different plan can plausibly fix:
#
# - timeout_retries_exhausted (CONVERTIBLE): a node hit its hard
#   timeout on every attempt. The timeout is evidence about the
#   tree the plan produced — arm #15's shipped server hung on POST
#   flows, so the plan's own test node timed out twice — which is
#   exactly what a re-plan briefed with the clause-probe failures
#   and the timeout diagnostics exists to repair. Escalating there
#   ended the run with all three re-plans unspent and the probes'
#   real findings unused.
#
# Every other class stays an escalation:
# - missing_tool: no plan can invent a capability mid-run.
# - wall_clock: the run's time budget is spent; a re-plan's
#   execution would run past it.
# - unmeasurable: the same node was unmeasurable twice — the plan
#   is underspecified in a way re-planning this goal has already
#   failed to fix (the judge's standing rule).
# - stalled: the progress rule fired — no criterion newly passed
#   across the stall limit of re-plans; more re-plans are the
#   failure mode that rule guards against.
# - replan_budget_spent: no budget remains, by definition (the
#   conversion also checks the budget directly).
# - plan_state: the plan ended in a non-failure terminal state
#   (e.g. cancelled); there is no failure evidence to brief.
_CONVERTIBLE_FAILURE_CLASSES = frozenset({"timeout_retries_exhausted"})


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

# Campaign build #18: a produced file larger than this is not
# snapshotted into the run record (its version simply cannot be
# shipped back to). Source files the loop writes sit far below it;
# the cap keeps a pathological target from bloating every run.
_TREE_SNAPSHOT_FILE_CAP = 8 * 1024 * 1024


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


# BACKLOG #90: the terminal PlanStatus a goal verdict implies.
# PASS means the run's checks (measures, contract probes, clause
# verification) all stand green; PARTIAL / FAIL mean deterministic
# evidence stands against the tree, whatever the last executor
# pass left on the plan. UNMEASURABLE is deliberately absent: it
# is not a check outcome.
#
# Verdict layer (2026-12-27): INCONCLUSIVE maps to its own
# terminal status, never FAILED. The H3 holdout measured the
# old mapping stamping FAILED over trees the deterministic
# scorer passed in full (17/17, 22/22) whenever verification
# ended process-terminal — auxiliary 900s timeouts, repair
# stalls, escalation — with no clause failed. Absence of
# evidence is not evidence of failure; completions still count
# COMPLETED only, so nothing is promoted by this.
_STATUS_FOR_VERDICT: dict[str, PlanStatus] = {
    VERDICT_PASS: PlanStatus.COMPLETED,
    VERDICT_PARTIAL: PlanStatus.FAILED,
    VERDICT_INCONCLUSIVE: PlanStatus.INCONCLUSIVE,
    VERDICT_FAIL: PlanStatus.FAILED,
}

# BACKLOG #96 (fix B, minimal form): criterion types whose
# execution exercises behaviour, as opposed to presence/content
# checks. A node is behavioural when it carries one of these
# criteria or a command input.
_BEHAVIOURAL_CRITERION_TYPES = frozenset(
    {"exit_code", "tests_pass", "custom_check"}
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


def _resume_bundle(state: dict[str, Any]) -> dict[str, Any]:
    """Rebuild the loop's live accumulators from a run_state dict.

    BACKLOG #167 step 3: the inverse of _persist_run_state's
    write — the branch records become the accumulator dict keyed
    by branch id (their members are already [version, node_id]
    pairs), the branch causes are re-derived from the records
    (a completed branch's cause was cleared at write time and
    stays cleared), the park first-seen stamps are rebuilt from
    the park records so a re-park keeps its original timestamp,
    and the version-keyed loop maps get their integer keys back.
    The judge's snapshot rides along for Judge.from_snapshot.
    """
    loop_state = state.get("loop") or {}

    def _int_keyed(mapping: Any) -> dict[int, Any]:
        return {
            int(key): value for key, value in (mapping or {}).items()
        }

    branch_records: dict[str, dict[str, Any]] = {}
    branch_causes: dict[str, dict[str, str]] = {}
    park_first_seen: dict[tuple[str, str, int], str] = {}
    for record in state.get("branches") or []:
        key = str(record.get("branch_id"))
        branch_records[key] = record
        if record.get("state") != "completed" and (
            record.get("cause") or record.get("detail")
        ):
            branch_causes[key] = {
                "cause": str(record.get("cause") or ""),
                "detail": str(record.get("detail") or ""),
            }
        for park in record.get("parks") or []:
            park_first_seen[
                (key, str(park.get("node_id")), int(park.get("plan_version") or 0))
            ] = str(park.get("parked_at") or "")
    return {
        "judge_snapshot": state.get("judge") or {},
        "version": int(state.get("version") or 1),
        "started_at": str(
            state.get("started_at") or datetime.now(UTC).isoformat()
        ),
        "attempts": [
            dict(entry) for entry in loop_state.get("attempts") or []
        ],
        "decision_history": [
            dict(entry) for entry in loop_state.get("decision_history") or []
        ],
        "version_outcomes": _int_keyed(loop_state.get("version_outcomes")),
        "version_probe_results": _int_keyed(
            loop_state.get("version_probe_results")
        ),
        "declared_targets_all": set(
            loop_state.get("declared_targets_all") or []
        ),
        "repair_candidate_versions": set(
            int(v) for v in loop_state.get("repair_candidate_versions") or []
        ),
        "branch_records": branch_records,
        "branch_causes": branch_causes,
        "park_first_seen": park_first_seen,
        # BACKLOG #167 (per-branch decide): which branch each plan
        # version was produced to answer (its provenance — the
        # attribution that survives delta redraws). Records written
        # before the map existed restore empty; their versions key
        # by responds_to / registry exactly as before.
        "version_branches": {
            int(version): str(key)
            for version, key in _int_keyed(
                loop_state.get("version_branches")
            ).items()
        },
    }


class LoopRunner:
    """Drives a goal contract through plan → run → measure → judge."""

    def __init__(
        self,
        store: ExecutionPlanStateStore,
        registry: ToolRegistry,
        *,
        run_store: RunStore | None = None,
        audit_logger: "AuditLogger | None" = None,
        custom_checkers: dict | None = None,
        max_concurrency: int = 8,
        memory_store: ExperimentStore | None = None,
        gate_store: GateStore | None = None,
        critic_settings: CriticSettings | None = None,
    ) -> None:
        self._store = store
        self._registry = registry
        self._run_store = run_store or RunStore()
        self._audit_logger = audit_logger
        self._custom_checkers = custom_checkers
        self._max_concurrency = max_concurrency
        # M2: experiment memory shares the plan store's SQLite file, so the
        # experiments table sits next to execution_plans.
        if memory_store is not None:
            self._memory_store = memory_store
        else:
            db_path = getattr(store, "db_path", None)
            self._memory_store = (
                ExperimentStore(db_path) if db_path is not None else ExperimentStore()
            )
        # M4: gate packets share the same SQLite file (gates table).
        if gate_store is not None:
            self._gate_store = gate_store
        else:
            db_path = getattr(store, "db_path", None)
            self._gate_store = (
                GateStore(db_path, audit_logger=audit_logger)
                if db_path is not None
                else GateStore(audit_logger=audit_logger)
            )
        self._gate_packets: dict[str, str] = {}
        # Track B: the substance critic (default None = off; the
        # env-configured path is critic_settings_from_env, resolved
        # per run in run_plan).
        self._critic_settings = critic_settings

    # ── Public entry points ──────────────────────────────────────────────

    def run_plan(
        self,
        plan: ExecutionPlan,
        contract: GoalContract,
        *,
        run_id: str | None = None,
        replan_fn: ReplanFn | None = None,
        _resume_state: dict[str, Any] | None = None,
    ) -> RunResult:
        # Tracker #184 P3: one run-scoped stagnation budget for the
        # whole run. Every planner invocation the run makes (initial
        # re-plans, re-briefs, branch re-plans) counts its rejection
        # signatures against this single non-resetting history, so
        # an A/B/A/B oscillation split across invocations escalates
        # instead of re-minting a fresh per-call budget each time.
        with run_stagnation_scope():
            return self._run_plan_in_scope(
                plan,
                contract,
                run_id=run_id,
                replan_fn=replan_fn,
                _resume_state=_resume_state,
            )

    def _run_plan_in_scope(
        self,
        plan: ExecutionPlan,
        contract: GoalContract,
        *,
        run_id: str | None = None,
        replan_fn: ReplanFn | None = None,
        _resume_state: dict[str, Any] | None = None,
    ) -> RunResult:
        """Execute a plan under a goal contract, with judge + re-plan (M1).

        Campaign build #9: for this run's duration the planner's
        attempt sink points at this run's store, so every planner
        attempt the run makes (the re-plan skeleton and content
        fill phases of the default re-plan path) persists to
        planner_attempts.jsonl in the run directory — phase,
        attempt number, validation outcome, and raw response
        text — next to the measurements and memory records. The
        sink is observability only: the planner guards sink
        failures, so persistence can never fail a run. An injected
        replan_fn makes no planner calls and records nothing.

        Campaign build #10: the run's plan was usually produced
        by an initial planning call that ran BEFORE this entry
        point installed any sink (the driver flow plans first,
        then runs), so its attempts — plan_skeleton and
        content_fill — never reached the jsonl (arm #19: the
        jsonl held only the run's 3 re-plan records). Those
        records wait in the planner's pending buffer; drain them
        into this run's sink first, so the run's trail opens
        with the planning that produced its plan.

        Campaign build #13: the sink also carries the repair
        seams' attempt records (kind="seam_attempt"), routed to
        seam_attempts.jsonl — every model call a seam makes in
        this run, raw response included (arm #22's declines were
        unresolvable without them).

        Campaign build #29: the defect-lineage recorder (see
        lineage.py) is installed alongside — per-defect provenance
        from probe record to shipped tree, streamed to
        lineage.jsonl with the exact fill prompts preserved under
        lineage_prompts/, assembled at run end into lineage.json
        and lineage.md. Observability only, like the sinks above:
        the recorder guards every entry point, so it can never
        fail a run.
        """
        run_id = run_id or new_run_id()

        def _attempt_sink(record: dict[str, Any]) -> None:
            # Campaign build #13: the repair seams record through
            # the same sink; their records carry kind="seam_attempt"
            # and land in seam_attempts.jsonl, so
            # planner_attempts.jsonl keeps its build #9 shape.
            if record.get("kind") == "seam_attempt":
                self._run_store.append_seam_attempt(run_id, record)
            else:
                self._run_store.append_planner_attempt(run_id, record)

        # Campaign build #29: the defect-lineage recorder rides the
        # same installation pattern — its sink receives the planner's
        # fill-prompt records for this run (drained first, like the
        # attempts: the initial planning ran before this entry point
        # existed), the loop's stage hooks feed it directly, and
        # finalize() in the finally is the backstop that assembles
        # the record even when the run raises.
        recorder = LineageRecorder(self._run_store, run_id)

        def _lineage_sink(record: dict[str, Any]) -> None:
            recorder.handle_sink_record(record)

        with planner_attempt_sink(_attempt_sink), lineage_sink(
            _lineage_sink
        ):
            drain_pending_planner_attempts(_attempt_sink)
            drain_pending_lineage(_lineage_sink)
            try:
                return self._run_plan(
                    plan,
                    contract,
                    run_id=run_id,
                    replan_fn=replan_fn,
                    lineage_recorder=recorder,
                    resume=_resume_state,
                )
            finally:
                recorder.finalize()

    def _run_plan(
        self,
        plan: ExecutionPlan,
        contract: GoalContract,
        *,
        run_id: str | None = None,
        replan_fn: ReplanFn | None = None,
        lineage_recorder: LineageRecorder | None = None,
        resume: dict[str, Any] | None = None,
    ) -> RunResult:
        """run_plan's body (campaign build #9 split it out so the
        public entry can scope the planner attempt sink)."""
        run_id = run_id or new_run_id()
        started = time.monotonic()
        started_at = datetime.now(UTC).isoformat()
        judge = Judge(contract.budget)
        if resume is not None:
            # BACKLOG #167 step 3: this call continues a run from
            # its persisted run_state.json (see resume_run). The
            # judge is the one resume_run restored from the record
            # — counters, per-branch charges, check history — not
            # a fresh judge with a full budget, and the run keeps
            # its original start time. The loop's own locals are
            # restored below, after their initialization.
            judge = resume["judge"]
            started_at = resume["started_at"]
        # Campaign build #29: the defect-lineage recorder run_plan
        # installed (None for direct callers — every lineage hook
        # below is then skipped, and the run is exactly as before).
        lineage = lineage_recorder
        # Track B: the substance critic for this run — injected
        # settings win; otherwise the env decides (the production
        # driver constructs the runner with no critic argument).
        # None means no critic: the loop below is exactly the
        # pre-critic loop.
        critic = (
            self._critic_settings
            if self._critic_settings is not None
            else critic_settings_from_env()
        )

        if len(plan.nodes) > contract.budget.max_nodes:
            raise ValueError(
                f"Plan has {len(plan.nodes)} nodes, over the contract budget "
                f"of {contract.budget.max_nodes}."
            )

        self._run_store.create_run(run_id, contract.model_dump(mode="json"))
        self._log("loop.run.started", run_id=run_id, plan_id=plan.plan_id)

        # Campaign build #26: a plan stamped planning_failure
        # (plan_task_intent's terminal-failure outcome) has no
        # nodes to execute and nothing to re-plan from — planning
        # already recorded the failure (build #17 machinery).
        # Finish the run as that recorded outcome: FAIL, the
        # escalation naming the planning failure, zero versions.
        # Without this, an empty plan would drift through the
        # loop and be measured as something it is not.
        planning_failure = (plan.metadata or {}).get("planning_failure")
        if isinstance(planning_failure, dict) and planning_failure.get(
            "error"
        ):
            escalation = (
                "planning failed before execution: "
                f"{planning_failure['error']}"
            )
            self._log(
                "loop.planning_failure",
                run_id=run_id,
                plan_id=plan.plan_id,
                error=str(planning_failure["error"]),
            )
            self._persist_run_state(
                run_id,
                judge=judge,
                plan=plan,
                version=1,
                attempts=[],
                decision_history=[],
                version_outcomes={},
                version_probe_results={},
                declared_targets_all=set(),
                repair_candidate_versions=set(),
                branch_records={},
                branch_causes={},
                park_first_seen={},
                started_at=started_at,
                finished=True,
            )
            return self._finish_run(
                run_id,
                plan,
                contract,
                version=1,
                attempts=[],
                decision_history=[],
                escalation=escalation,
                started=started,
                started_at=started_at,
                lineage_recorder=lineage_recorder,
            )

        version = 1
        attempts: list[dict[str, Any]] = []
        decision_history: list[dict[str, Any]] = []
        escalation: str | None = None
        # Campaign build #18: per-version outcome facts, probe
        # results, measurements, and produced-file snapshots — the
        # raw material of best-version shipping at run end (see
        # _settle_shipping). Keyed by version; a re-executed
        # version (retry) overwrites its own entry with the newest
        # records, exactly as its measurements accumulate.
        version_outcomes: dict[int, dict[str, Any]] = {}
        # BACKLOG #161 (F-C): each executed version's clause
        # accounting (its own nodes/probes only), recorded beside
        # its outcome facts -- the shipped version's own evidence,
        # which _finish_run checks before the #90 override may
        # label a restored tree's run COMPLETED.
        version_clause_states: dict[int, dict[str, dict[str, Any]]] = {}
        # BACKLOG #90: clause ids verified or waived by ANY version
        # of this run. A re-plan's delta plan replaces the node list,
        # so judging clauses against the final version's nodes alone
        # discards every earlier version's passing verification --
        # the shipped tree is cumulative across versions, and the
        # verdict (and with it the plan label) must be too. The
        # final version's probe results still judge the final tree:
        # promotion in _evaluate_goal never overrides a clause the
        # final evidence marks failed.
        verified_clause_ids: set[str] = set()
        # BACKLOG #172 (slice 2): per-clause evidence accumulated
        # SEPARATELY across versions -- the latest version whose
        # probes were green for the clause, the latest executing-
        # verifier pass (version + node), and the latest version
        # that wrote the clause (an implement node ran). Composed
        # in _evaluate_goal only when the verifier pass is
        # at-or-after the last write (the staleness guard).
        clause_probe_green_version: dict[str, int] = {}
        clause_verifier_pass: dict[str, dict[str, Any]] = {}
        clause_last_write_version: dict[str, int] = {}
        # BACKLOG #96: behavioural nodes that timed out, per
        # version, and versions in which a behavioural node
        # completed successfully. A timed-out behavioural check
        # that no later version re-ran successfully must not let
        # the run reach COMPLETED (r2-03: the only test-run node
        # timed out twice, was dropped from the re-plan scope,
        # and the run still completed on presence checks).
        behavioural_timeouts: list[tuple[int, str]] = []
        behavioural_pass_versions: set[int] = set()
        version_measurements_map: dict[int, list[dict[str, Any]]] = {}
        version_probe_results: dict[int, list[dict[str, Any]]] = {}
        version_snapshots: dict[int, dict[str, bytes | None]] = {}
        declared_targets_all: set[str] = set()
        # BACKLOG #164 (A-1): each accepted delta version's
        # declared write targets, recorded at acceptance; the
        # post-execution snapshot comparison keys on them.
        delta_targets_by_version: dict[int, list[str]] = {}
        paused_at_gate = False
        # Campaign build #32: version numbers a direct-repair
        # pass has registered as candidates. The re-plan path
        # skips them (a plan version never collides with a
        # repair candidate), and a RETRY of the parent plan
        # version leaves the candidate's records untouched.
        repair_candidate_versions: set[int] = set()
        # BACKLOG #167 step 2: run_state.json accumulators. The
        # branch records accumulate across plan versions (a branch's
        # members span every version that touched it); the causes
        # map carries the structured cause stamped at each decision;
        # park_first_seen keeps a park's first-seen timestamp stable
        # across rewrites. _persist_state rewrites run_state.json
        # from the live locals at every decision point, park, and
        # finish — see _persist_run_state.
        branch_records: dict[str, dict[str, Any]] = {}
        branch_causes: dict[str, dict[str, str]] = {}
        # Command-repair build (2026-12-19): cumulative
        # suite_gate_completions for run_state -- the planner stamps
        # the counter per call on surviving plan versions only, so
        # replan firings (5 of 8 in the cdprefix smoke) were
        # counter-invisible. The loop accumulates: the initial plan's
        # stamp counted once per (version, counts), and each re-plan
        # call's brief write-back counted at production time, before
        # validation, so a rejected re-plan's firings still count.
        suite_gate_cumulative: dict[str, int] = {"fired": 0, "not_fired": 0}
        suite_gate_counted_plan_versions: set[tuple[int, int, int]] = set()
        park_first_seen: dict[tuple[str, str, int], str] = {}
        # BACKLOG #167 (per-branch decide): the version provenance
        # map (which branch each plan version was produced to
        # answer — see _persist_run_state's keying rule), the queue
        # of decided-but-not-yet-produced branch re-plans (one
        # branch produces one version at a time; siblings decided
        # in the same pass wait here, budgets already charged), the
        # branches this run has closed for good, and which plan
        # versions already have a re-plan brief file on record.
        version_branches: dict[int, str | None] = {}
        pending_replans: list[dict[str, Any]] = []
        closed_branches: dict[str, dict[str, str]] = {}
        brief_versions_written: set[int] = set()

        if resume is not None:
            # BACKLOG #167 step 3: restore the loop's bookkeeping
            # from the same record and continue at the next plan
            # version — never reusing a version number a repair
            # candidate already registered (build #32's rule,
            # applied to the continuation itself). The accumulators
            # the record does not carry (version snapshots and
            # measurements, the cross-version verified-clause set,
            # behavioural-timeout tracking) restart empty; the
            # continuation's passes re-derive what they need from
            # the carried plan, its recorded measurements, and
            # fresh contract probes.
            version = resume["version"] + 1
            while version in resume["repair_candidate_versions"]:
                version += 1
            attempts = resume["attempts"]
            decision_history = resume["decision_history"]
            version_outcomes = resume["version_outcomes"]
            version_probe_results = resume["version_probe_results"]
            declared_targets_all = resume["declared_targets_all"]
            repair_candidate_versions = resume["repair_candidate_versions"]
            branch_records = resume["branch_records"]
            branch_causes = resume["branch_causes"]
            park_first_seen = resume["park_first_seen"]
            version_branches.update(resume.get("version_branches") or {})

        def _persist_state(**kwargs: Any) -> None:
            # BACKLOG #167 (per-branch decide): every persist carries
            # the branch context the record's keying and finish-time
            # settlement read; a caller may still override it whole.
            kwargs.setdefault(
                "branch_context",
                {
                    "version_branch": version_branches.get(version),
                    "version_branches": version_branches,
                    "closed_branches": closed_branches,
                    "pending_branch_ids": [
                        entry["branch_id"] for entry in pending_replans
                    ],
                    # A gate pause finishes the record for now but
                    # settles nothing: parked/waiting branches must
                    # survive it untouched for the resume.
                    "settle_branches": not paused_at_gate,
                },
            )
            _sgc_plan = (plan.metadata or {}).get("suite_gate_completions")
            if isinstance(_sgc_plan, dict):
                _sgc_key = (
                    version,
                    int(_sgc_plan.get("fired") or 0),
                    int(_sgc_plan.get("not_fired") or 0),
                )
                if (
                    _sgc_key not in suite_gate_counted_plan_versions
                    and (_sgc_key[1] or _sgc_key[2])
                ):
                    suite_gate_counted_plan_versions.add(_sgc_key)
                    suite_gate_cumulative["fired"] += _sgc_key[1]
                    suite_gate_cumulative["not_fired"] += _sgc_key[2]
            if suite_gate_cumulative["fired"] or suite_gate_cumulative["not_fired"]:
                _bc = dict(kwargs.get("branch_context") or {})
                _bc["suite_gate_completions"] = dict(suite_gate_cumulative)
                kwargs["branch_context"] = _bc
            self._persist_run_state(
                run_id,
                judge=judge,
                plan=plan,
                version=version,
                attempts=attempts,
                decision_history=decision_history,
                version_outcomes=version_outcomes,
                version_probe_results=version_probe_results,
                declared_targets_all=declared_targets_all,
                repair_candidate_versions=repair_candidate_versions,
                branch_records=branch_records,
                branch_causes=branch_causes,
                park_first_seen=park_first_seen,
                started_at=started_at,
                **kwargs,
            )

        # M2: before executing, the planner's retrieval — a second run of
        # the same goal must not repeat a measured-failed approach. A node
        # that repeats one without a system repair note escalates before
        # anything runs; the earlier failure is cited, not repeated.
        # A signature match is adjudicated on substance first (see
        # _assess_plan_repeats): a match the substance check clears
        # proceeds, with the historical warning recorded in the plan
        # metadata and the audit log — never silently.
        goal_key = goal_key_for(contract.objective)
        domain = plan.intent.project_type
        if resume is not None:
            # BACKLOG #167 step 3: the repeat assessment guards a
            # SECOND run of the same goal against repeating a
            # measured-failed approach. A resume is the SAME run
            # continuing — its own earlier versions stand in the
            # experiment record by design — so the assessment does
            # not apply here and nothing is escalated or warned.
            repeat, repeat_warnings = None, []
        else:
            repeat, repeat_warnings = self._assess_plan_repeats(
                plan, goal_key, domain
            )
        skip_execution = False
        if repeat is not None:
            escalation = (
                "plan repeats a measured-failed approach for this goal: "
                f"{repeat}; the approach was already tried and failed "
                "(see experiment memory)"
            )
            self._log(
                "loop.memory.duplicate",
                run_id=run_id,
                plan_id=plan.plan_id,
                repeat=repeat,
            )
            skip_execution = True
        elif repeat_warnings:
            metadata = dict(plan.metadata or {})
            metadata["repeated_approach_warnings"] = list(repeat_warnings)
            plan.metadata = metadata
            # Persist now: the executor reloads the plan from the
            # state store, so a metadata change that lives only on
            # this in-memory copy would never reach the run record.
            self._store.save(plan)
            for warning in repeat_warnings:
                self._log(
                    "loop.memory.repeat_warning",
                    run_id=run_id,
                    plan_id=plan.plan_id,
                    warning=warning,
                )

        def _register_closure(
            branch_id: str,
            failure_class: str,
            escalation_text: str,
            sweep_plan: ExecutionPlan,
            failed_node_ids: list[str],
        ) -> None:
            """Record one branch's closure for good (BACKLOG #167):
            the branch joins closed_branches with its cause, its
            branch_causes stamp is set, and its un-run dependents
            in the current plan are swept to SKIPPED naming the
            closing ancestor and cause. Sibling branches are
            untouched.

            QUEUE W W2 (2026-12-29): a BLOCKED closure is scoped
            to the actually-blocked scope (see
            _blocked_closure_applies). The run-scoped ledger's
            blocked error reaches re-plans for branches it never
            judged; a branch whose work nodes all stand COMPLETED
            is not closed by it -- the closure is logged as
            scoped-out and the branch's record, cause, and nodes
            are left exactly as they stand."""
            if failure_class == "blocked" and not _blocked_closure_applies(
                sweep_plan, branch_id
            ):
                self._log(
                    "loop.branch.blocked_closure_scoped_out",
                    run_id=run_id,
                    plan_id=sweep_plan.plan_id,
                    version=version,
                    branch_id=branch_id,
                    escalation=escalation_text,
                )
                return
            closed_branches[branch_id] = {
                "failure_class": failure_class,
                "escalation": escalation_text,
            }
            branch_causes[branch_id] = {
                "cause": failure_class,
                "detail": escalation_text,
            }
            cause_text = (
                f"{failure_class}: {escalation_text}"
                if failure_class
                else escalation_text
            )
            swept = apply_skipped(
                sweep_plan, {nid: cause_text for nid in failed_node_ids}
            )
            if swept:
                self._store.save(sweep_plan)
            self._log(
                "loop.branch.closed",
                run_id=run_id,
                plan_id=sweep_plan.plan_id,
                version=version,
                branch_id=branch_id,
                failure_class=failure_class,
                swept_node_ids=swept,
            )

        def _make_brief(
            branch_key: str,
            failed_node_ids: list[str],
            source_plan: ExecutionPlan,
            source_measurements: list[dict[str, Any]],
            source_version: int,
            probe_failures: list[dict[str, Any]],
            conversion: dict[str, Any] | None,
            conversion_timeout_diagnostics: list[dict[str, Any]],
        ) -> dict[str, Any]:
            """Build one branch's re-plan brief (BACKLOG #167): the
            whole-plan brief construction, scoped to the branch's
            failed nodes and stamped with the branch id, so the
            re-brief path charges the same branch. The first brief
            written for a plan version keeps the canonical brief
            filename; later branches' briefs carry their branch
            id as a suffix."""
            brief = judge.build_replan_brief(
                contract,
                source_plan,
                source_measurements,
                memory=self._memory_store.experiments_for_goal(goal_key, domain),
                plan_version=source_version,
                failed_node_ids=set(failed_node_ids) if failed_node_ids else None,
            )
            # Retry #20: the replan phase starts with a fresh forbidden
            # list, so an approach rejected in initial planning (Flask)
            # came back in the replan. Carry the initial planning's
            # rejected approaches through the plan metadata into the
            # replan brief; replan_from_brief seeds its repair prompts
            # from it and writes the accumulated list back.
            seed = source_plan.metadata.get("rejected_approaches") or []
            if seed:
                brief["seed_forbidden"] = list(seed)
            # Contract pinning: the accepted plan's module
            # contract rides the same metadata -> brief channel
            # as seed_forbidden. The brief renders it as binding
            # and replan_from_brief passes it back into parse,
            # which validates the delta plan against the pin —
            # a re-plan can no longer re-invent the interface
            # it just failed against.
            pinned_contract = source_plan.metadata.get("module_contract")
            if pinned_contract:
                brief["module_contract"] = pinned_contract
            # BACKLOG #113 Fix A: the accepted plan's frozen
            # clause list rides the same metadata -> brief
            # channel, so the re-plan judges the SAME clause
            # ids the verdict gate will — re-extracting specs
            # against the current worktree drifts every id
            # when the run created a goal-named file (#112).
            pinned_clauses = source_plan.metadata.get(CLAUSES_METADATA_KEY)
            if pinned_clauses:
                brief[CLAUSES_METADATA_KEY] = pinned_clauses
            # Campaign build #6: the current version's clause-
            # probe failures ride every re-plan brief verbatim
            # (clause id, probe kind, detail) — the judge's
            # uncovered-clause list embeds them as reasons, but
            # the raw records are the evidence a repair targets.
            if probe_failures:
                brief["contract_probe_failures"] = [
                    dict(record) for record in probe_failures
                ]
                # Campaign build #12: when the failures name
                # exactly one produced file, the derived
                # suspect map rides the brief too. The repair
                # seams read it as their targeting evidence —
                # a node timeout names no suspect and no
                # failing tests, but the probe's failed flows
                # name both — and the brief prompt renders it
                # as the delta's target list when the seams
                # decline. Derived from the probe records by
                # the clause layer, never from model output.
                probe_suspect = probe_suspect_map(probe_failures)
                if probe_suspect is not None:
                    brief["probe_suspect"] = probe_suspect
                    self._log(
                        "loop.replan.probe_suspect",
                        run_id=run_id,
                        plan_id=source_plan.plan_id,
                        version=source_version,
                        file=probe_suspect["file"],
                        flows=[
                            entry["flow"]
                            for entry in probe_suspect["flows"]
                        ],
                    )
            # Campaign build #6: a converted escalation's brief
            # also carries the conversion record and the timeout
            # diagnostics — why this re-plan exists and the wall
            # the previous version hit.
            if conversion is not None:
                brief["escalation_conversion"] = dict(conversion)
                brief["timeout_diagnostics"] = (
                    conversion_timeout_diagnostics
                )
            # BACKLOG #143 Bundle 2: preserve the re-plan brief
            # in the run dir BEFORE the re-planner runs.
            # Diagnosis #142 found the brief unrecoverable
            # post-hoc (no uncovered_clauses anywhere under the
            # run dir), which made the re-plan split's inputs
            # un-diagnosable; the brief as the judge built it is
            # now part of the run record.
            brief["branch_id"] = branch_key
            if source_version in brief_versions_written:
                self._run_store.write_replan_brief(
                    run_id, source_version, brief, branch_id=branch_key
                )
            else:
                brief_versions_written.add(source_version)
                self._run_store.write_replan_brief(run_id, source_version, brief)
            return brief

        def _produce_replan(
            entry: dict[str, Any],
        ) -> tuple[str, tuple[str, str] | None]:
            """Produce one queued branch re-plan (BACKLOG #167):
            the re-plan production path — seams, re-planner, delta
            validation, substitution stamping, acceptance — for
            the branch whose brief the entry carries. Returns
            ("produced", None) with the new version live, or
            ("closed", (failure_class, escalation)) when the
            production itself failed: the failure closes the
            entry's branch (its cause is stamped here), never
            the run."""
            nonlocal plan, version
            entry_branch: str = entry["branch_id"]
            entry_plan: ExecutionPlan = entry["source_plan"]
            brief: dict[str, Any] = entry["brief"]
            conversion = entry["conversion"]
            replan = replan_fn or (lambda b: replan_from_brief(b))
            # Campaign build #29: which path produced the delta
            # (the repair seams, the whole-task re-planner, or an
            # injected replan_fn), recorded for the lineage
            # record at acceptance/rejection below. Recorder
            # input only — no loop decision reads it.
            replan_source: str | None = None
            new_nodes: list[PlanNode] | None = None
            # Campaign build #2: the repair seams record WHY
            # they declined into this list (one structured
            # record per declined attempt); the records are
            # audit-logged below and stamped into the new
            # version's metadata. An injected replan_fn skips
            # the seams entirely, so the list stays empty then.
            repair_declines: list[dict[str, Any]] = []
            # BACKLOG #164 (A-4): the declaration self-repair
            # annotations applied to this delta, if any;
            # stamped into the new version's metadata below.
            declaration_self_repairs: list[dict[str, Any]] | None = None
            command_repair_record: dict[str, Any] | None = None
            declines_logged = 0
            # Campaign build #3: the bypass itself is now a
            # recorded fact, not an empty list's silence. Every
            # exam arm through #11 injected replan_fn and so
            # never exercised the seams; the firing/decline
            # accounting is only complete when the bypass is
            # stamped alongside the declines it replaced.
            seams_bypassed: dict[str, Any] | None = None
            if replan_fn is not None:
                seams_bypassed = {
                    "reason": "replan_fn_injected",
                    "version": version,
                }
                self._log(
                    "loop.replan.seams_bypassed",
                    run_id=run_id,
                    plan_id=plan.plan_id,
                    version=version,
                    reason="replan_fn_injected",
                )
            if replan_fn is None:
                # Cycle 8: before re-planning the whole task, try
                # repairing only the node that produced the code a
                # measurement failed on — the definition as it
                # stands on disk plus the failure's diagnostics,
                # in one focused call. The attempt rides THIS
                # re-plan decision: replans_used was incremented
                # above, before either path runs, so a local
                # repair and a whole-task re-plan each cost
                # exactly one budget unit, never two. Any doubt
                # in the local path returns None and the
                # whole-task re-plan below runs exactly as
                # before. An injected replan_fn is a caller
                # override of the whole re-plan step, so the
                # local seam — part of the default path — is not
                # attempted under it.
                new_nodes = try_local_repair(
                    entry_plan, brief, declines=repair_declines
                )
                if new_nodes is not None:
                    replan_source = "local_repair"
                    self._log(
                        "loop.replan.local_repair",
                        run_id=run_id,
                        plan_id=plan.plan_id,
                        version=version,
                    )
                if new_nodes is None:
                    declines_logged = self._log_decline_records(
                        repair_declines,
                        run_id,
                        plan.plan_id,
                        version,
                        declines_logged,
                    )
                    # Scoped-edit repair (campaign step 1): when
                    # the single-definition seam cannot identify
                    # its window, try editing the one suspect
                    # file the failing tests exercise — the
                    # model returns search/replace blocks, never
                    # a whole file. Same budget unit (the
                    # increment above already paid for this
                    # re-plan decision); any doubt returns None
                    # and the whole-task re-plan below runs
                    # exactly as before.
                    new_nodes = try_scoped_edit_repair(
                        entry_plan, brief, declines=repair_declines
                    )
                    if new_nodes is not None:
                        replan_source = "scoped_edit_repair"
                        self._log(
                            "loop.replan.scoped_edit_repair",
                            run_id=run_id,
                            plan_id=plan.plan_id,
                            version=version,
                        )
                    else:
                        declines_logged = self._log_decline_records(
                            repair_declines,
                            run_id,
                            plan.plan_id,
                            version,
                            declines_logged,
                        )
            if new_nodes is None:
                replan_source = (
                    "injected_replan_fn"
                    if replan_fn is not None
                    else "replan_from_brief"
                )
                new_nodes, _replan_escalation = self._replan_with_rebrief(
                    replan, brief, judge,
                    run_id=run_id, plan_id=plan.plan_id,
                    version=entry["source_version"],
                    progressed=entry["branch_progressed"],
                )
                if _replan_escalation is not None:
                    _fc = _replan_failure_class(_replan_escalation)
                    branch_causes[entry_branch] = {
                        "cause": _fc,
                        "detail": _replan_escalation,
                    }
                    _persist_state()
                    return "closed", (_fc, _replan_escalation)
            _sgc_brief = brief.get("suite_gate_completions")
            if isinstance(_sgc_brief, dict) and (
                _sgc_brief.get("fired") or _sgc_brief.get("not_fired")
            ):
                suite_gate_cumulative["fired"] += int(
                    _sgc_brief.get("fired") or 0
                )
                suite_gate_cumulative["not_fired"] += int(
                    _sgc_brief.get("not_fired") or 0
                )
            rejection = judge.validate_delta_plan(
                brief,
                new_nodes,
                known_failure_records=(
                    self._memory_store.executed_approach_records(
                        goal_key, domain
                    )
                ),
                # BACKLOG #163: the materialized-diff limb
                # judges the delta against the tree it would
                # land on -- this plan's recorded repo root.
                repo_root=(entry_plan.metadata or {}).get("repo_root"),
            )
            if (
                rejection is not None
                and 'declaring no "implements" clauses' in rejection
            ):
                # BACKLOG #164 (A-4): before the rejection
                # counts, ONE system annotation attempt -- when
                # every offending node's missing declaration is
                # mechanically derivable (its own verifies),
                # the judge annotates it and the delta is
                # re-validated once. A clean re-validation
                # accepts (the annotations ride the new
                # version's metadata); anything else keeps the
                # original rejection untouched.
                _annotations = judge.declaration_self_repair(
                    brief,
                    new_nodes,
                    clauses_from_metadata(entry_plan.metadata),
                )
                if _annotations is not None:
                    _retry_rejection = judge.validate_delta_plan(
                        brief,
                        new_nodes,
                        known_failure_records=(
                            self._memory_store.executed_approach_records(
                                goal_key, domain
                            )
                        ),
                        repo_root=(entry_plan.metadata or {}).get(
                            "repo_root"
                        ),
                    )
                    if _retry_rejection is None:
                        rejection = None
                        declaration_self_repairs = _annotations
                        self._log(
                            "loop.replan.declaration_self_repair",
                            run_id=run_id,
                            plan_id=plan.plan_id,
                            version=version,
                            nodes=[
                                record["node"]
                                for record in _annotations
                            ],
                        )
            if (
                rejection is not None
                and "materialized_test_only_delta" in rejection
                and localized_recovery_enabled()
                and getattr(judge, "command_repair_delta", None) is not None
            ):
                # Command-repair delta (2026-12-19, cdprefix-smoke
                # diagnosis): the #163 rejection stands for the
                # delta as emitted, but when every declared impl
                # write is a byte-identical no-op and the delta
                # carries a changed command for a failing command
                # node, the delta proceeds on the command change
                # alone -- the no-op impl writes (and the un-noted
                # test writes) are dropped, not materialized. The
                # reduced delta is re-validated in full; anything
                # else keeps the original rejection untouched.
                # Command-grounding feedback (2026-12-20,
                # commandgrounding smoke diagnosis): when grounding
                # refuses the salvage, the refusal is observable and
                # fed back -- ONE audit event per refusal, the
                # refusal stamped into the brief, and one rebrief
                # retry inside this same re-plan budget unit whose
                # delta is judged (and, if it again takes the #163
                # shape, salvaged) exactly as the first was. What
                # the salvage accepts or rejects does not change;
                # a second grounding refusal stands terminally.
                _grounding_fed_back = False
                while True:
                    _salvage = judge.command_repair_delta(
                        brief,
                        new_nodes,
                        repo_root=(entry_plan.metadata or {}).get(
                            "repo_root"
                        ),
                    )
                    if _salvage is not None:
                        _stripped, _record = _salvage
                        _retry_rejection = judge.validate_delta_plan(
                            brief,
                            _stripped,
                            known_failure_records=(
                                self._memory_store.executed_approach_records(
                                    goal_key, domain
                                )
                            ),
                            repo_root=(entry_plan.metadata or {}).get(
                                "repo_root"
                            ),
                        )
                        if _retry_rejection is None:
                            new_nodes = _stripped
                            rejection = None
                            command_repair_record = _record
                            self._log(
                                "loop.replan.command_repair_delta",
                                run_id=run_id,
                                plan_id=plan.plan_id,
                                version=version,
                                dropped_impl_paths=_record[
                                    "dropped_impl_paths"
                                ],
                                command_nodes=[
                                    c["node"]
                                    for c in _record["command_changes"]
                                ],
                            )
                        break
                    _grounding = None
                    if getattr(
                        judge,
                        "command_repair_grounding_rejection",
                        None,
                    ) is not None:
                        _grounding = (
                            judge.command_repair_grounding_rejection(
                                brief,
                                new_nodes,
                                repo_root=(
                                    entry_plan.metadata or {}
                                ).get("repo_root"),
                            )
                        )
                    if _grounding is None:
                        break
                    self._log(
                        "loop.replan.command_repair_grounding_rejected",
                        run_id=run_id,
                        plan_id=plan.plan_id,
                        version=version,
                        unresolved_target=_grounding[
                            "unresolved_target"
                        ],
                        kept_command=_grounding["kept_command"],
                        candidate_target=_grounding[
                            "candidate_target"
                        ],
                        candidate_path=_grounding["candidate_path"],
                    )
                    _feedback = (
                        "command-repair salvage was refused by "
                        "tree-grounding: the kept command "
                        f"'{_grounding['kept_command']}' targets "
                        "unittest module "
                        f"'{_grounding['unresolved_target']}', which "
                        "does not resolve against the standing "
                        "tree, so the materialized_test_only_delta "
                        "(#163) rejection stands for that delta"
                    )
                    if _grounding["candidate_target"]:
                        _feedback += (
                            "; the delta's own test write "
                            f"{_grounding['candidate_path']} gives "
                            "unittest "
                            f"target '{_grounding['candidate_target']}'"
                            " -- target that module instead"
                        )
                    brief[
                        "command_repair_grounding_feedback"
                    ] = _feedback
                    if _grounding_fed_back:
                        # One feedback retry per re-plan decision;
                        # a second refusal is logged above and the
                        # original rejection stands terminally.
                        break
                    _grounding_fed_back = True
                    new_nodes, _replan_escalation = (
                        self._replan_with_rebrief(
                            replan, brief, judge,
                            run_id=run_id, plan_id=plan.plan_id,
                            version=entry["source_version"],
                            progressed=entry["branch_progressed"],
                        )
                    )
                    if _replan_escalation is not None:
                        _fc = _replan_failure_class(
                            _replan_escalation
                        )
                        branch_causes[entry_branch] = {
                            "cause": _fc,
                            "detail": _replan_escalation,
                        }
                        _persist_state()
                        return "closed", (
                            _fc,
                            _replan_escalation,
                        )
                    rejection = judge.validate_delta_plan(
                        brief,
                        new_nodes,
                        known_failure_records=(
                            self._memory_store.executed_approach_records(
                                goal_key, domain
                            )
                        ),
                        repo_root=(entry_plan.metadata or {}).get(
                            "repo_root"
                        ),
                    )
                    if (
                        rejection is None
                        or "materialized_test_only_delta"
                        not in rejection
                    ):
                        break
            if rejection is not None and replan_source == "replan_from_brief":
                # BACKLOG #151 Fix C: a first-hit stagnation
                # rejection is feedback, not a verdict. The
                # judge's gate message rides back into the
                # brief and the whole-task re-planner gets one
                # retry inside the same re-plan budget unit
                # (the seams precedent: attempts within one
                # re-plan decision cost one unit, never two).
                # A second stagnation hit on the same episode,
                # or any other rejection, falls through to the
                # terminal block below unchanged. Seam-produced
                # and injected deltas keep the terminal
                # behaviour: the seams are already the focused
                # path, and an injected replan_fn is a caller
                # override whose contract is one call.
                feedback = judge.stagnation_feedback_for(
                    brief, rejection
                )
                if feedback is not None:
                    if lineage is not None:
                        lineage.plan_rejected(
                            version,
                            source=replan_source,
                            rejection=feedback,
                            repair_declines=repair_declines,
                        )
                    self._log(
                        "loop.replan.stagnation_feedback",
                        run_id=run_id,
                        plan_id=plan.plan_id,
                        version=version,
                    )
                    brief["stagnation_feedback"] = feedback
                    new_nodes, _replan_escalation = self._replan_with_rebrief(
                        replan, brief, judge,
                        run_id=run_id, plan_id=plan.plan_id,
                        version=entry["source_version"],
                        progressed=entry["branch_progressed"],
                    )
                    if _replan_escalation is not None:
                        _fc = _replan_failure_class(_replan_escalation)
                        branch_causes[entry_branch] = {
                            "cause": _fc,
                            "detail": _replan_escalation,
                        }
                        _persist_state()
                        return "closed", (_fc, _replan_escalation)
                    rejection = judge.validate_delta_plan(
                        brief,
                        new_nodes,
                        known_failure_records=(
                            self._memory_store.executed_approach_records(
                                goal_key, domain
                            )
                        ),
                        repo_root=(entry_plan.metadata or {}).get(
                            "repo_root"
                        ),
                    )
            if rejection is not None:
                if lineage is not None:
                    # Campaign build #29: a rejected delta is a
                    # lineage fact too — the diagnosis was
                    # answered with a plan the judge refused.
                    lineage.plan_rejected(
                        version,
                        source=replan_source,
                        rejection=rejection,
                        repair_declines=repair_declines,
                    )
                try:
                    _record_planner_attempt(phase="replan_skeleton", attempt=0, outcome="rejected", response_text="", errors=[f"terminal delta rejection: {rejection}"])
                except Exception:  # noqa: BLE001 -- observability never fails a run
                    pass
                _closure_escalation = f"delta plan rejected: {rejection}"
                branch_causes[entry_branch] = {
                    "cause": "delta_rejected",
                    "detail": _closure_escalation,
                }
                _persist_state()
                return "closed", ("delta_rejected", _closure_escalation)
            version += 1
            # Campaign build #32: a plan version never takes
            # a number a direct-repair candidate registered.
            while version in repair_candidate_versions:
                version += 1
            # BACKLOG #164 (A-1): the accepted delta's declared
            # write targets, recorded at acceptance (a RETRY
            # decision re-executes this same version without
            # passing here, and is never re-judged).
            delta_targets_by_version[version] = sorted(
                write_targets_for_nodes(new_nodes)
            )
            metadata = dict(plan.metadata or {})
            if repair_declines:
                # Campaign build #2: why each repair seam
                # declined rides into the new version's
                # metadata, next to the repeat warnings below —
                # never silently. (When the judge rejects the
                # delta there is no new version to stamp; the
                # audit events above still carry the records.)
                metadata["repair_declines"] = [
                    dict(record) for record in repair_declines
                ]
            if command_repair_record:
                metadata["command_repair_delta"] = dict(command_repair_record)
            if declaration_self_repairs:
                # BACKLOG #164 (A-4): the system's declaration
                # annotations ride the new version's metadata,
                # next to the seam accounting -- recorded,
                # never silent.
                metadata["declaration_self_repairs"] = [
                    dict(record)
                    for record in declaration_self_repairs
                ]
            if conversion is not None:
                # Campaign build #6: the conversion record rides
                # the new version's metadata, next to the seam
                # accounting — a version that exists because an
                # escalation was converted says so.
                metadata["escalation_conversion"] = dict(conversion)
            if seams_bypassed is not None:
                # Campaign build #3: the bypass record rides
                # the same channel — a version produced under
                # an injected replan_fn says so in its metadata.
                metadata["seams_bypassed"] = dict(seams_bypassed)
            if brief.get("rejected_approaches"):
                metadata["rejected_approaches"] = list(
                    brief["rejected_approaches"]
                )
            if brief.get("replan_clause_coverage"):
                # Campaign build #7: the accepted re-plan's
                # declared clause coverage (the brief write-back
                # from replan_from_brief: the open clauses it was
                # assigned and the implements/verifies it
                # declared), appended per version next to the
                # frozen clause list the wholesale metadata copy
                # above already carries. The record is the
                # delta's claim; the verdict gate's per-version
                # clause accounting and the probes judge the
                # new version's actual state independently.
                coverage_history = metadata.get("replan_clause_coverage")
                coverage_history = (
                    list(coverage_history)
                    if isinstance(coverage_history, list)
                    else []
                )
                coverage_record = dict(brief["replan_clause_coverage"])
                coverage_record["plan_version"] = version
                coverage_history.append(coverage_record)
                metadata["replan_clause_coverage"] = coverage_history
            if brief.get("intent_corrections"):
                # Campaign build #11: the accepted re-plan's
                # deterministic skeleton-intent corrections
                # (the brief write-back from replan_from_brief:
                # the declared intents parse corrected against
                # the tree), appended per version next to the
                # coverage record above — each entry gains the
                # version whose delta declared it, so the run
                # record shows which versions needed the
                # system's correction and why.
                correction_history = metadata.get("intent_corrections")
                correction_history = (
                    list(correction_history)
                    if isinstance(correction_history, list)
                    else []
                )
                for correction in brief["intent_corrections"]:
                    correction_record = dict(correction)
                    correction_record["plan_version"] = version
                    correction_history.append(correction_record)
                metadata["intent_corrections"] = correction_history
            sub_pending: list[dict[str, Any]] = []
            sub_declarations = declared_substitutions(brief, new_nodes)
            if sub_declarations:
                # BACKLOG #167 step 4 (blocked-branch design
                # §5): the loop writes the substitution record
                # from the brief's declared fields at delta
                # acceptance. The judge has already validated
                # the declaration's completeness
                # (validate_delta_plan: no record, no
                # stand-in). What is resolved here, against the
                # outgoing plan, is the record's context — the
                # branch the blocked node belongs to and the
                # blocked node's recorded cause — and the
                # stand-in is bound to the blocked node
                # (responds_to) when the system has not bound
                # it already, so the branch accounting credits
                # its work to the branch it answers. The record
                # itself is stamped after build_execution_plan
                # (below): normalization renames every delta
                # node, and the record must name the id the
                # stand-in actually runs under.
                sub_registry = build_registry(entry_plan)
                sub_known: dict[str, str] = {}
                for acc_key, acc in branch_records.items():
                    for _v, _nid in acc["members"]:
                        sub_known.setdefault(_nid, acc_key)
                old_nodes = entry_plan.node_map()
                new_by_id = {node.id: node for node in new_nodes}
                brief_errors = {
                    str(entry.get("id")): entry.get("error")
                    for entry in brief.get("failed_nodes") or []
                    if isinstance(entry, dict)
                }
                for entry in sub_declarations:
                    declaration = entry["declaration"]
                    standin = new_by_id[entry["node_id"]]
                    blocked_id = str(
                        declaration.get("blocked_node_id") or ""
                    )
                    blocked_node = old_nodes.get(blocked_id)
                    if (
                        blocked_node is not None
                        and blocked_node.responds_to
                        and blocked_node.responds_to in sub_known
                    ):
                        sub_branch = sub_known[blocked_node.responds_to]
                    elif blocked_node is not None:
                        sub_branch = sub_registry.branch_key(
                            blocked_node.id
                        )
                    else:
                        sub_branch = blocked_id
                    if not standin.responds_to:
                        standin.responds_to = blocked_id
                    sub_reason = str(
                        brief_errors.get(blocked_id)
                        or (
                            blocked_node.error
                            if blocked_node is not None
                            else ""
                        )
                        or ""
                    )
                    sub_pending.append(
                        {
                            "declaration": declaration,
                            "branch_id": sub_branch,
                            "reason": sub_reason,
                            "blocked_node_id": blocked_id,
                        }
                    )
            if judge.repeat_warnings:
                # Cross-run signature matches the substance check
                # cleared: the historical warnings ride into the
                # new version's metadata, never silently.
                metadata["repeated_approach_warnings"] = list(
                    judge.repeat_warnings
                )
                for warning in judge.repeat_warnings:
                    self._log(
                        "loop.memory.repeat_warning",
                        run_id=run_id,
                        plan_id=plan.plan_id,
                        warning=warning,
                    )
                judge.repeat_warnings.clear()
            if lineage is not None:
                # Campaign build #29: the accepted delta — its
                # path, its nodes' bindings, and the brief's
                # write-backs (the planner's coverage claim and
                # emission record, next to which the new plan's
                # own binding, recorded at the next pass's top,
                # is the fact).
                lineage.plan_accepted(
                    version,
                    source=replan_source,
                    nodes=self._lineage_node_records(new_nodes),
                    coverage_writeback=brief.get(
                        "replan_clause_coverage"
                    ),
                    plan_emission=brief.get("plan_emission"),
                    repair_declines=repair_declines,
                    seams_bypassed=seams_bypassed,
                )
            plan = build_execution_plan(
                entry_plan.intent, new_nodes, plan_id=entry_plan.plan_id, metadata=metadata
            )
            if sub_pending:
                # BACKLOG #167 step 4: the records are stamped
                # now, from the built plan — build_execution_plan
                # normalizes (renames) every delta node, and
                # the record names the id the stand-in runs
                # under. The stand-in is found by its
                # declaration, which rides the node's inputs
                # through normalization untouched. The records
                # land in the new version's metadata, next to
                # the seam accounting, and are copied forward
                # into every later version — the record
                # survives version replacement.
                sub_history = [
                    dict(record)
                    for record in substitutions_from_metadata(
                        plan.metadata
                    )
                ]
                for pending in sub_pending:
                    declaration = pending["declaration"]
                    standin = None
                    for candidate in plan.nodes:
                        carried = node_substitution_declaration(
                            candidate
                        )
                        if carried is declaration or (
                            isinstance(carried, dict)
                            and carried == declaration
                        ):
                            standin = candidate
                            break
                    record = build_substitution_record(
                        declaration,
                        node_id=(
                            standin.id
                            if standin is not None
                            else pending["blocked_node_id"]
                        ),
                        branch_id=pending["branch_id"],
                        reason=pending["reason"],
                        plan_version=version,
                        recorded_at=datetime.now(UTC).isoformat(),
                    )
                    sub_history.append(record)
                    self._log(
                        "loop.replan.substitution_recorded",
                        run_id=run_id,
                        plan_id=plan.plan_id,
                        version=version,
                        substitution=record["id"],
                        node_id=record["node_id"],
                        blocked_node_id=pending["blocked_node_id"],
                        branch_id=pending["branch_id"],
                    )
                plan.metadata[SUBSTITUTIONS_METADATA_KEY] = sub_history
            self._store.save(plan)
            version_branches[version] = entry_branch
            return "produced", None

        while not skip_execution:
            self._run_store.write_plan_version(run_id, version, plan)
            self._log(
                "loop.plan.version",
                run_id=run_id,
                plan_id=plan.plan_id,
                version=version,
            )
            if lineage is not None:
                # Campaign build #29: record this plan version's
                # node -> clause bindings — and, before version 1
                # executes, the baseline tree the run started from
                # (version 1's parent). Read-only observation: the
                # baseline snapshot uses a throwaway target set, so
                # the loop's own accumulator is untouched.
                if version == 1:
                    lineage.note_baseline(
                        self._snapshot_version_tree(plan, set())
                    )
                lineage.plan_written(
                    version, self._lineage_node_records(plan.nodes)
                )
            before = {n.id: n.status for n in plan.nodes}
            # Track B (GAN critic): an accepted version's write
            # nodes are measured for substance before they
            # execute. A hollow verdict fails those nodes with
            # critic measurements (see _critic_review) and the
            # version does not execute — the judge below
            # consumes the failure exactly as an executed one.
            # No critic configured, no hollow verdict, or a
            # degraded critic all fall through to the executor
            # unchanged.
            if critic is not None and self._critic_review(
                plan, contract, critic, run_id=run_id, version=version
            ):
                plan.status = PlanStatus.FAILED
                plan.touch()
                self._store.save(plan)
            else:
                executor = Executor(
                    self._store,
                    self._registry,
                    max_concurrency=self._max_concurrency,
                    run_store=self._run_store,
                    run_id=run_id,
                    custom_checkers=self._custom_checkers,
                    audit_logger=self._audit_logger,
                    plan_version=version,
                    gate_callback=self._gate_callback_for(run_id, plan.plan_id),
                )
                plan = asyncio.run(executor.run(plan.plan_id))
            ran = [
                n
                for n in plan.nodes
                if before.get(n.id) != n.status
                and n.status in (PlanStatus.COMPLETED, PlanStatus.FAILED)
            ]
            judge.record_pass(ran)
            all_measurements = self._run_store.read_measurements(run_id)
            version_measurements = [
                m for m in all_measurements if m.get("plan_version", 1) == version
            ]
            progressed = judge.progress.observe(version_measurements)
            # BACKLOG #167 (per-branch decide): the same observation,
            # kept per branch — each branch's stall counter reads
            # only its own nodes' measurements, keyed by the
            # effective branch key (responds_to, then this version's
            # provenance, then the registry).
            branch_progressed: dict[str, bool] = {}
            _pass_registry = build_registry(plan)
            _pass_provenance = version_branches.get(version)
            _node_branch: dict[str, str] = {}

            def _pass_key(node: PlanNode) -> str:
                if node.responds_to:
                    known_now: dict[str, str] = {}
                    for _acc_key, _acc in branch_records.items():
                        for _v, _nid in _acc["members"]:
                            known_now.setdefault(_nid, _acc_key)
                    _target = known_now.get(node.responds_to)
                    if _target is not None and (
                        _pass_provenance is None or _target == _pass_provenance
                    ):
                        return _target
                if _pass_provenance is not None:
                    return _pass_provenance
                return _pass_registry.branch_key(node.id)

            for _node in plan.nodes:
                _node_branch[_node.id] = _pass_key(_node)
            _by_branch: dict[str, list[dict[str, Any]]] = {}
            for _m in version_measurements:
                _bk = _node_branch.get(str(_m.get("node_id") or ""))
                if _bk is not None:
                    _by_branch.setdefault(_bk, []).append(_m)
            for _bk, _ms in _by_branch.items():
                branch_progressed[_bk] = judge.progress.observe_branch(_bk, _ms)
            attempts.append(
                {
                    "version": version,
                    "status": plan.status.value,
                    "failed": [n.id for n in plan.nodes if n.status == PlanStatus.FAILED],
                    "verdicts": {
                        m.get("node_id"): m.get("verdict") for m in version_measurements
                    },
                }
            )
            if lineage is not None:
                # Campaign build #29: this version's execution pass,
                # per node — the status across the pass, the failure
                # text, the measurement verdict, and the write
                # handlers' merged outputs (path, bytes_written).
                lineage.version_executed(
                    version,
                    [
                        {
                            "id": n.id,
                            "status_before": (
                                before[n.id].value
                                if n.id in before
                                else None
                            ),
                            "status_after": n.status.value,
                            "error": n.error,
                            "verdict": (n.measurement or {}).get(
                                "verdict"
                            ),
                            "exit_code": n.exit_code,
                            "duration_s": n.duration_s,
                            "path": (n.inputs or {}).get("path"),
                            "bytes_written": (n.inputs or {}).get(
                                "bytes_written"
                            ),
                        }
                        for n in plan.nodes
                    ],
                )

            # Campaign build #3: the deterministic contract probes
            # run against the tree this version produced — outside
            # the model's self-written tests — and their results
            # are stamped into the plan metadata, where the judge's
            # brief and the verdict gate read them. A completed
            # plan with failing probes has NOT met the contract,
            # whatever its own nodes report.
            probe_failures_now = self._run_contract_probes(run_id, plan, version)
            if lineage is not None:
                # Campaign build #29: this version's probe results
                # are the run's diagnoses — the failing records are
                # the defects every later stage is accountable to.
                _probe_results = (plan.metadata or {}).get(
                    PROBE_RESULTS_METADATA_KEY
                )
                lineage.diagnosis(
                    version,
                    (
                        _probe_results
                        if isinstance(_probe_results, list)
                        else []
                    ),
                    probe_failures_now,
                )

            # Campaign build #18: record this version's outcome
            # facts and snapshot its produced files, so the run can
            # ship its best measured version instead of blindly
            # shipping its last (see _settle_shipping). The facts
            # come from the records above — measurements and probe
            # results — never from the plan's own account of itself.
            probe_results_now = (plan.metadata or {}).get(
                PROBE_RESULTS_METADATA_KEY
            )
            probe_results_list = (
                probe_results_now if isinstance(probe_results_now, list) else []
            )
            version_probe_results[version] = [
                dict(record) for record in probe_results_list
            ]
            version_measurements_map[version] = list(version_measurements)
            for _node in plan.nodes:
                if (
                    _node.status == PlanStatus.FAILED
                    and _is_timeout(_node)
                    and _node_is_behavioural(_node)
                ):
                    behavioural_timeouts.append((version, _node.id))
                if _node_behaviourally_passed(_node):
                    behavioural_pass_versions.add(version)
            _clauses_now = clauses_from_metadata(plan.metadata)
            if _clauses_now:
                _states_now = clause_states(
                    _clauses_now, plan.nodes, probe_results_list
                )
                verified_clause_ids.update(
                    cid
                    for cid, info in _states_now.items()
                    if info["state"] in ("verified", "waived")
                )
                _evidence_now = clause_evidence(
                    _clauses_now, plan.nodes, probe_results_list
                )
                for _cid, _ev in _evidence_now.items():
                    if _ev["probe_green"]:
                        clause_probe_green_version[_cid] = version
                    for _nid in _ev["executing_verifier_pass_nodes"]:
                        clause_verifier_pass[_cid] = {
                            "version": version,
                            "node": _nid,
                        }
                    if _ev["write_nodes"]:
                        clause_last_write_version[_cid] = version
                version_clause_states[version] = _clause_state_records(
                    _states_now
                )
            version_outcomes[version] = {
                "version": version,
                "probe_green": sum(
                    1 for record in probe_results_list if record.get("ok")
                ),
                "probe_total": len(probe_results_list),
                "failed_nodes": (
                    len(attempts[-1]["failed"]) if attempts else 0
                ),
                "failed_criteria": sum(
                    1
                    for measurement in version_measurements
                    for result in measurement.get("results") or []
                    if isinstance(result, dict)
                    and result.get("measured")
                    and not result.get("passed")
                ),
            }
            snapshot = self._snapshot_version_tree(plan, declared_targets_all)
            if snapshot is not None:
                version_snapshots[version] = snapshot
            _noop_targets = delta_targets_by_version.get(version)
            if _noop_targets and snapshot is not None:
                # BACKLOG #164 (A-1): a repair/re-plan version whose
                # materialized diff is empty on every target it
                # declared counts as a failed attempt -- noted on
                # the judge (which carries it into the next brief
                # and the stagnation accounting), audit-logged, and
                # marked on this version's attempt record.
                _previous_keys = [
                    key for key in version_snapshots if key < version
                ]
                if _previous_keys:
                    _noop_record = _repair_noop_record(
                        version,
                        _noop_targets,
                        version_snapshots[max(_previous_keys)],
                        snapshot,
                    )
                    if _noop_record is not None:
                        judge.note_repair_noop(
                            version=_noop_record["version"],
                            targets=_noop_record["targets"],
                            materialized_diff_hash=_noop_record[
                                "materialized_diff_hash"
                            ],
                        )
                        self._log(
                            "loop.replan.repair_noop",
                            run_id=run_id,
                            plan_id=plan.plan_id,
                            version=version,
                            targets=_noop_record["targets"],
                            materialized_diff_hash=_noop_record[
                                "materialized_diff_hash"
                            ],
                        )
                        if attempts and attempts[-1].get("version") == version:
                            attempts[-1]["repair_noop"] = _noop_record
            if lineage is not None:
                # Campaign build #29: the version as a candidate —
                # its outcome facts (the rank inputs), its tree, and
                # its parentage, from the records above.
                lineage.version_verified(
                    version, version_outcomes[version], snapshot
                )

            # Campaign build #32: direct repair obligations run
            # HERE — after this version's outcome and candidate
            # are recorded, before the gate check below. Arm #40
            # is why the placement matters: its run escalated at
            # an approval gate on a plan node with every diagnosed
            # defect outstanding, and no repair of any kind was
            # ever attempted. The gate still guards its node —
            # nothing at or below the check changes; the
            # obligations are a separate, already-authorized
            # loop-internal activity (patch-form edits inside
            # the workspace, the same class the repair seams
            # perform), not a way around the gate. A candidate
            # the pass registers is judged by the same probes
            # and the same selection as this version was.
            repair = self._direct_repair_pass(
                run_id,
                plan,
                parent_version=version,
                failures=probe_failures_now,
                goal_text=contract.objective,
                declared_targets_all=declared_targets_all,
                version_outcomes=version_outcomes,
                version_measurements_map=version_measurements_map,
                version_probe_results=version_probe_results,
                version_snapshots=version_snapshots,
                version_clause_states=version_clause_states,
                repair_candidate_versions=repair_candidate_versions,
                lineage_recorder=lineage,
            )
            if repair is not None:
                attempts.append(
                    {
                        "version": repair["version"],
                        "status": "direct_repair",
                        "failed": [],
                        "verdicts": {},
                    }
                )
                # The tree on disk is now the candidate's: the
                # completed check and any re-plan brief below
                # judge the candidate's probe failures, not the
                # parent version's stale ones.
                probe_failures_now = repair["failures"]

            _persist_state()

            # M4: a node paused at a gate ends this pass — the run waits
            # for a human decision, it does not push through.
            awaiting = [
                n for n in plan.nodes if n.status == PlanStatus.AWAITING_APPROVAL
            ]
            if awaiting:
                node = awaiting[0]
                packets = [
                    pkt
                    for pkt in self._gate_store.list_for_run(run_id)
                    if pkt.node_id == node.id
                ]
                if not packets:
                    # No packet was created: this action was already denied
                    # in this run. Never re-ask — fail honestly instead.
                    node.status = PlanStatus.FAILED
                    node.error = (
                        "approval already denied for this action in this run;"
                        " not re-asked"
                    )
                    self._store.save(plan)
                    escalation = (
                        f"gate denied previously for node {node.id}; not re-asked"
                    )
                    decision_history.append(
                        {"version": version, "decision": "escalate", "reason": escalation}
                    )
                    _persist_state(terminal_stamp=("gate_denied", escalation))
                    break
                packet = packets[-1]
                # BACKLOG #167: the gate-paused node is a parked
                # branch head for accounting purposes — its un-run
                # dependents are WAITING (recorded, not stranded),
                # and the pause carries per-branch verdicts so the
                # finished branches stand separately from the parked
                # one. The node keeps AWAITING_APPROVAL so the
                # existing resume_run path is unchanged.
                apply_waiting(plan)
                self._store.save(plan)
                self._gate_packets[run_id] = packet.packet_id
                escalation = (
                    f"awaiting approval: gate packet {packet.packet_id}"
                    f" for node {node.id} ({packet.action})"
                )
                decision_history.append(
                    {
                        "version": version,
                        "decision": "awaiting_approval",
                        "reason": escalation,
                        "branch_verdicts": judge.branch_verdicts(plan),
                    }
                )
                self._log(
                    "loop.gate.awaiting",
                    run_id=run_id,
                    packet_id=packet.packet_id,
                    node_id=node.id,
                )
                # Campaign build #18: a gate pause is not a
                # terminal finish — the run may resume and keep
                # building on this tree, so shipping never settles
                # here.
                _persist_state()
                paused_at_gate = True
                break

            if (
                plan.status == PlanStatus.COMPLETED
                and not probe_failures_now
                and not pending_replans
            ):
                # BACKLOG #167: with branch re-plans still queued,
                # a completed pass falls through to the decision
                # section instead of ending the run — the queue
                # produces the next version there.
                decision_history.append(
                    {"version": version, "decision": "continue", "reason": "all nodes succeeded"}
                )
                self._record_experiments(
                    run_id, goal_key, domain, ran, version_measurements, "CONTINUE"
                )
                _persist_state()
                break

            # BACKLOG #167 (per-branch decide, design §2): the judge
            # decides per branch. Run-level outcomes (a completed
            # plan, a missing capability, the wall clock, a
            # parked-only plan, a repeated UNMEASURABLE) still end or
            # continue the run as before; otherwise each branch with
            # failures gets its own decision against its own budget
            # and stall counter. A branch whose decision is ESCALATE
            # closes FAILED, scoped to itself — its un-run dependents
            # are swept to SKIPPED — while siblings keep their
            # budgets, and the run continues producing queued branch
            # re-plans one version at a time. Attribution uses the
            # effective key from the observe step (responds_to, then
            # the version's provenance branch, then the registry).
            def _decision_key(node: PlanNode) -> str:
                return _node_branch.get(node.id) or build_registry(
                    plan
                ).branch_key(node.id)

            decision_set = judge.decide_branches(
                plan, version_measurements, key_fn=_decision_key
            )
            run_decision = decision_set.run_decision
            branch_decisions = list(decision_set.branches)

            if (
                run_decision is not None
                and run_decision.decision == Decision.CONTINUE
                and probe_failures_now
            ):
                # The plan completed but the contract probes fail:
                # the judge's CONTINUE judges the plan's own nodes,
                # and the probes outrank them. The re-plan is charged
                # to the branch serving a failing clause (the first
                # node, in plan order, declaring one): while that
                # branch's budget remains this is its re-plan (its
                # brief carries the failing clauses); at its budget
                # end it is an honest escalation, and the verdict
                # gate reports the clause accounting.
                failed_clause_ids = sorted(
                    {str(record["clause_id"]) for record in probe_failures_now}
                )
                target_key: str | None = None
                for _node in plan.nodes:
                    _declared = (_node.inputs or {}).get("clauses") or {}
                    _served = set(_declared.get("implements") or []) | set(
                        _declared.get("verifies") or []
                    )
                    if _served & set(failed_clause_ids):
                        target_key = _decision_key(_node)
                        break
                if target_key is None:
                    target_key = (
                        _decision_key(plan.nodes[0]) if plan.nodes else ""
                    )
                if target_key and judge.branch_remaining(target_key) > 0:
                    branch_decisions = [
                        BranchDecision(
                            target_key,
                            JudgeDecision(
                                Decision.REPLAN,
                                "contract probes failing: "
                                + ", ".join(failed_clause_ids),
                            ),
                            [],
                        )
                    ]
                    run_decision = None
                else:
                    run_decision = JudgeDecision(
                        Decision.ESCALATE,
                        "contract probes failing and re-plan budget "
                        "exhausted: " + ", ".join(failed_clause_ids),
                    )
            # Campaign build #6: escalation-to-re-plan conversion,
            # per branch. A convertible escalation (see
            # _CONVERTIBLE_FAILURE_CLASSES) whose branch still holds
            # re-plan budget is not the end of that branch. The
            # conversion routes through the ordinary per-branch
            # REPLAN path below; the brief is augmented there with
            # the current probe failures verbatim and the timeout
            # diagnostics for the branch's nodes, and the conversion
            # is audit-logged here and stamped into the new version's
            # metadata — never silent.
            # QUEUE W W2: REPLANs already granted in this pass
            # count against the run-wide cap for conversions too —
            # a conversion is a re-plan grant like any other, and
            # branch_remaining alone reads only charges landed.
            _run_wide_granted = sum(
                1
                for _bd in branch_decisions
                if _bd.decision.decision == Decision.REPLAN
            )
            branch_conversions: dict[str, dict[str, Any]] = {}
            branch_conversion_diagnostics: dict[str, list[dict[str, Any]]] = {}
            _diagnostics: list[dict[str, Any]] | None = None
            for _bd in branch_decisions:
                if (
                    _bd.decision.decision != Decision.ESCALATE
                    or _bd.decision.failure_class
                    not in _CONVERTIBLE_FAILURE_CLASSES
                    or judge.branch_remaining(_bd.branch_id) <= 0
                    or judge.run_wide_remaining() <= _run_wide_granted
                ):
                    continue
                # Verdict layer (2026-12-27): converting a timeout
                # escalation into a re-plan spends repair budget
                # inventing a fix for a check that produced no
                # evidence. Build #6's case had deterministic
                # evidence the tree was wrong — contract probes
                # failing. When the probes stand green, the
                # timeout is auxiliary: the branch closes
                # timeout_retries_exhausted, the verdict reads
                # INCONCLUSIVE, and no re-plan is burned chasing
                # an invented test module (h3-t1 draw 1 burned
                # 9 re-plans across three timed-out branches
                # over a 22/22 tree). Clause-less plans keep the
                # historical conversion: no probe evidence exists
                # to stand green.
                if not probe_failures_now and clauses_from_metadata(
                    plan.metadata
                ):
                    continue
                if _diagnostics is None:
                    _diagnostics = timeout_diagnostics(plan, judge)
                _bd_diagnostics = [
                    dict(_entry)
                    for _entry in _diagnostics
                    if _entry.get("node_id") in _bd.failed_node_ids
                ]
                branch_conversions[_bd.branch_id] = {
                    "failure_class": _bd.decision.failure_class,
                    "original_reason": _bd.decision.reason,
                    "from_version": version,
                    "timeout_nodes": [
                        _entry["node_id"] for _entry in _bd_diagnostics
                    ],
                }
                branch_conversion_diagnostics[_bd.branch_id] = _bd_diagnostics
                self._log(
                    "loop.replan.escalation_converted",
                    run_id=run_id,
                    plan_id=plan.plan_id,
                    version=version,
                    branch_id=_bd.branch_id,
                    failure_class=_bd.decision.failure_class,
                    reason=_bd.decision.reason,
                    timeout_nodes=[
                        _entry["node_id"] for _entry in _bd_diagnostics
                    ],
                )
                _run_wide_granted += 1
                _bd.decision = JudgeDecision(
                    Decision.REPLAN,
                    "escalation converted to re-plan: "
                    + _bd.decision.reason
                    + " — re-plan budget remains and the failure is one a "
                    "re-plan can address; the brief carries the "
                    "clause-probe failures and the timeout diagnostics",
                )
            # Closures register before the decision is persisted, so
            # the record's branch causes and the SKIPPED sweep ride
            # the same write as the decision itself.
            for _bd in branch_decisions:
                if _bd.decision.decision == Decision.ESCALATE:
                    _register_closure(
                        _bd.branch_id,
                        _bd.decision.failure_class,
                        _bd.decision.reason,
                        plan,
                        list(_bd.failed_node_ids),
                    )
            # One history entry per decision point, as before: the
            # aggregate word, and for a single branch its exact
            # reason and class — a single-branch run's record is
            # unchanged. The per-branch detail rides the entry.
            if run_decision is not None:
                aggregate = run_decision
            else:
                _words = [_bd.decision.decision for _bd in branch_decisions]
                if Decision.REPLAN in _words or pending_replans:
                    _word = Decision.REPLAN
                elif Decision.RETRY in _words:
                    _word = Decision.RETRY
                else:
                    _word = Decision.ESCALATE
                _classes = {
                    _bd.decision.failure_class
                    for _bd in branch_decisions
                    if _bd.decision.failure_class
                }
                if len(branch_decisions) == 1:
                    _reason = branch_decisions[0].decision.reason
                    _agg_class = (
                        _classes.pop() if len(_classes) == 1 else ""
                    )
                else:
                    _reason = "; ".join(
                        f"{_bd.branch_id}: {_bd.decision.reason}"
                        for _bd in branch_decisions
                    )
                    _agg_class = ""
                aggregate = JudgeDecision(
                    _word, _reason, failure_class=_agg_class
                )
            _history_entry: dict[str, Any] = {
                "version": version,
                "decision": aggregate.decision.value,
                "reason": aggregate.reason,
            }
            if branch_decisions:
                _history_entry["branch_decisions"] = [
                    {
                        "branch_id": _bd.branch_id,
                        "decision": _bd.decision.decision.value,
                        "failure_class": _bd.decision.failure_class,
                        "reason": _bd.decision.reason,
                        "failed_node_ids": list(_bd.failed_node_ids),
                    }
                    for _bd in branch_decisions
                ]
            decision_history.append(_history_entry)
            self._log(
                "loop.judge.decision",
                run_id=run_id,
                plan_id=plan.plan_id,
                version=version,
                decision=aggregate.decision.value,
                reason=aggregate.reason,
                failure_class=aggregate.failure_class,
                branch_decisions=[
                    f"{_bd.branch_id}:{_bd.decision.decision.value}"
                    for _bd in branch_decisions
                ],
            )
            # Retries re-execute this same plan: every retrying
            # branch's nodes reset together, as the whole-plan
            # RETRY reset its set.
            _retry_ids: list[str] = []
            _retry_overrides: dict[str, str] = {}
            for _bd in branch_decisions:
                if _bd.decision.decision == Decision.RETRY:
                    _retry_ids.extend(_bd.decision.retry_node_ids)
                    _retry_overrides.update(
                        _bd.decision.retry_command_overrides
                    )
            # Timing-race fix (2026-12-30): charge every re-plan
            # branch BEFORE the decision is persisted. The decision
            # write is the boundary a kill can land on; it must
            # carry the post-charge counters (replans_used /
            # replans_by_branch) in the same atomic replace, not a
            # second write after experiment recording and brief
            # construction. A retry pass charges nothing: its
            # reset re-runs this pass, as before.
            _charged = False
            if not _retry_ids:
                for _bd in branch_decisions:
                    if _bd.decision.decision != Decision.REPLAN:
                        continue
                    judge.charge_branch_replan(_bd.branch_id)
                    judge.progress.note_branch_replan(
                        _bd.branch_id,
                        branch_progressed.get(_bd.branch_id, False),
                    )
                    _charged = True
            _persist_state(decision=aggregate)
            self._record_experiments(
                run_id,
                goal_key,
                domain,
                ran,
                version_measurements,
                aggregate.decision.value.upper(),
            )
            if _retry_ids:
                self._reset_nodes(plan, _retry_ids, _retry_overrides)
                continue
            # Queue this pass's branch re-plans. The charge
            # landed above, before the decision was persisted,
            # so each brief is built against its post-charge
            # budget, exactly as the whole-plan path built its
            # brief after charging. Production below pops the
            # queue in decision order, one version per branch.
            for _bd in branch_decisions:
                if _bd.decision.decision != Decision.REPLAN:
                    continue
                _brief = _make_brief(
                    _bd.branch_id,
                    list(_bd.failed_node_ids),
                    plan,
                    version_measurements,
                    version,
                    probe_failures_now,
                    branch_conversions.get(_bd.branch_id),
                    branch_conversion_diagnostics.get(_bd.branch_id, []),
                )
                pending_replans.append(
                    {
                        "branch_id": _bd.branch_id,
                        "brief": _brief,
                        "source_plan": plan,
                        "source_version": version,
                        "failed_node_ids": list(_bd.failed_node_ids),
                        "conversion": branch_conversions.get(_bd.branch_id),
                        "branch_progressed": branch_progressed.get(
                            _bd.branch_id, False
                        ),
                        "reason": _bd.decision.reason,
                    }
                )
            if _charged:
                judge.progress.note_replan(progressed)
                _persist_state()
            # Production: one queued branch re-plan per version. A
            # production failure closes that entry's branch (its
            # cause was stamped by _produce_replan) and the next
            # queued branch produces instead; the run ends only
            # when the queue drains with nothing produced.
            _produced = False
            while pending_replans:
                _entry = pending_replans.pop(0)
                _outcome, _closure = _produce_replan(_entry)
                if _outcome == "produced":
                    _produced = True
                    break
                if _closure is not None:
                    _register_closure(
                        _entry["branch_id"],
                        _closure[0],
                        _closure[1],
                        plan,
                        [
                            _nid
                            for _nid in _entry["failed_node_ids"]
                            if _nid in plan.node_map()
                        ],
                    )
            if _produced:
                continue
            # Nothing left to run or produce: end honestly. A
            # run-level escalation from this pass stands first; a
            # single closed branch ends the run with its own
            # escalation text, exactly as the whole-plan escalation
            # did; several closed branches are named together.
            if (
                run_decision is not None
                and run_decision.decision == Decision.ESCALATE
            ):
                escalation = run_decision.reason
            elif len(closed_branches) == 1:
                escalation = next(iter(closed_branches.values()))[
                    "escalation"
                ]
            elif closed_branches:
                escalation = "multiple branches failed: " + "; ".join(
                    f"{_key} ({_rec['escalation']})"
                    for _key, _rec in sorted(closed_branches.items())
                )
            elif (
                run_decision is not None
                and run_decision.decision == Decision.ESCALATE
            ):
                escalation = run_decision.reason
            elif run_decision is not None:
                # Verdict layer (2026-12-27): a parked-only judge
                # CONTINUE is not an escalation. Minting one from
                # its reason manufactured an escalation-kind FAIL
                # over a run that merely waited on external
                # input.
                escalation = None
            else:
                escalation = aggregate.reason
            break

        # Campaign build #18: with two or more executed versions
        # and a terminal (not gate-paused) finish, settle shipping
        # before the summary is written — the best measured
        # version's tree is restored when the final version is
        # measurably worse, and the decision rides into the
        # summary and the result. The restore cannot perturb the
        # verdict: goal evaluation reads recorded measurements and
        # metadata, never the live tree.
        shipping: dict[str, Any] | None = None
        if not paused_at_gate and len(version_outcomes) >= 2:
            shipping = self._settle_shipping(
                run_id,
                plan,
                version_outcomes=version_outcomes,
                version_measurements_map=version_measurements_map,
                version_probe_results=version_probe_results,
                version_snapshots=version_snapshots,
                # Campaign build #32: the final candidate is the
                # last REGISTERED one — a repair candidate
                # registered after the last plan version is the
                # tree the run ends on (identical to `version`
                # whenever no repair candidate exists).
                final_version=max(version_outcomes),
                lineage_recorder=lineage,
            )
        if not paused_at_gate and closed_branches:
            # BACKLOG #167: the last sweep — anything in the final
            # plan still un-run behind a closed branch is SKIPPED
            # with the closing cause on the node before the finished
            # record is written, so no member is left stranded in
            # the final plan either.
            _final_causes: dict[str, str] = {}
            for _bk, _rec in closed_branches.items():
                _cause_text = (
                    f"{_rec['failure_class']}: {_rec['escalation']}"
                    if _rec["failure_class"]
                    else _rec["escalation"]
                )
                for _v, _nid in (branch_records.get(_bk) or {}).get(
                    "members", []
                ):
                    if _v == version:
                        _final_causes[_nid] = _cause_text
            if apply_skipped(plan, _final_causes):
                self._store.save(plan)
        _persist_state(finished=True)
        return self._finish_run(
            run_id,
            plan,
            contract,
            version=version,
            attempts=attempts,
            decision_history=decision_history,
            escalation=escalation,
            started=started,
            started_at=started_at,
            shipping=shipping,
            lineage_recorder=lineage_recorder,
            prior_verified_clause_ids=verified_clause_ids,
            prior_clause_evidence={
                _cid: {
                    "probe_version": clause_probe_green_version.get(_cid),
                    "verifier_version": _ev["version"],
                    "verifier_node": _ev["node"],
                    "last_write_version": clause_last_write_version.get(_cid),
                }
                for _cid, _ev in clause_verifier_pass.items()
            },
            version_clause_states=version_clause_states,
            unresolved_behavioural_timeouts=sorted(
                {
                    _nid
                    for _ver, _nid in behavioural_timeouts
                    if not any(
                        _pv >= _ver for _pv in behavioural_pass_versions
                    )
                }
            ),
        )

    def _critic_review(
        self,
        plan: ExecutionPlan,
        contract: GoalContract,
        critic: CriticSettings,
        *,
        run_id: str,
        version: int,
    ) -> bool:
        """Measure a plan version's write nodes for substance (Track B).

        Returns True when at least one write node was judged hollow:
        each such node is FAILED with a critic measurement recorded
        in the shape the executor records an executed failure in
        (node.measurement set, the measurement appended to the run
        store, the verdict text merged into the node's inputs as
        stderr — so the judge's re-plan brief carries the critic's
        reason as the failure's diagnostics, cycle 5). The version
        then does not execute; the judge treats the verdicts as
        informative failures and re-plans under the existing budget.

        The criterion result is measured=False by design: the
        approach was refused before it ran, so experiment memory
        files the record as a planning-stage rejection (cycle 3's
        stage rule) and the content-blind approach signatures in
        failed_approaches are never poisoned by a content judgment.
        Within the run the discipline is unaffected — the judge's
        delta validation computes failed signatures from the brief's
        failed nodes directly.

        A critic that cannot judge (backend down, verdict
        unparseable) degrades to no-critic: returns False, the
        version executes, and the degradation is audit-logged. The
        second model's availability never blocks the loop.

        A hollow verdict without verbatim evidence is neither of
        those: it is VOID (cycle 16) — the node is treated as
        substantive, the version is not blocked on it, and the
        voiding is audit-logged (loop.critic.voided) with the
        reason the evidence check failed.
        """
        try:
            review = review_write_nodes(plan, contract.objective, critic)
        except Exception as exc:  # noqa: BLE001 - a broken critic degrades
            review = None
            degraded = f"{type(exc).__name__}: {exc}"
        else:
            degraded = review.degraded
        if degraded is not None:
            self._log(
                "loop.critic.degraded",
                run_id=run_id,
                plan_id=plan.plan_id,
                version=version,
                detail=degraded,
            )
            return False
        assert review is not None  # for the type checker; degraded is None here
        if review.verdicts:
            self._log(
                "loop.critic.reviewed",
                run_id=run_id,
                plan_id=plan.plan_id,
                version=version,
                reviewed=len(review.verdicts),
                hollow=len(review.hollow),
            )
        for voided in review.voided:
            self._log(
                "loop.critic.voided",
                run_id=run_id,
                plan_id=plan.plan_id,
                version=version,
                node_id=voided.node_id,
                detail=voided.detail,
            )
        nodes = plan.node_map()
        for verdict in review.hollow:
            node = nodes[verdict.node_id]
            detail = f"critic review (hollow): {verdict.reason}"
            node.status = PlanStatus.FAILED
            node.error = detail
            node.inputs = dict(node.inputs or {})
            node.inputs["stderr"] = detail
            measurement: dict[str, Any] = {
                "node_id": node.id,
                "verdict": VERDICT_FAIL,
                "results": [
                    {
                        "criterion": {"type": "critic_review"},
                        "passed": False,
                        "measured": False,
                        "detail": detail,
                    }
                ],
                "exit_code": None,
                "duration_s": 0.0,
                "metrics": {},
                "envelope_status": "critic",
                "measured_at": datetime.now(UTC).isoformat(),
                "plan_version": version,
            }
            node.measurement = measurement
            self._run_store.append_measurement(run_id, measurement)
            self._log(
                "loop.critic.hollow",
                run_id=run_id,
                plan_id=plan.plan_id,
                version=version,
                node_id=node.id,
                reason=verdict.reason,
            )
        return bool(review.hollow)

    def _persist_run_state(
        self,
        run_id: str,
        *,
        judge: Judge,
        plan: ExecutionPlan,
        version: int,
        attempts: list[dict[str, Any]],
        decision_history: list[dict[str, Any]],
        version_outcomes: dict[int, dict[str, Any]],
        version_probe_results: dict[int, list[dict[str, Any]]],
        declared_targets_all: set[str],
        repair_candidate_versions: set[int],
        branch_records: dict[str, dict[str, Any]],
        branch_causes: dict[str, dict[str, str]],
        park_first_seen: dict[tuple[str, str, int], str],
        started_at: str,
        finished: bool = False,
        decision: JudgeDecision | None = None,
        terminal_stamp: tuple[str, str] | None = None,
        branch_context: dict[str, Any] | None = None,
    ) -> None:
        """Rewrite run_state.json from the loop's live state.

        BACKLOG #167 step 2 (blocked-branch design §3): one persisted
        state file per run carrying the judge's counters, the loop's
        bookkeeping, and one record per branch with a structured
        cause for every parked or failed branch — sufficient for a
        later resume to reconcile from the file alone (step 3).
        Called at every decision point, at every park, and at
        finish; the write itself is atomic (RunStore.write_run_state),
        so the file is always complete up to the last call even if
        the process dies mid-run.

        Branch identity across versions: a node whose ``responds_to``
        names a node already recorded joins that node's branch;
        every other node groups under its own version's branch key.
        The accumulators (branch_records / branch_causes /
        park_first_seen) are mutated in place so the next call sees
        the full history.
        """
        registry = build_registry(plan)
        known: dict[str, str] = {}
        for acc_key, acc in branch_records.items():
            for _v, nid in acc["members"]:
                known.setdefault(nid, acc_key)

        # BACKLOG #167 (per-branch decide): the effective branch key.
        # A delta version is produced to answer exactly one branch's
        # re-plan brief, so the version's provenance (carried in
        # branch_context) names the branch of every node in it —
        # this is what holds attribution when a redrawn delta node
        # carries no responds_to and its shape (chain vs merge)
        # changes the registry key between versions. responds_to
        # still wins when it names a recorded branch and does not
        # contradict the provenance; with no provenance (version 1,
        # multi-branch plans, records written before the map
        # existed) keying is exactly the step-2 rule.
        provenance = (branch_context or {}).get("version_branch")

        def _key(node: PlanNode) -> str:
            if node.responds_to and node.responds_to in known:
                target = known[node.responds_to]
                if provenance is None or target == provenance:
                    return target
            if provenance is not None:
                return provenance
            return registry.branch_key(node.id)

        verdicts = branch_verdicts(plan, key_fn=_key)
        node_map = plan.node_map()
        failed_keys = {
            _key(node) for node in plan.nodes if node.status == PlanStatus.FAILED
        }
        if decision is not None:
            # The decision being recorded stamps the branches that
            # carry this plan's failures with its classified cause
            # (the judge's failure_class vocabulary). An unclassified
            # decision keeps the first reason a branch was stamped
            # with; a classified one replaces it.
            if decision.failure_class:
                for key in failed_keys:
                    branch_causes[key] = {
                        "cause": decision.failure_class,
                        "detail": decision.reason,
                    }
            else:
                for key in failed_keys:
                    branch_causes.setdefault(
                        key, {"cause": "", "detail": decision.reason}
                    )
        if terminal_stamp is not None:
            # A loop-originated terminal break (gate denial, re-plan
            # failure, delta rejection) names its own cause.
            cause, detail = terminal_stamp
            for key in failed_keys:
                branch_causes[key] = {"cause": cause, "detail": detail}
        if decision_history:
            # The entry recorded for this version carries the
            # decision's failure class and the branches that failed
            # under it, so a resumer reading only the history can
            # route each failure to its branch. Stamped once, at the
            # first persist that follows the append.
            entry = decision_history[-1]
            if "branch_ids" not in entry:
                if decision is not None:
                    entry["failure_class"] = decision.failure_class
                elif terminal_stamp is not None:
                    entry["failure_class"] = terminal_stamp[0]
                else:
                    entry["failure_class"] = ""
                entry["branch_ids"] = sorted(failed_keys)
                entry["branch_id"] = (
                    entry["branch_ids"][0]
                    if len(entry["branch_ids"]) == 1
                    else None
                )
        now_iso = datetime.now(UTC).isoformat()
        for key, vent in verdicts.items():
            acc = branch_records.setdefault(
                key,
                {
                    "branch_id": key,
                    "root_node_id": key.split("+")[0],
                    "root_node_ids": key.split("+"),
                    "members": [],
                    "state": vent["verdict"],
                    "cause": "",
                    "detail": "",
                    "replans_used": 0,
                    "nodes_by_status": {},
                    "parks": [],
                    "substitutions": [],
                },
            )
            seen = {(v, nid) for v, nid in acc["members"]}
            for nid in vent["nodes"]:
                if (version, nid) not in seen:
                    acc["members"].append([version, nid])
                    seen.add((version, nid))
            acc["state"] = vent["verdict"]
            acc["nodes_by_status"] = vent["by_status"]
            acc["replans_used"] = judge.replans_by_branch.get(key, 0)
            parks: list[dict[str, Any]] = []
            for nid in vent["nodes"]:
                node = node_map[nid]
                if node.status not in (
                    PlanStatus.PARKED,
                    PlanStatus.AWAITING_APPROVAL,
                ):
                    continue
                parked_at = park_first_seen.setdefault(
                    (key, nid, version), now_iso
                )
                action = str(
                    node.inputs.get("action") or node.assigned_claw or node.id
                )
                if node.status == PlanStatus.AWAITING_APPROVAL:
                    packet_id = self._gate_packets.get(run_id)
                    parks.append(
                        {
                            "node_id": nid,
                            "state": node.status.value,
                            "cause": "awaiting_approval",
                            "detail": node.park_reason
                            or "awaiting approval at the gate",
                            "needed_from": "operator",
                            "needed_what": (
                                "approval decision for gate packet "
                                f"{packet_id}"
                                if packet_id
                                else "an approval decision at the gate"
                            ),
                            "parked_at": parked_at,
                            "plan_version": version,
                            "resume_ref": packet_id,
                            "inputs_hash": compute_packet_hash(
                                action, node.id, dict(node.inputs)
                            ),
                        }
                    )
                else:
                    parks.append(
                        {
                            "node_id": nid,
                            "state": node.status.value,
                            "cause": "external_input",
                            "detail": node.park_reason
                            or "waiting on external input",
                            "needed_from": "operator",
                            "needed_what": node.park_reason
                            or "external input",
                            "parked_at": parked_at,
                            "plan_version": version,
                            "resume_ref": None,
                            "inputs_hash": compute_packet_hash(
                                action, node.id, dict(node.inputs)
                            ),
                        }
                    )
            acc["parks"] = parks
            if vent["verdict"] == "completed":
                # The branch's failure was answered; its cause is
                # history, and the members list already tells it.
                branch_causes.pop(key, None)
                acc["cause"] = ""
                acc["detail"] = ""
            elif parks and vent["verdict"] in ("parked", "awaiting_approval"):
                acc["cause"] = parks[0]["cause"]
                acc["detail"] = parks[0]["detail"]
            elif key in branch_causes:
                acc["cause"] = branch_causes[key]["cause"]
                acc["detail"] = branch_causes[key]["detail"]
            elif vent["verdict"] == "failed" and not acc["detail"]:
                for nid in vent["nodes"]:
                    node = node_map[nid]
                    if node.status in (
                        PlanStatus.FAILED,
                        PlanStatus.NEEDS_TOOL,
                    ) and node.error:
                        acc["detail"] = node.error
                        break
        # BACKLOG #167 step 4: an active substitution whose
        # blocked node has since been answered by an ordinary node
        # — no stand-in declaration of its own — that COMPLETED
        # with a non-FAIL measurement is marked replaced: the
        # original was restored and verified by the ordinary path,
        # so the verdict cap lifts with no special promotion step.
        # The refresh reads the live plan (the restoring node
        # stands COMPLETED in the version that ran it) and mutates
        # the metadata records in place, so the status rides the
        # metadata copy-forward into every later version. The
        # branch records then mirror the metadata list, grouped by
        # the branch each record answers.
        sub_records = substitutions_from_metadata(plan.metadata)
        if sub_records:
            for record in sub_records:
                if record.get("status", "active") != "active":
                    continue
                blocked_id = str(record.get("blocked_node_id") or "")
                for node in plan.nodes:
                    # The restoring node belongs to a LATER version
                    # than the stand-in's (each version renumbers
                    # its nodes, so an id comparison cannot tell
                    # the stand-in from its replacement), answers
                    # the same blocked node, and carries no
                    # substitution declaration of its own.
                    if (
                        version > int(record.get("plan_version") or 0)
                        and node.responds_to == blocked_id
                        and node_substitution_declaration(node) is None
                        and node.status == PlanStatus.COMPLETED
                        and (node.measurement or {}).get("verdict")
                        != "FAIL"
                    ):
                        record["status"] = "replaced"
                        break
            subs_by_branch: dict[str, list[dict[str, Any]]] = {}
            for record in sub_records:
                subs_by_branch.setdefault(
                    str(record.get("branch_id") or ""), []
                ).append(dict(record))
            for acc_key, acc in branch_records.items():
                acc["substitutions"] = subs_by_branch.get(acc_key, [])
        # BACKLOG #167 (per-branch decide): finish-time settlement.
        # A branch record still reading running/waiting when the run
        # finishes is a stranded remainder, not a live branch: if
        # the branch itself closed, its record reads failed with the
        # closure's cause (stamped into branch_causes when the loop
        # registered it); otherwise its remaining members never ran
        # because another branch closed — the record reads skipped
        # and says so. Nothing is left "running" in a finished run's
        # record. A gate pause (settle_branches False) settles
        # nothing: the resume needs the live states.
        if finished and (branch_context or {}).get("settle_branches", True):
            closed_map = (branch_context or {}).get("closed_branches") or {}
            for acc_key, acc in branch_records.items():
                if acc["state"] not in ("running", "waiting"):
                    continue
                if acc_key in closed_map:
                    acc["state"] = "failed"
                    if not acc["cause"]:
                        acc["cause"] = closed_map[acc_key].get(
                            "failure_class", ""
                        )
                    if not acc["detail"]:
                        acc["detail"] = closed_map[acc_key].get(
                            "escalation", ""
                        )
                else:
                    acc["state"] = "skipped"
                    if not acc["detail"]:
                        if len(closed_map) == 1:
                            only_key = next(iter(closed_map))
                            only = closed_map[only_key]
                            acc["detail"] = (
                                f"members never ran: stranded behind "
                                f"closed branch {only_key} "
                                f"({only.get('failure_class') or 'closed'}: "
                                f"{only.get('escalation', '')})"
                            )
                            if not acc["cause"]:
                                acc["cause"] = only.get("failure_class", "")
                        elif closed_map:
                            acc["detail"] = (
                                "members never ran: stranded behind "
                                "closed branches "
                                + ", ".join(sorted(closed_map))
                            )
                        else:
                            acc["detail"] = (
                                "the run ended before this branch's "
                                "remaining nodes could run"
                            )
        state = {
            "schema": 1,
            "run_id": run_id,
            "plan_id": plan.plan_id,
            "written_at": now_iso,
            "started_at": started_at,
            "finished": finished,
            "version": version,
            "judge": judge.snapshot_state(),
            "loop": {
                "version": version,
                "repair_candidate_versions": sorted(repair_candidate_versions),
                "attempts": attempts,
                "decision_history": decision_history,
                "version_outcomes": {
                    str(v): outcome
                    for v, outcome in sorted(version_outcomes.items())
                },
                "version_probe_results": {
                    str(v): records
                    for v, records in sorted(version_probe_results.items())
                },
                "declared_targets_all": sorted(declared_targets_all),
                # BACKLOG #167 (per-branch decide): the provenance
                # map and the still-queued branch re-plans, so a
                # resume keys later versions exactly as this run
                # did. Additive: older readers ignore both keys.
                "version_branches": {
                    str(v): key
                    for v, key in sorted(
                        (
                            (branch_context or {}).get("version_branches")
                            or {}
                        ).items()
                    )
                    if key
                },
                "pending_branch_replans": list(
                    (branch_context or {}).get("pending_branch_ids") or []
                ),
            },
            "branches": [branch_records[key] for key in sorted(branch_records)],
        }
        # Delta pass-2 build (2026-12-19) slice 2: serialize the
        # run's delta_recovery accounting into run_state when the
        # plan carries it -- stamped directly on accepted metadata,
        # or inside the planning_failure stamp on terminal paths.
        # Absent otherwise, so a run with no delta activity keeps
        # exactly its previous state shape.
        _delta_recovery = (plan.metadata or {}).get("delta_recovery")
        if not isinstance(_delta_recovery, dict):
            _pf = (plan.metadata or {}).get("planning_failure")
            _delta_recovery = (
                _pf.get("delta_recovery") if isinstance(_pf, dict) else None
            )
        if isinstance(_delta_recovery, dict):
            state["delta_recovery"] = _delta_recovery
        # Command-repair build (2026-12-19): the cumulative
        # suite_gate_completions counter (see the loop accumulators):
        # the branch context's accumulated value wins; a direct
        # caller's plan stamp (or planning_failure stamp) is the
        # fallback, mirroring delta_recovery above. Absent when no
        # firing was ever counted, so a run with no suite-gate
        # activity keeps exactly its previous state shape.
        _sgc_state = (branch_context or {}).get("suite_gate_completions")
        if not isinstance(_sgc_state, dict):
            _sgc_state = (plan.metadata or {}).get("suite_gate_completions")
        if not isinstance(_sgc_state, dict):
            _pf_sgc = (plan.metadata or {}).get("planning_failure")
            _sgc_state = (
                _pf_sgc.get("suite_gate_completions")
                if isinstance(_pf_sgc, dict)
                else None
            )
        if isinstance(_sgc_state, dict) and (
            _sgc_state.get("fired") or _sgc_state.get("not_fired")
        ):
            state["suite_gate_completions"] = {
                "fired": int(_sgc_state.get("fired") or 0),
                "not_fired": int(_sgc_state.get("not_fired") or 0),
            }
        # Observability rider (2026-12-23, blocked/oscillation
        # diagnosis): unittest_module_completions gets the same
        # run_state serialization suite_gate_completions has had
        # since 2026-12-19 -- before the rider a failed call's
        # completion counters were persisted nowhere (they rode
        # only the accepted plan's metadata), and a diagnosis had
        # to reconstruct consultation by offline simulation. The
        # plan stamp wins; the planning_failure stamp is the
        # fallback, mirroring delta_recovery above. Absent when
        # no consultation was ever counted.
        _umc_state = (plan.metadata or {}).get(
            "unittest_module_completions"
        )
        if not isinstance(_umc_state, dict):
            _pf_umc = (plan.metadata or {}).get("planning_failure")
            _umc_state = (
                _pf_umc.get("unittest_module_completions")
                if isinstance(_pf_umc, dict)
                else None
            )
        if isinstance(_umc_state, dict) and (
            _umc_state.get("fired") or _umc_state.get("not_fired")
        ):
            state["unittest_module_completions"] = {
                "fired": int(_umc_state.get("fired") or 0),
                "not_fired": int(_umc_state.get("not_fired") or 0),
            }
        self._run_store.write_run_state(run_id, state)

    def _finish_run(
        self,
        run_id: str,
        plan: ExecutionPlan,
        contract: GoalContract,
        *,
        version: int,
        attempts: list[dict[str, Any]],
        decision_history: list[dict[str, Any]],
        escalation: str | None,
        started: float,
        started_at: str,
        shipping: dict[str, Any] | None = None,
        lineage_recorder: LineageRecorder | None = None,
        prior_verified_clause_ids: set[str] | None = None,
        prior_clause_evidence: dict[str, dict[str, Any]] | None = None,
        unresolved_behavioural_timeouts: list[str] | None = None,
        version_clause_states: dict[int, dict[str, dict[str, Any]]]
        | None = None,
    ) -> RunResult:
        """Evaluate the goal, write the summary, and build the result."""
        measurements = self._run_store.read_measurements(run_id)
        if not measurements:
            measurements = [n.measurement for n in plan.nodes if n.measurement]

        elapsed_s = time.monotonic() - started
        # BACKLOG #161 (F-C): when shipping restored an earlier
        # version's tree, the shipped tree is that version's, not
        # the final plan's -- resolve its recorded clause
        # accounting so the verdict's override premise is checked
        # against the tree that actually ships. No restore (or a
        # finish path that never settled shipping) leaves both
        # None and the premise exactly as before.
        _shipped_clause_states: dict[str, dict[str, Any]] | None = None
        _shipped_version: int | None = None
        if shipping is not None and shipping.get("restored"):
            _sv = shipping.get("shipped_version")
            if isinstance(_sv, int) and _sv != version:
                _shipped_version = _sv
                if version_clause_states is not None:
                    _shipped_clause_states = version_clause_states.get(_sv)
        goal_verdict, goal_detail = self._evaluate_goal(
            contract,
            plan,
            measurements,
            elapsed_s,
            escalation,
            prior_verified_clause_ids=prior_verified_clause_ids,
            prior_clause_evidence=prior_clause_evidence,
            unresolved_behavioural_timeouts=unresolved_behavioural_timeouts,
            shipped_clause_states=_shipped_clause_states,
            shipped_version=_shipped_version,
        )
        # QUEUE W W1 (2026-12-29): verdict-seam reachability. The
        # calibrated pass at screening/failure_visibility.py:548
        # (verdict_seam_resolution, routed from
        # completion_verdict_for_record at :387) had no production
        # caller -- the held-out driver populated only
        # failure_record_fragment + label_flag_for_record, and this
        # finish path never called it -- so a process-terminal run
        # (run 224's shape) ended INCONCLUSIVE without its shipped
        # tree ever getting the verification pass. A gate-unresolved
        # finish is exempt: its INCONCLUSIVE is forced below, by
        # design, because verification never ran at all.
        # W4 Slice B (2026-12-30): the gate also fires on
        # VERDICT_PARTIAL. Runs 236/240 ended PARTIAL -- one
        # clause failed in-loop, the rest verified/unverified --
        # over a process-terminal escalation, and the
        # INCONCLUSIVE-only gate stranded them one step before
        # the seam (no loop.verdict_seam.* event in either audit
        # log; PARTIAL mapped straight to PlanStatus.FAILED over
        # a 17/17 suite). verdict_seam_resolution itself decides
        # whether the ending is process-terminal (_is_process_
        # terminal: PARTIAL counts only with a process-terminal
        # failure classification); a non-terminal PARTIAL comes
        # back with verification_invoked False and the standing
        # verdict untouched, so genuine partials are unchanged.
        # W4 Slice B fix (2026-12-30): exempt a PARTIAL whose
        # shipping restored an earlier version. _shipped_version
        # is set only when shipping recorded a restore and the
        # shipped version differs from the final version, so a
        # PARTIAL with _shipped_version set describes the final
        # version while the shipped tree is the earlier one --
        # probing that restored (all-green) tree must not
        # overwrite the PARTIAL with PASS (build18 pin). Seam on
        # PARTIAL applies only when the shipped tree is the
        # final version tree (runs 236/240 shape).
        _partial_restored = (
            goal_verdict == VERDICT_PARTIAL and _shipped_version is not None
        )
        if (
            goal_verdict in (VERDICT_INCONCLUSIVE, VERDICT_PARTIAL)
            and not _partial_restored
            and not any(
                n.status == PlanStatus.AWAITING_APPROVAL for n in plan.nodes
            )
        ):
            goal_verdict, goal_detail = self._resolve_verdict_seam(
                run_id,
                plan,
                goal_verdict,
                goal_detail,
                escalation,
                decision_history,
            )
        # BACKLOG #141 (from the #140 diagnosis): a gate pause
        # that reaches _finish_run is finishing in this call --
        # resume is a separate entry point that reloads the plan
        # from the store, and the stored plan / plan.nodes keep
        # their AWAITING_APPROVAL state for exactly that path
        # (the #90 reconciliation below already exempts it).
        # What changes here is only the finished call's own
        # record: its terminal label is the distinct terminal
        # "gate_unresolved" (never the non-terminal
        # AWAITING_APPROVAL), and its verdict is the existing
        # judge-inconclusive classification, since verification
        # never completed.
        # Only a node still paused at a gate counts: resume_run's
        # denied/void finishes reach here with the plan status
        # still AWAITING_APPROVAL but the node already FAILED --
        # those are honest FAIL finishes, not gate_unresolved.
        gate_unresolved = any(
            n.status == PlanStatus.AWAITING_APPROVAL for n in plan.nodes
        )
        terminal_status = (
            "gate_unresolved" if gate_unresolved else None
        )
        if gate_unresolved:
            marker = (
                "gate_unresolved: run finished without a gate "
                "decision; terminal label is gate_unresolved, "
                "not awaiting_approval"
            )
            if goal_verdict != VERDICT_INCONCLUSIVE:
                goal_verdict = VERDICT_INCONCLUSIVE
                goal_detail = f"{goal_detail} \u2014 {marker}"
            elif "gate_unresolved" not in goal_detail:
                goal_detail = f"{goal_detail} \u2014 {marker}"
        # BACKLOG #90: the terminal plan status follows the judged
        # verdict -- the run's checks -- not the raw executor status
        # of the last (often partial delta) version. Before this, a
        # run could end PARTIAL with plan COMPLETED, or PASS its
        # clause verification with plan FAILED, and every consumer
        # of the run record read the stale label. UNMEASURABLE is
        # not a check outcome (a gate pause, a missing measure), so
        # it leaves the status exactly as it was.
        reconciled = _STATUS_FOR_VERDICT.get(goal_verdict)
        # Verdict layer (2026-12-27): the reconciliation is
        # emitted on EVERY finish, including no-change. The
        # silent copy is how FAILED-at-full-score divergences
        # hid: four measured runs carried no reconciled event
        # because the executor status already equalled the
        # mapped verdict status.
        _reconcile_applies = (
            reconciled is not None
            and plan.status != reconciled
            and plan.status != PlanStatus.AWAITING_APPROVAL
        )
        self._log(
            "loop.plan_status.reconciled",
            run_id=run_id,
            plan_id=plan.plan_id,
            from_status=plan.status.value,
            to_status=(
                reconciled.value if _reconcile_applies else plan.status.value
            ),
            applied=_reconcile_applies,
            goal_verdict=goal_verdict,
            shipped_version=(
                shipping.get("shipped_version") if shipping else None
            ),
        )
        if _reconcile_applies:
            plan.status = reconciled
            plan.touch()
            self._store.save(plan)
        if terminal_status is None:
            terminal_status = plan.status.value
        # BACKLOG #167 step 5: the operator message is rendered
        # from the persisted branch record — run_state.json,
        # which every finish path rewrites (finished=True)
        # immediately before this call — never narrated from
        # the loop's live memory. Reading it back from the
        # store is deliberate: the message provably comes from
        # the file alone. A run whose branches all completed
        # (and no stand-in in force) renders no message; the
        # M4 gate-only resume path has no state file and is
        # unchanged.
        operator_message: str | None = None
        try:
            operator_message = render_operator_message(
                self._run_store.read_run_state(run_id)
            )
        except Exception:  # noqa: BLE001 - the message never fails a run
            self._log(
                "loop.operator_message.failed", run_id=run_id
            )
            operator_message = None
        if operator_message is not None:
            self._run_store.write_operator_message(
                run_id, operator_message
            )
        summary_path = str(
            self._write_summary(
                run_id,
                plan,
                contract,
                measurements,
                goal_verdict,
                goal_detail,
                started_at,
                elapsed_s,
                plan_versions=version,
                attempts=attempts,
                decision_history=decision_history,
                escalation=escalation,
                shipping=shipping,
                terminal_status=terminal_status,
                operator_message=operator_message,
            )
        )
        self._log(
            "loop.run.finished",
            run_id=run_id,
            plan_id=plan.plan_id,
            goal_verdict=goal_verdict,
            elapsed_s=round(elapsed_s, 3),
        )
        if lineage_recorder is not None:
            # Campaign build #29: assemble the run's lineage record
            # (lineage.json + lineage.md) from everything the stage
            # hooks streamed in. Every run that reaches a finish —
            # terminal, escalated, or planning-failed — lands here.
            lineage_recorder.finish(
                shipping=shipping,
                escalation=escalation,
                decision_history=decision_history,
                attempts=attempts,
                goal_verdict=goal_verdict,
                goal_detail=goal_detail,
                plan_versions=version,
            )
        return RunResult(
            run_id=run_id,
            plan=plan,
            contract=contract,
            measurements=measurements,
            goal_verdict=goal_verdict,
            goal_detail=goal_detail,
            elapsed_s=elapsed_s,
            summary_path=summary_path,
            plan_versions=version,
            attempts=attempts,
            escalation=escalation,
            operator_message=operator_message,
            decision_history=decision_history,
            gate_packet_id=self._gate_packets.get(run_id),
            shipped_version=(
                shipping.get("shipped_version") if shipping is not None else None
            ),
            shipping=shipping,
            terminal_status=terminal_status,
        )

    # ── Approval gates (M4) ──────────────────────────────────────────────

    def _gate_evidence(self, run_id: str) -> list[str]:
        """Artifact paths and measurement refs supporting a gate packet."""
        evidence: list[str] = []
        run_dir = self._run_store.run_dir(run_id)
        for sub in ("research", "nodes", "sandbox", "gates"):
            folder = run_dir / sub
            if folder.is_dir():
                for found in sorted(folder.rglob("*")):
                    if found.is_file():
                        evidence.append(str(found.relative_to(run_dir)))
                        if len(evidence) >= 10:
                            return evidence
        for measurement in self._run_store.read_measurements(run_id):
            evidence.append(
                f"measurement:{measurement.get('node_id')}:{measurement.get('verdict')}"
            )
        return evidence[:10]

    def _gate_callback_for(self, run_id: str, plan_id: str):
        """Build the executor's gate callback for one run (M4).

        The callback creates a gate packet for an irreversible node and
        returns False, so the executor pauses the node at
        AWAITING_APPROVAL instead of running it. It returns False without
        creating a packet when the same action was already denied in this
        run, or when an identical pending packet already exists.
        """

        def _callback(node: PlanNode) -> bool:
            action = str(node.inputs.get("action") or node.assigned_claw or node.id)
            evidence = self._gate_evidence(run_id)
            packet_hash = compute_packet_hash(action, node.id, dict(node.inputs))
            if packet_hash in self._gate_store.denied_hashes_for_run(run_id):
                self._log(
                    "loop.gate.denied_before",
                    run_id=run_id,
                    node_id=node.id,
                    action=action,
                )
                return False
            for existing in self._gate_store.list_for_run(run_id):
                if existing.node_id == node.id and existing.packet_hash == packet_hash:
                    # The approval is bound to this exact action: an
                    # APPROVED packet with the same hash lets the node run;
                    # a PENDING one means it is already waiting.
                    if existing.status == GateStatus.APPROVED:
                        return True
                    if existing.status == GateStatus.PENDING:
                        return False
            packet = build_packet(
                run_id=run_id,
                plan_id=plan_id,
                node_id=node.id,
                action=action,
                what=node.objective,
                why=f"next step toward: {node.objective}",
                risk=str(node.inputs.get("risk") or "not stated — see evidence"),
                cost=float(node.inputs.get("cost", 0.0)),
                reversible=node.reversible,
                evidence=evidence,
                inputs=dict(node.inputs),
            )
            self._gate_store.create(packet)
            gates_dir = self._run_store.run_dir(run_id) / "gates"
            gates_dir.mkdir(parents=True, exist_ok=True)
            (gates_dir / f"{packet.packet_id}.json").write_text(
                packet.model_dump_json(indent=2), encoding="utf-8"
            )
            self._gate_packets[run_id] = packet.packet_id
            self._log(
                "loop.gate.created",
                run_id=run_id,
                packet_id=packet.packet_id,
                node_id=node.id,
                action=action,
            )
            return False

        return _callback

    def resume_run(
        self,
        run_id: str,
        plan_id: str,
        contract: GoalContract,
        *,
        replan_fn: ReplanFn | None = None,
        input_decisions: dict[str, dict[str, Any]] | None = None,
    ) -> RunResult:
        """Resume a run, from its persisted record when it has one.

        BACKLOG #167 step 3 (blocked-branch design §4), generalizing
        the M4 gate resume. A run with a run_state.json resumes from
        the record alone: the judge and the loop's bookkeeping are
        restored — no version reset, no fresh budget — the record
        is reconciled against what is actually on disk (gate
        packets, plan version files, the workspace tree), and every
        parked branch's resume condition is checked. An approved
        gate packet whose hash still matches un-parks its node; a
        denied, expired, or voided approval fails its node honestly
        and is never re-asked; an external-input park un-parks when
        the caller supplies the input as a recorded decision
        (``input_decisions``, keyed by node id, each entry carrying
        decided_by / decided_at / note in the gate decision's
        shape). Branches whose condition is not met stay parked —
        if nothing can proceed, the call raises, the way a
        still-pending packet raises today. A run with no
        run_state.json (it predates the record) takes the original
        gate-only path unchanged; a finished run with nothing
        parked raises and changes nothing.
        """
        plan = self._store.load(plan_id)
        if plan is None:
            raise ValueError(f"plan {plan_id!r} not found in store.")
        state = self._run_store.read_run_state(run_id)
        if state is None:
            return self._resume_gate_only(
                run_id, plan_id, plan, contract, replan_fn=replan_fn
            )
        return self._resume_from_state(
            run_id,
            plan_id,
            plan,
            contract,
            state,
            replan_fn=replan_fn,
            input_decisions=input_decisions or {},
        )

    def _resume_gate_only(
        self,
        run_id: str,
        plan_id: str,
        plan: ExecutionPlan,
        contract: GoalContract,
        *,
        replan_fn: ReplanFn | None = None,
    ) -> RunResult:
        """The original M4 gate resume, kept for runs with no
        run_state.json (they predate the record): the plan's only
        resumable state is a node paused at its gate, handled
        exactly as before step 3.

        Approved: the node returns to READY and the run continues.
        Denied or expired: the node fails honestly (deny on
        timeout), the denial is recorded in experiment memory, and
        the run ends without re-asking. A packet whose hash no
        longer matches the node is void — the action changed, so
        the approval does not apply.
        """
        awaiting = [n for n in plan.nodes if n.status == PlanStatus.AWAITING_APPROVAL]
        if not awaiting:
            raise ValueError(f"plan {plan_id!r} has no node awaiting approval.")
        node = awaiting[0]
        packets = [
            pkt
            for pkt in self._gate_store.list_for_run(run_id)
            if pkt.node_id == node.id
        ]
        if not packets:
            raise ValueError(f"no gate packet for node {node.id!r} in run {run_id!r}.")
        packet = packets[-1]
        if packet.status == GateStatus.PENDING:
            raise ValueError(f"gate packet {packet.packet_id} is still pending.")
        started = time.monotonic()
        started_at = datetime.now(UTC).isoformat()
        if packet.status == GateStatus.APPROVED:
            current = compute_packet_hash(packet.action, node.id, dict(node.inputs))
            if current != packet.packet_hash:
                node.status = PlanStatus.FAILED
                node.error = (
                    "gate packet no longer matches the node (action or inputs"
                    " changed); approval void"
                )
                self._store.save(plan)
                return self._finish_run(
                    run_id,
                    plan,
                    contract,
                    version=1,
                    attempts=[],
                    decision_history=[
                        {
                            "version": 1,
                            "decision": "escalate",
                            "reason": "gate packet hash mismatch — approval void",
                        }
                    ],
                    escalation="gate packet hash mismatch — approval void",
                    started=started,
                    started_at=started_at,
                )
            node.status = PlanStatus.READY
            node.error = None
            self._store.save(plan)
            self._log(
                "loop.gate.approved",
                run_id=run_id,
                packet_id=packet.packet_id,
                node_id=node.id,
            )
            return self.run_plan(plan, contract, run_id=run_id, replan_fn=replan_fn)
        # DENIED or EXPIRED: deny on timeout is a denial.
        reason = (
            f"gate denied by {packet.decided_by}"
            if packet.status == GateStatus.DENIED
            else "gate expired without a decision (deny on timeout)"
        )
        node.status = PlanStatus.FAILED
        node.error = reason
        node.measurement = {
            "node_id": node.id,
            "verdict": VERDICT_FAIL,
            "detail": reason,
            "plan_version": 1,
        }
        self._store.save(plan)
        self._record_experiments(
            run_id,
            goal_key_for(contract.objective),
            plan.intent.project_type,
            [node],
            [node.measurement],
            "ESCALATE",
        )
        self._log(
            "loop.gate.denied",
            run_id=run_id,
            packet_id=packet.packet_id,
            node_id=node.id,
            reason=reason,
        )
        return self._finish_run(
            run_id,
            plan,
            contract,
            version=1,
            attempts=[],
            decision_history=[
                {"version": 1, "decision": "escalate", "reason": reason}
            ],
            escalation=reason,
            started=started,
            started_at=started_at,
        )

    def _resume_version_base(
        self, run_id: str, recorded_version: int
    ) -> tuple[int, list[str]]:
        """Reconcile the recorded version against the plan files.

        The continuation never reuses a plan version number whose
        file already exists: when the run directory holds a plan
        version beyond the record (the loop wrote the version and
        died before its next persist), the disk version is adopted
        as the base — the state-store plan is that version's plan,
        and the counters restore conservatively from the record.
        When the recorded version's own file is missing, the
        state-store plan still governs; the gap is recorded, not
        papered over.
        """
        corrections: list[str] = []
        run_dir = self._run_store.run_dir(run_id)
        on_disk: list[int] = []
        for found in run_dir.glob("plan-v*.json"):
            stem = found.name[len("plan-v") : -len(".json")]
            if stem.isdigit():
                on_disk.append(int(stem))
        base = recorded_version
        if on_disk and max(on_disk) > recorded_version:
            base = max(on_disk)
            corrections.append(
                f"run_state records version {recorded_version} but "
                f"plan-v{base:03d}.json exists on disk; the disk "
                "version is adopted as the continuation base and "
                "the counters restore conservatively from the record"
            )
        if on_disk and recorded_version not in on_disk:
            corrections.append(
                f"plan-v{recorded_version:03d}.json named by run_state "
                "is missing from the run directory; the state-store "
                "plan governs"
            )
        return base, corrections

    def _reconcile_resume_plan(
        self, plan: ExecutionPlan
    ) -> list[str]:
        """Reconcile the loaded plan against the workspace on disk.

        Corrections, each recorded and returned:

        - a node left RUNNING died mid-flight with its process; it
          is returned to a runnable state through the loop's own
          _reset_nodes, because parking happens only at pass
          boundaries — no live execution can own it now;
        - a COMPLETED node whose declared write targets or
          criteria-referenced files have vanished from the tree
          while the run sat is reset the same way: its completion
          evidence is gone, so it re-runs (the design's
          stale-evidence rule). Presence is all the record can
          check — version tree snapshots persist only at shipping
          settlement, so a changed-but-present file is beyond this
          check and is left to the contract probes;
        - a declared write target of a node that never completed
          is present on disk anyway: the appearance is recorded,
          never trusted — presence is not verification, and the
          node still runs when its turn comes.
        """
        corrections: list[str] = []
        running = [
            n.id for n in plan.nodes if n.status == PlanStatus.RUNNING
        ]
        if running:
            self._reset_nodes(plan, running)
            for node_id in running:
                corrections.append(
                    f"node {node_id} stood RUNNING when the previous "
                    "process died; returned to READY to re-run"
                )
        root_value = (plan.metadata or {}).get("repo_root")
        root = Path(str(root_value)) if root_value else None

        def _present(path_text: str) -> bool | None:
            candidate = Path(path_text)
            if root is not None and not candidate.is_absolute():
                candidate = root / candidate
            try:
                return candidate.is_file()
            except OSError:
                return None

        for node in plan.nodes:
            targets = list(write_targets_for_node(node))
            if node.status == PlanStatus.COMPLETED:
                referenced = list(targets)
                for criterion in node.criteria or []:
                    if isinstance(criterion, dict) and isinstance(
                        criterion.get("path"), str
                    ):
                        referenced.append(str(criterion["path"]))
                missing = [
                    target
                    for target in dict.fromkeys(referenced)
                    if _present(target) is False
                ]
                if missing:
                    self._reset_nodes(plan, [node.id])
                    corrections.append(
                        f"node {node.id} stood COMPLETED but its "
                        "recorded files are missing from the tree "
                        f"({', '.join(missing)}); reset to re-run"
                    )
            elif targets:
                appeared = [
                    target for target in targets if _present(target) is True
                ]
                if appeared:
                    corrections.append(
                        f"files declared by node {node.id}, which "
                        "never completed, are present on disk anyway "
                        f"({', '.join(appeared)}); recorded, not "
                        "trusted — the node still runs"
                    )
        return corrections

    def _resume_gate_park(
        self,
        run_id: str,
        plan: ExecutionPlan,
        node: PlanNode,
        park: dict[str, Any],
        contract: GoalContract,
        base_version: int,
        corrections: list[str],
    ) -> tuple[str, str | None, str | None]:
        """Check one approval park against the gate store (disk).

        Returns (outcome, stamp, reason): "unparked" when the
        approval stands and the node is READY again; "parked" when
        the packet is still pending; "terminal" when the branch
        closes here — denied, expired, void, or unrecoverable —
        with the branch-cause stamp and the honest reason.
        """
        ref = park.get("resume_ref")
        packet = self._gate_store.get(str(ref)) if ref else None
        if packet is None:
            packets = [
                pkt
                for pkt in self._gate_store.list_for_run(run_id)
                if pkt.node_id == node.id
            ]
            packet = packets[-1] if packets else None
            if packet is not None and ref:
                corrections.append(
                    f"gate packet {ref} recorded for node {node.id} "
                    "is absent from the gate store; the node's "
                    f"latest packet {packet.packet_id} governs"
                )
        if packet is None:
            reason = (
                f"gate packet {ref} recorded at park time is missing "
                "from the gate store; the approval is unrecoverable"
                if ref
                else f"no gate packet exists for node {node.id}; "
                "the approval is unrecoverable"
            )
            node.status = PlanStatus.FAILED
            node.error = reason
            plan.touch()
            return ("terminal", "approval_void", reason)
        if packet.status == GateStatus.PENDING:
            return (
                "parked",
                None,
                f"gate packet {packet.packet_id} is still pending",
            )
        if packet.status == GateStatus.APPROVED:
            current = compute_packet_hash(
                packet.action, node.id, dict(node.inputs)
            )
            if current != packet.packet_hash:
                node.status = PlanStatus.FAILED
                node.error = (
                    "gate packet no longer matches the node (action or "
                    "inputs changed); approval void"
                )
                plan.touch()
                self._log(
                    "loop.gate.void",
                    run_id=run_id,
                    packet_id=packet.packet_id,
                    node_id=node.id,
                )
                return (
                    "terminal",
                    "approval_void",
                    "gate packet hash mismatch — approval void",
                )
            node.status = PlanStatus.READY
            node.error = None
            node.park_reason = None
            plan.touch()
            self._gate_packets[run_id] = packet.packet_id
            self._log(
                "loop.gate.approved",
                run_id=run_id,
                packet_id=packet.packet_id,
                node_id=node.id,
            )
            return ("unparked", None, None)
        # DENIED or EXPIRED: deny on timeout is a denial. The node
        # fails honestly, the denial is recorded in experiment
        # memory, and the question is never re-asked.
        reason = (
            f"gate denied by {packet.decided_by}"
            if packet.status == GateStatus.DENIED
            else "gate expired without a decision (deny on timeout)"
        )
        node.status = PlanStatus.FAILED
        node.error = reason
        node.measurement = {
            "node_id": node.id,
            "verdict": VERDICT_FAIL,
            "detail": reason,
            "plan_version": base_version,
        }
        plan.touch()
        self._record_experiments(
            run_id,
            goal_key_for(contract.objective),
            plan.intent.project_type,
            [node],
            [node.measurement],
            "ESCALATE",
        )
        self._log(
            "loop.gate.denied",
            run_id=run_id,
            packet_id=packet.packet_id,
            node_id=node.id,
            reason=reason,
        )
        return ("terminal", "gate_denied", reason)

    @staticmethod
    def _resume_input_park(
        node: PlanNode,
        park: dict[str, Any],
        input_decisions: dict[str, dict[str, Any]],
        used_inputs: dict[str, dict[str, Any]],
    ) -> tuple[str, str | None, str | None]:
        """Check one external-input park against the caller's
        recorded decisions. No decision for the node — the branch
        stays parked; silence is not an input. A supplied decision
        is recorded (who, when, the note) and the node returns to
        DRAFT, so the executor re-resolves whatever it was waiting
        on rather than trusting that it now exists."""
        decision = input_decisions.get(node.id)
        if decision is None:
            return (
                "parked",
                None,
                f"node {node.id} still waits on external input: "
                f"{park.get('needed_what') or node.park_reason or 'external input'}",
            )
        used_inputs[node.id] = {
            "decided_by": decision.get("decided_by"),
            "decided_at": decision.get("decided_at")
            or datetime.now(UTC).isoformat(),
            "note": decision.get("note"),
        }
        node.status = PlanStatus.DRAFT
        node.error = None
        node.park_reason = None
        return ("unparked", None, None)

    @staticmethod
    def _release_waiting(plan: ExecutionPlan) -> list[str]:
        """Return WAITING nodes whose dependencies now stand clear
        to DRAFT, transitively. A resumed branch's remainder waits
        on the parked node, not on the resume itself: as ancestors
        clear, dependents become ordinary un-run nodes again. A
        node whose dependency is absent from the plan, or still
        parked or failed, keeps waiting."""
        node_map = plan.node_map()
        released: list[str] = []
        changed = True
        while changed:
            changed = False
            for node in plan.nodes:
                if node.status != PlanStatus.WAITING:
                    continue
                deps = [node_map.get(dep_id) for dep_id in node.depends_on]
                if all(
                    dep is not None
                    and dep.status
                    in (
                        PlanStatus.COMPLETED,
                        PlanStatus.DRAFT,
                        PlanStatus.READY,
                    )
                    for dep in deps
                ):
                    node.status = PlanStatus.DRAFT
                    node.park_reason = None
                    released.append(node.id)
                    changed = True
        if released:
            plan.touch()
        return released

    def _resume_from_state(
        self,
        run_id: str,
        plan_id: str,
        plan: ExecutionPlan,
        contract: GoalContract,
        state: dict[str, Any],
        *,
        replan_fn: ReplanFn | None,
        input_decisions: dict[str, dict[str, Any]],
    ) -> RunResult:
        """The generalized resume (BACKLOG #167 step 3).

        Order matters: reconcile the record against disk first,
        then check each parked branch's resume condition against
        the reconciled plan, then re-enter the loop as a
        continuation version — or, when a gate decision closed
        every branch that could move, finish honestly with the
        record refreshed.
        """
        if state.get("schema") != 1:
            raise ValueError(
                f"run {run_id!r} has run_state schema "
                f"{state.get('schema')!r}; this resume reads schema 1."
            )
        if state.get("plan_id") not in (None, plan_id):
            raise ValueError(
                f"run_state for run {run_id!r} records plan "
                f"{state.get('plan_id')!r}, not {plan_id!r}."
            )
        started = time.monotonic()
        bundle = _resume_bundle(state)
        corrections: list[str] = []
        base_version, version_corrections = self._resume_version_base(
            run_id, bundle["version"]
        )
        corrections.extend(version_corrections)
        bundle["version"] = base_version
        bundle["judge"] = Judge.from_snapshot(
            contract.budget,
            bundle["judge_snapshot"],
            current_version=base_version,
        )
        corrections.extend(self._reconcile_resume_plan(plan))

        # The resume conditions, from the record's park entries —
        # plus any node the plan shows parked with no record entry
        # (the previous process died between the executor's save
        # and the loop's persist, so the park was never recorded).
        registry = build_registry(plan)
        node_map = plan.node_map()
        parks: list[tuple[str, dict[str, Any]]] = []
        covered: set[str] = set()
        for record in state.get("branches") or []:
            for park in record.get("parks") or []:
                parks.append((str(record.get("branch_id")), park))
                covered.add(str(park.get("node_id")))
        for node in plan.nodes:
            if node.id in covered or node.status not in (
                PlanStatus.AWAITING_APPROVAL,
                PlanStatus.PARKED,
            ):
                continue
            cause = (
                "awaiting_approval"
                if node.status == PlanStatus.AWAITING_APPROVAL
                else "external_input"
            )
            parks.append(
                (
                    registry.branch_key(node.id),
                    {
                        "node_id": node.id,
                        "cause": cause,
                        "resume_ref": None,
                        "needed_what": node.park_reason or cause,
                    },
                )
            )
            corrections.append(
                f"node {node.id} stands {node.status.value} in the "
                "plan with no park record in run_state; its resume "
                "condition is checked from the plan and the stores "
                "directly"
            )

        if not parks:
            if state.get("finished"):
                # The no-op: a finished run with nothing parked has
                # nothing to resume. Refuse, and change nothing.
                raise ValueError(
                    f"run {run_id!r} is already finished; "
                    "nothing to resume."
                )
            # A run killed mid-flight, before any park: the
            # reconciliation above already returned its mid-flight
            # nodes to a runnable state; re-enter and let the loop
            # continue from the restored record.
            bundle["decision_history"].append(
                {
                    "version": base_version + 1,
                    "decision": "resume",
                    "reason": (
                        "resume after the previous process died "
                        "mid-flight; no branch was parked"
                    ),
                    "failure_class": "",
                    "branch_id": None,
                    "branch_ids": [],
                    "reconciliation": corrections,
                }
            )
            self._store.save(plan)
            return self.run_plan(
                plan,
                contract,
                run_id=run_id,
                replan_fn=replan_fn,
                _resume_state=bundle,
            )

        unparked: list[str] = []
        terminal: list[tuple[str, str, str]] = []
        still_waiting: list[str] = []
        acted_branches: set[str] = set()
        used_inputs: dict[str, dict[str, Any]] = {}
        for branch_id, park in parks:
            node_id = str(park.get("node_id"))
            node = node_map.get(node_id)
            if node is None:
                corrections.append(
                    f"park record for node {node_id} (branch "
                    f"{branch_id}) names a node absent from the "
                    "current plan; the record is dropped and the "
                    "plan governs"
                )
                continue
            if node.status not in (
                PlanStatus.AWAITING_APPROVAL,
                PlanStatus.PARKED,
            ):
                corrections.append(
                    f"park record for node {node_id} is stale: the "
                    f"node now stands {node.status.value} in the "
                    "plan, which governs"
                )
                continue
            if node.status == PlanStatus.AWAITING_APPROVAL:
                outcome, stamp, reason = self._resume_gate_park(
                    run_id,
                    plan,
                    node,
                    park,
                    contract,
                    base_version,
                    corrections,
                )
            else:
                outcome, stamp, reason = self._resume_input_park(
                    node, park, input_decisions, used_inputs
                )
            acted_branches.add(branch_id)
            if outcome == "unparked":
                unparked.append(node_id)
            elif outcome == "terminal":
                assert stamp is not None and reason is not None
                terminal.append((node_id, stamp, reason))
            else:
                still_waiting.append(
                    reason or f"node {node_id} still parked"
                )

        if unparked:
            released = self._release_waiting(plan)
            summary_bits = [f"resumed nodes {sorted(unparked)}"]
            if released:
                summary_bits.append(
                    f"dependents returned to draft: {sorted(released)}"
                )
            if terminal:
                summary_bits.append(
                    "branches closed by a gate decision: "
                    + ", ".join(node_id for node_id, _, _ in terminal)
                )
            if still_waiting:
                summary_bits.append(
                    "still parked: " + "; ".join(still_waiting)
                )
            bundle["decision_history"].append(
                {
                    "version": base_version + 1,
                    "decision": "resume",
                    "reason": "resume: " + "; ".join(summary_bits),
                    "failure_class": "",
                    "branch_id": None,
                    "branch_ids": sorted(acted_branches),
                    "reconciliation": corrections,
                    "input_decisions": used_inputs,
                }
            )
            self._store.save(plan)
            return self.run_plan(
                plan,
                contract,
                run_id=run_id,
                replan_fn=replan_fn,
                _resume_state=bundle,
            )

        if terminal:
            # Nothing un-parked and at least one branch closed by a
            # gate decision: finish honestly, with the record
            # refreshed from the restored accumulators (the old
            # resume's finishes never rewrote run_state.json — the
            # step-2 known limit this closes).
            reason = "; ".join(
                f"node {node_id}: {text}"
                for node_id, _, text in terminal
            )
            bundle["decision_history"].append(
                {
                    "version": base_version,
                    "decision": "resume",
                    "reason": "resume: " + reason,
                    "failure_class": "",
                    "branch_id": None,
                    "branch_ids": sorted(acted_branches),
                    "reconciliation": corrections,
                    "input_decisions": used_inputs,
                }
            )
            bundle["decision_history"].append(
                {
                    "version": base_version,
                    "decision": "escalate",
                    "reason": reason,
                }
            )
            self._store.save(plan)
            self._persist_run_state(
                run_id,
                judge=bundle["judge"],
                plan=plan,
                version=base_version,
                attempts=bundle["attempts"],
                decision_history=bundle["decision_history"],
                version_outcomes=bundle["version_outcomes"],
                version_probe_results=bundle["version_probe_results"],
                declared_targets_all=bundle["declared_targets_all"],
                repair_candidate_versions=bundle[
                    "repair_candidate_versions"
                ],
                branch_records=bundle["branch_records"],
                branch_causes=bundle["branch_causes"],
                park_first_seen=bundle["park_first_seen"],
                started_at=bundle["started_at"],
                finished=True,
                terminal_stamp=(terminal[0][1], reason),
            )
            return self._finish_run(
                run_id,
                plan,
                contract,
                version=base_version,
                attempts=bundle["attempts"],
                decision_history=bundle["decision_history"],
                escalation=reason,
                started=started,
                started_at=bundle["started_at"],
            )

        # Nothing could proceed: every condition is still unmet.
        # Silence is not an input — raise, the way a still-pending
        # packet raises in the gate-only path.
        raise ValueError(
            f"run {run_id!r} cannot resume yet: "
            + "; ".join(still_waiting)
        )

    def run_goal(
        self,
        contract: GoalContract,
        intent: TaskIntent,
        nodes: list[PlanNode] | list[dict[str, Any]] | None = None,
        *,
        run_id: str | None = None,
        plan_id: str | None = None,
        replan_fn: ReplanFn | None = None,
    ) -> RunResult:
        """Build a plan for a goal (from explicit nodes) and run it.

        ``nodes`` must be supplied for now; the LLM planning path
        (``plan_task_intent``) is wired in when the loop re-plans (M1).
        """
        if nodes is None:
            raise ValueError(
                "run_goal requires explicit nodes in M0; LLM planning is wired in M1."
            )
        plan = build_execution_plan(intent, nodes, plan_id=plan_id)
        self._store.save(plan)
        return self.run_plan(plan, contract, run_id=run_id, replan_fn=replan_fn)

    # ── Helpers ──────────────────────────────────────────────────────────

    def _assess_plan_repeats(
        self, plan: ExecutionPlan, goal_key: str, domain: str
    ) -> tuple[str | None, list[str]]:
        """Adjudicate a plan's nodes against experiment memory.

        Returns (veto, warnings): the first vetoed repeat's human
        description, and the warnings for signature matches the
        substance check cleared to proceed. Matching is by approach
        signature (memory.approach_signature): the node's mechanism
        and targets, never its objective/hypothesis wording — and
        only against approaches that were actually tried (executed
        stage; see ExperimentStore.executed_approach_records). A
        signature match alone no longer vetoes: the substance check
        (judge.assess_approach_repeat) decides whether this plan is
        the approach that was measured FAIL — identical payload, or
        hollow by the deterministic confession rule — or a different
        payload that merely shares the mechanism and targets, which
        proceeds with the historical failure carried as a warning.
        Plumbing nodes (test runs, live checks, server starts) have
        no signature and can never be a repeat. A node carrying the
        system's repair note (``differs_by``, written only by the
        repair path when it splices a measured fix; parse strips any
        model-emitted value) is not a repeat — the change is
        acknowledged by the system itself.
        """
        records = self._memory_store.executed_approach_records(goal_key, domain)
        if not records:
            return None, []
        veto: str | None = None
        warnings: list[str] = []
        for node in plan.nodes:
            assessment = assess_approach_repeat(node, records)
            if assessment is None:
                continue
            if assessment.veto:
                if veto is None:
                    veto = assessment.reason
            else:
                warnings.append(assessment.reason)
        return veto, warnings

    def _find_repeated_approach(
        self, plan: ExecutionPlan, goal_key: str, domain: str
    ) -> str | None:
        """A node whose repeat of a recorded failed approach vetoes.

        The veto-only view of _assess_plan_repeats: a human
        description of the first substantively-repeating node, or
        None when every signature match was cleared by the substance
        check (or there was no match at all).
        """
        veto, _warnings = self._assess_plan_repeats(plan, goal_key, domain)
        return veto

    def _record_experiments(
        self,
        run_id: str,
        goal_key: str,
        domain: str,
        ran_nodes: list[PlanNode],
        measurements: list[dict[str, Any]],
        decision_value: str,
    ) -> None:
        """Append one experiment record per measured node (M2).

        Written to the SQLite memory store (cross-run) and to the run's
        memory.jsonl (per-run record). A node that passed records CONTINUE;
        a failed node records the judge's decision for the pass.
        """
        by_id = {m.get("node_id"): m for m in measurements}
        for node in ran_nodes:
            measurement = by_id.get(node.id) or node.measurement or {}
            if not measurement:
                continue
            # Decisions are stored uppercase (CONTINUE/RETRY/REPLAN/
            # ESCALATE) to match the design doc's experiment schema; the
            # judge's enum values are lowercase.
            node_decision = (
                "CONTINUE"
                if measurement.get("verdict") == VERDICT_PASS
                else decision_value.upper()
            )
            record = self._memory_store.record(
                run_id=run_id,
                goal_key=goal_key,
                domain=domain,
                node=node,
                measurement=measurement,
                decision=node_decision,
            )
            self._run_store.append_memory(run_id, record)

    def _reset_nodes(
        self,
        plan: ExecutionPlan,
        node_ids: list[str],
        command_overrides: dict[str, str] | None = None,
    ) -> None:
        """Return nodes to READY for a retry (M1).

        BACKLOG #160 (F5): a node the judge stamped a varied
        command for (a timed-out verify node) is reset WITH the
        override — re-executing the byte-identical command against
        a deterministic hang is what the variation exists to stop.
        The original command is preserved on the node under
        "timeout_retry_original_command" the first time an
        override lands, so the run record keeps what the plan
        authored. Nodes without an override reset unchanged,
        exactly as before.
        """
        overrides = command_overrides or {}
        for node in plan.nodes:
            if node.id in node_ids:
                node.status = PlanStatus.READY
                node.error = None
                node.measurement = {}
                override = overrides.get(node.id)
                if override:
                    inputs = dict(node.inputs or {})
                    key = (
                        "command"
                        if isinstance(inputs.get("command"), str)
                        else "cmd"
                    )
                    original = inputs.get(key)
                    if (
                        isinstance(original, str)
                        and original != override
                    ):
                        inputs.setdefault(
                            "timeout_retry_original_command", original
                        )
                        inputs[key] = override
                        node.inputs = inputs
        plan.touch()
        self._store.save(plan)

    # ── Goal evaluation ──────────────────────────────────────────────────

    @staticmethod
    def _lineage_node_records(
        nodes: list[PlanNode],
    ) -> list[dict[str, Any]]:
        """Per-node lineage facts for one plan version (build #29).

        The node's identity, objective, claw, its clause declaration
        (implements / verifies — read with the clause layer's own
        parser), its repair lineage fields (responds_to /
        differs_by), and whether it carries filled content, with
        that content's hash — never the content itself. Read-only:
        this shapes facts the plan already carries, for the
        recorder.
        """
        import hashlib

        records: list[dict[str, Any]] = []
        for node in nodes:
            implements, verifies, _error = node_clause_declaration(node)
            content = (node.inputs or {}).get("content")
            records.append(
                {
                    "id": node.id,
                    "objective": node.objective,
                    "assigned_claw": node.assigned_claw,
                    "implements": implements,
                    "verifies": verifies,
                    "responds_to": node.responds_to or None,
                    "differs_by": node.differs_by or None,
                    "has_content": isinstance(content, str),
                    "content_sha256": (
                        hashlib.sha256(
                            content.encode("utf-8")
                        ).hexdigest()
                        if isinstance(content, str)
                        else None
                    ),
                }
            )
        return records

    def _snapshot_version_tree(
        self, plan: ExecutionPlan, declared_targets_all: set[str]
    ) -> dict[str, bytes | None] | None:
        """Snapshot the produced files as this version left them.

        The target set is the union of declared write targets over
        every version so far (accumulated into
        ``declared_targets_all``), resolved against the plan's repo
        root exactly as the judge's missing-target check resolves
        them. A target maps to its content bytes, or None when it
        does not exist after this version. Returns None when the
        plan names no repo root — without a root there is no tree
        the loop is responsible for — or when no target is
        snapshot-able. Files over the cap and non-file paths are
        skipped: a version that cannot be snapshotted simply
        cannot be shipped back to.
        """
        root_value = (plan.metadata or {}).get("repo_root")
        if not root_value:
            return None
        root = Path(str(root_value))
        declared_targets_all.update(write_targets_for_nodes(plan.nodes))
        entries: dict[str, bytes | None] = {}
        for target in sorted(declared_targets_all):
            resolved = root / target
            try:
                if resolved.is_file():
                    if resolved.stat().st_size > _TREE_SNAPSHOT_FILE_CAP:
                        continue
                    entries[target] = resolved.read_bytes()
                elif resolved.exists():
                    continue
                else:
                    entries[target] = None
            except OSError:
                continue
        return entries or None

    @staticmethod
    def _direct_repair_reprobe(
        clauses: list[dict[str, Any]],
        root: Path,
        target: str,
        baseline: list[dict[str, Any]],
    ) -> Any:
        """The post-patch re-probe hook for one target (build #34).

        The closure the executor calls after a patch is written:
        re-run the contract probes against the patched tree and
        return the flips — measurements of the target file that
        were passing in `baseline` and fail (or vanish) now
        (contract_clauses.probe_flips). The executor's contract
        is that a non-empty return restores the standing bytes,
        so the baseline advances only on a clean re-probe: the
        target's slice is replaced by the fresh measurements,
        and the next obligation is judged against the tree the
        retained patches actually left.
        """

        def _reprobe() -> list[dict[str, Any]]:
            fresh = run_contract_probes(clauses, str(root))
            flips = probe_flips(baseline, fresh, target=target)
            if not flips:
                baseline[:] = [
                    record
                    for record in baseline
                    if record.get("file") != target
                ] + [
                    dict(record)
                    for record in fresh
                    if record.get("file") == target
                ]
            return flips

        return _reprobe

    def _direct_repair_pass(
        self,
        run_id: str,
        plan: ExecutionPlan,
        *,
        parent_version: int,
        failures: list[dict[str, Any]],
        goal_text: str | None,
        declared_targets_all: set[str],
        version_outcomes: dict[int, dict[str, Any]],
        version_measurements_map: dict[int, list[dict[str, Any]]],
        version_probe_results: dict[int, list[dict[str, Any]]],
        version_snapshots: dict[int, dict[str, bytes | None]],
        version_clause_states: dict[int, dict[str, dict[str, Any]]]
        | None = None,
        repair_candidate_versions: set[int],
        lineage_recorder: LineageRecorder | None = None,
    ) -> dict[str, Any] | None:
        """Execute one version's direct repair obligations (build #32).

        Campaign build #32: one repair obligation per diagnosed
        defect, opened straight from the probe failure records —
        the planner is not consulted for creation or execution
        (planner.execute_direct_repair_obligation). Obligations
        run sequentially in defect-id order against the evolving
        live tree: the diagnostic battery's patches were applied
        in sequence to one tree, and a later obligation's model
        sees the file as the earlier obligations left it.

        When at least one obligation changed a file, the repaired
        tree is registered as a CANDIDATE version under the next
        free version number: its targets join the declared set,
        its tree is snapshotted, the contract probes re-run
        against it, and its outcome is recorded with the parent
        version's failed-node / failed-criterion counts INHERITED
        — the repair version executed no plan nodes, so it can
        win selection on probe greens or recency, never on erased
        node failures. The re-plan path skips repair-candidate
        numbers, and a later RETRY re-executes the parent plan
        version without touching the candidate's records. When
        nothing changed there is no candidate, but the
        obligations are still recorded in the lineage.

        Campaign build #33: obligations are grouped into repair
        families — (clause, probe, file), the contract's identity
        for one measured behavior — and executed ONE per family,
        carrying the family's full scope: every record of this
        version's probe run in the family, passing measurements
        included (contract_clauses.repair_family_scope). Arm
        #41's per-record obligations patched one flow at a time
        and oscillated; the family's records are simultaneous
        constraints on shared handling, so the repair is aimed at
        the family, and the executor's outcome is recorded once
        per member defect in the lineage. A defect whose record
        names no file keeps build #32's decline, and one with a
        file but no family key executes alone, as in build #32.

        Campaign build #34: an executed obligation whose file
        the parent version's probe run measured also carries a
        post-patch re-probe hook (see _direct_repair_reprobe).
        A patch that flips a passing measurement fails inside
        the executor and retries there; the candidate registered
        below is still judged by the same full probe run as
        before — the re-probe guards the attempt, the verifier
        still judges the tree.

        Returns {"version", "failures"} for a registered
        candidate (failures = the candidate's own probe
        failures), else None.
        """
        root_value = (plan.metadata or {}).get("repo_root")
        if not failures or not root_value:
            return None
        root = Path(str(root_value))
        by_defect: dict[str, dict[str, Any]] = {}
        for record in failures:
            if not isinstance(record, dict):
                continue
            defect_id = defect_id_for_record(record)
            if defect_id not in by_defect:
                by_defect[defect_id] = record
        # Build #33: group the diagnosed defects into repair
        # families and execute one obligation per family (the
        # docstring above). The scope source is this version's
        # FULL probe results — the passing measurements are half
        # the scope — falling back to the failures themselves
        # when the full set was not recorded.
        all_records = version_probe_results.get(parent_version) or []
        if not all_records:
            all_records = list(failures)
        # Build #34: the re-probe baseline — the parent version's
        # full probe results, advanced by the hook factory to
        # each retained patch's fresh measurements. Clauses ride
        # the plan metadata (the same frozen list
        # _run_contract_probes reads); without them there are no
        # probes to re-run and no hook.
        clauses = clauses_from_metadata(plan.metadata)
        reprobe_baseline: list[dict[str, Any]] = [
            dict(record) for record in all_records
        ]
        families: dict[tuple[str, str, str], list[str]] = {}
        units: list[list[str]] = []
        for defect_id in sorted(by_defect):
            record = by_defect[defect_id]
            target = record.get("file")
            key = (
                repair_family_key(record)
                if isinstance(target, str) and target
                else None
            )
            if key is None:
                units.append([defect_id])
            elif key in families:
                families[key].append(defect_id)
            else:
                families[key] = [defect_id]
                units.append(families[key])
        units.sort(key=lambda member_ids: member_ids[0])
        obligations: list[dict[str, Any]] = []
        changed_targets: list[str] = []
        family_count = 0
        for member_ids in units:
            defect_id = member_ids[0]
            record = by_defect[defect_id]
            target = record.get("file")
            if not isinstance(target, str) or not target:
                obligations.append(
                    {
                        "defect_id": defect_id,
                        "clause_id": record.get("clause_id"),
                        "probe": record.get("probe"),
                        "flow": record.get("flow"),
                        "target": None,
                        "source": "direct",
                        "status": "declined",
                        "reason": "no_file_named",
                        "detail": (
                            "the probe record names no file; a "
                            "direct repair patches the file the "
                            "probe implicates, and this record "
                            "implicates none"
                        ),
                        "attempts": [],
                        "changed": False,
                        "before_sha256": None,
                        "after_sha256": None,
                    }
                )
                continue
            key = repair_family_key(record)
            scope = (
                repair_family_scope(all_records, key)
                if key is not None
                else None
            )
            reprobe = (
                self._direct_repair_reprobe(
                    clauses, root, target, reprobe_baseline
                )
                if clauses
                and any(
                    record.get("file") == target
                    for record in reprobe_baseline
                )
                else None
            )
            outcome = execute_direct_repair_obligation(
                defect_id=defect_id,
                record=dict(record),
                target=target,
                repo_root=root,
                goal_text=goal_text,
                scope=scope,
                reprobe=reprobe,
            )
            if len(member_ids) > 1:
                family_count += 1
                outcome["family_primary"] = defect_id
            obligations.append(outcome)
            for member_id in member_ids[1:]:
                member_record = by_defect[member_id]
                member = dict(outcome)
                member["defect_id"] = member_id
                member["clause_id"] = member_record.get("clause_id")
                member["probe"] = member_record.get("probe")
                member["flow"] = member_record.get("flow")
                member["family_primary"] = defect_id
                obligations.append(member)
            if outcome.get("changed") and target not in changed_targets:
                changed_targets.append(target)
        self._log(
            "loop.direct_repair.obligations",
            run_id=run_id,
            version=parent_version,
            obligations=len(obligations),
            families=family_count,
            patched=sum(
                1 for item in obligations if item.get("status") == "patched"
            ),
            exhausted=sum(
                1 for item in obligations if item.get("status") == "exhausted"
            ),
            declined=sum(
                1 for item in obligations if item.get("status") == "declined"
            ),
        )
        if not changed_targets:
            if lineage_recorder is not None:
                lineage_recorder.repair_obligations(
                    None,
                    parent_version=parent_version,
                    obligations=obligations,
                )
            return None
        candidate_version = parent_version + 1
        while (
            candidate_version in version_outcomes
            or candidate_version in repair_candidate_versions
        ):
            candidate_version += 1
        repair_candidate_versions.add(candidate_version)
        for target in changed_targets:
            declared_targets_all.add(target)
        candidate_failures = self._run_contract_probes(
            run_id, plan, candidate_version
        )
        probe_results_now = (plan.metadata or {}).get(
            PROBE_RESULTS_METADATA_KEY
        )
        probe_results_list = (
            probe_results_now if isinstance(probe_results_now, list) else []
        )
        if lineage_recorder is not None:
            lineage_recorder.diagnosis(
                candidate_version, probe_results_list, candidate_failures
            )
        parent_outcome = version_outcomes[parent_version]
        outcome = {
            "version": candidate_version,
            "probe_green": sum(
                1 for record in probe_results_list if record.get("ok")
            ),
            "probe_total": len(probe_results_list),
            "failed_nodes": parent_outcome["failed_nodes"],
            "failed_criteria": parent_outcome["failed_criteria"],
            "source": "direct_repair",
            "parent_version": parent_version,
        }
        version_probe_results[candidate_version] = [
            dict(record) for record in probe_results_list
        ]
        # BACKLOG #161 (F-C): the candidate's own clause accounting
        # -- the parent plan's nodes (the repair executed no plan
        # nodes) judged by the candidate's fresh probe run -- so a
        # shipped repair candidate faces the same shipped-tree
        # premise as any restored version.
        _candidate_clauses = clauses_from_metadata(plan.metadata)
        if _candidate_clauses and version_clause_states is not None:
            version_clause_states[candidate_version] = (
                _clause_state_records(
                    clause_states(
                        _candidate_clauses, plan.nodes, probe_results_list
                    )
                )
            )
        version_measurements_map[candidate_version] = []
        version_outcomes[candidate_version] = outcome
        snapshot = self._snapshot_version_tree(plan, declared_targets_all)
        if snapshot is not None:
            version_snapshots[candidate_version] = snapshot
        if lineage_recorder is not None:
            lineage_recorder.repair_obligations(
                candidate_version,
                parent_version=parent_version,
                obligations=obligations,
            )
            lineage_recorder.version_verified(
                candidate_version, outcome, snapshot
            )
        self._log(
            "loop.direct_repair.candidate",
            run_id=run_id,
            parent_version=parent_version,
            version=candidate_version,
            probe_green=outcome["probe_green"],
            probe_total=outcome["probe_total"],
        )
        return {"version": candidate_version, "failures": candidate_failures}

    def _settle_shipping(
        self,
        run_id: str,
        plan: ExecutionPlan,
        *,
        version_outcomes: dict[int, dict[str, Any]],
        version_measurements_map: dict[int, list[dict[str, Any]]],
        version_probe_results: dict[int, list[dict[str, Any]]],
        version_snapshots: dict[int, dict[str, bytes | None]],
        final_version: int,
        lineage_recorder: LineageRecorder | None = None,
    ) -> dict[str, Any]:
        """Rank the versions, ship the best one's tree, record it.

        Campaign build #18. Called only at a terminal finish with
        two or more executed versions. The rank order is
        _version_rank_key (probe flows green, failed nodes, failed
        measured criteria, recency). When the best version is not
        the final one and its snapshot exists, exactly the
        snapshot's manifest entries are restored into the
        workspace: present targets are rewritten with the
        snapshot's bytes, absent targets are unlinked. Targets
        first declared by later versions are left alone — the best
        version never claimed them, and deleting a file it never
        claimed could remove standing work. The snapshots and the
        outcome record are persisted now (trees/ +
        version_outcomes.json): they are written only for runs
        shipping judged, so a single-version run's directory is
        exactly as before.
        """
        outcomes = [version_outcomes[v] for v in sorted(version_outcomes)]
        best = _best_version_outcome(outcomes)
        assert best is not None  # the caller guarantees >= 2 outcomes
        shipped_version = int(best["version"])
        # The checks the final version lost to the shipped one,
        # from the same check-state machinery the judge's brief
        # facts use — aimed between the two versions: green in the
        # shipped version's records, red in the final's.
        history: dict[str, dict[int, bool]] = {}
        labels: dict[str, str] = {}
        details: dict[str, str] = {}
        for outcome in outcomes:
            v = int(outcome["version"])
            states = check_states(
                version_measurements_map.get(v, []),
                version_probe_results.get(v, []),
            )
            for key, state in states.items():
                history.setdefault(key, {})[v] = state["ok"]
                labels[key] = state["label"]
                if state["detail"]:
                    details[key] = state["detail"]
        lost: list[dict[str, Any]] = []
        if shipped_version != final_version:
            pair_history = {
                key: {
                    v: ok
                    for v, ok in states.items()
                    if v in (shipped_version, final_version)
                }
                for key, states in history.items()
            }
            lost = regressed_checks(pair_history, labels, details, final_version)
        restored = False
        snapshot = version_snapshots.get(shipped_version)
        root_value = (plan.metadata or {}).get("repo_root")
        if shipped_version != final_version and snapshot is not None and root_value:
            root = Path(str(root_value))
            for target in sorted(snapshot):
                content = snapshot[target]
                resolved = root / target
                try:
                    if content is None:
                        resolved.unlink(missing_ok=True)
                    else:
                        resolved.parent.mkdir(parents=True, exist_ok=True)
                        resolved.write_bytes(content)
                except OSError:
                    continue
            restored = True
        for v, entries in sorted(version_snapshots.items()):
            self._run_store.write_version_tree(run_id, v, entries)
        shipping: dict[str, Any] = {
            "shipped_version": shipped_version,
            "final_version": final_version,
            "restored": restored,
            "versions": outcomes,
            "lost_checks": lost,
        }
        self._run_store.write_version_outcomes(run_id, outcomes, shipping)
        self._log(
            "loop.shipping.decision",
            run_id=run_id,
            plan_id=plan.plan_id,
            shipped_version=shipped_version,
            final_version=final_version,
            restored=restored,
            lost_checks=[fact["check"] for fact in lost],
        )
        if lineage_recorder is not None:
            # Campaign build #29: the settlement for the lineage
            # record — the shipped version, the restore, the lost
            # checks, and every candidate's rank facts, so the
            # record shows why the winner won.
            lineage_recorder.shipping_settled(shipping, outcomes)
        return shipping

    def _run_contract_probes(
        self, run_id: str, plan: ExecutionPlan, version: int
    ) -> list[dict[str, Any]]:
        """Run the plan's contract probes; stamp + return failures.

        Campaign build #3: the frozen clause list rides the plan
        metadata (system-stamped at planning); a plan without one
        has no probes and this is a no-op, exactly as before. The
        results replace the metadata's previous record — the brief
        and the verdict gate judge the CURRENT tree, while the
        audit log keeps every version's outcome.
        """
        clauses = clauses_from_metadata(plan.metadata)
        if not clauses:
            return []
        root_value = (plan.metadata or {}).get("repo_root")
        if not root_value:
            return []
        results = run_contract_probes(clauses, str(root_value))
        plan.metadata[PROBE_RESULTS_METADATA_KEY] = results
        self._store.save(plan)
        failures = probe_failures(results)
        self._log(
            "loop.contract_probes",
            run_id=run_id,
            plan_id=plan.plan_id,
            version=version,
            probes=len(results),
            failing=sorted({str(record["clause_id"]) for record in failures}),
        )
        return failures

    def _evaluate_goal(
        self,
        contract: GoalContract,
        plan: ExecutionPlan,
        measurements: list[dict[str, Any]],
        elapsed_s: float,
        escalation: str | None,
        *,
        prior_verified_clause_ids: set[str] | None = None,
        prior_clause_evidence: dict[str, dict[str, Any]] | None = None,
        unresolved_behavioural_timeouts: list[str] | None = None,
        shipped_clause_states: dict[str, dict[str, Any]] | None = None,
        shipped_version: int | None = None,
    ) -> tuple[str, str]:
        """Evaluate the goal: base measures, then the clause gate.

        The base evaluation (measures, plan state, escalation) is
        unchanged from before campaign build #3. When the plan
        carries a frozen contract-clause list, the clause
        adjustment then applies: a PASS requires every clause
        verified or explicitly waived — the loop does not grade
        its own homework — and the budget-ended and partial
        outcomes get their own verdict words (PARTIAL /
        INCONCLUSIVE) instead of being conflated into FAIL.
        Plans without clauses return the base verdict untouched.
        """
        verdict, detail, kind = self._evaluate_goal_base(
            contract, plan, measurements, elapsed_s, escalation
        )
        # BACKLOG #96 (fix B, minimal form): a behavioural
        # verification node timed out in some version and no
        # behavioural node completed successfully in that version
        # or later -- the behaviour was never checked, so a PASS
        # is not available no matter what presence checks say.
        # (Verdict layer 2026-12-27: INCONCLUSIVE now maps to its
        # own terminal status, never FAILED.)
        if verdict == VERDICT_PASS and unresolved_behavioural_timeouts:
            return (
                VERDICT_INCONCLUSIVE,
                detail
                + " — behavioural verification timed out and was "
                "never successfully re-run (nodes: "
                + ", ".join(unresolved_behavioural_timeouts)
                + "); the run cannot complete on presence checks alone",
            )
        _prior_verified = prior_verified_clause_ids or set()
        clauses = clauses_from_metadata(plan.metadata)
        if not clauses:
            return verdict, detail
        # BACKLOG #113 Fix C: when the clause gate decides the
        # verdict, the base PASS headline "no success measures
        # declared" mislabels the driver — measures are
        # structurally empty for bash/scaffold plans (#112).
        # Suppress the phrase; the clause accounting below names
        # the real driver. No measures are synthesized.
        if detail == "plan completed; no success measures declared":
            detail = "plan completed"
        waivers_raw = (plan.metadata or {}).get(WAIVERS_METADATA_KEY)
        waivers = waivers_raw if isinstance(waivers_raw, dict) else None
        probe_results = (plan.metadata or {}).get(PROBE_RESULTS_METADATA_KEY)
        states = clause_states(
            clauses,
            plan.nodes,
            probe_results if isinstance(probe_results, list) else [],
            waivers,
        )
        # BACKLOG #90: a clause an earlier version of this same run
        # verified (or that was waived) and that the final version's
        # evidence does not mark failed stays verified -- the delta
        # plan that replaced the node list did not un-verify work
        # the run already checked. Promotion is from "unverified"
        # only: a clause the final probes or final verification
        # nodes fail stays failed.
        #
        # BACKLOG #161 (F-B): promotion restores a clause only when
        # the final version's evidence about it is silence. When
        # the final version DID run one of the clause's in-scope
        # verification nodes and it failed, the final evidence is a
        # failure the #147 shared-node granularity softened to
        # "unverified" (a shared verifier's single exit code cannot
        # be attributed to one clause) -- restoring the clause from
        # an earlier version labelled 9 of verification #5's runs
        # COMPLETED over a final verifier that was still failing,
        # the sample's strict-mislabel mechanism. Such a clause
        # stays unverified. A clause whose verifier the final
        # version dropped, or whose only failed verifier is an
        # out-of-scope full-suite node (never listed in
        # verify_nodes), still promotes exactly as before.
        _final_node_status = {node.id: node.status for node in plan.nodes}
        for _cid in _prior_verified:
            _info = states.get(_cid)
            if _info is not None and _info["state"] == "unverified":
                _ran_failed = [
                    _nid
                    for _nid in (_info.get("verify_nodes") or [])
                    if _final_node_status.get(_nid) == PlanStatus.FAILED
                ]
                if _ran_failed:
                    _info["reasons"] = list(_info.get("reasons") or []) + [
                        "not restored from an earlier version: "
                        "final-version verification node(s) "
                        + ", ".join(_ran_failed)
                        + " ran and failed"
                    ]
                    continue
                _info["state"] = "verified"
                _info["reasons"] = list(_info.get("reasons") or []) + [
                    "verified by an earlier plan version of this run"
                ]
        # BACKLOG #172 (slice 2): cross-version evidence
        # composition with a staleness guard. A clause the final
        # version leaves unverified -- but whose final probes are
        # green -- composes to verified when an executing verifier
        # passed for it in some version AT-OR-AFTER the last version
        # that wrote the clause's files (a write after the verifier
        # pass makes that pass stale; do not compose across it).
        # A final-version in-scope verifier that ran and failed
        # blocks composition exactly as it blocks #90 promotion
        # (#161 F-B). The reason names both evidence versions.
        _evidence = prior_clause_evidence or {}
        if _evidence:
            _probe_list = (
                probe_results if isinstance(probe_results, list) else []
            )
            _final_probe_green: dict[str, bool] = {}
            for _rec in _probe_list:
                if isinstance(_rec, dict):
                    _cid2 = str(_rec.get("clause_id"))
                    _final_probe_green[_cid2] = (
                        _final_probe_green.get(_cid2, True)
                        and bool(_rec.get("ok"))
                    )
            for _cid, _ev in _evidence.items():
                _info = states.get(_cid)
                if _info is None or _info["state"] != "unverified":
                    continue
                if not _final_probe_green.get(_cid):
                    continue
                _vv = _ev.get("verifier_version")
                if not isinstance(_vv, int):
                    continue
                _lw = _ev.get("last_write_version")
                if isinstance(_lw, int) and _vv < _lw:
                    _info["reasons"] = list(_info.get("reasons") or []) + [
                        "cross-version evidence not composed: "
                        f"executing verifier {_ev.get('verifier_node')} "
                        f"passed in version {_vv}, before the last "
                        f"write to the clause in version {_lw} "
                        "(stale, BACKLOG #172)"
                    ]
                    continue
                _ran_failed = [
                    _nid
                    for _nid in (_info.get("verify_nodes") or [])
                    if _final_node_status.get(_nid) == PlanStatus.FAILED
                ]
                if _ran_failed:
                    _info["reasons"] = list(_info.get("reasons") or []) + [
                        "cross-version evidence not composed: "
                        "final-version verification node(s) "
                        + ", ".join(_ran_failed)
                        + " ran and failed (BACKLOG #161 F-B)"
                    ]
                    continue
                _info["state"] = "verified"
                _info["reasons"] = list(_info.get("reasons") or []) + [
                    "composed cross-version evidence (BACKLOG #172): "
                    f"executing verifier {_ev.get('verifier_node')} "
                    f"passed in version {_vv} (at-or-after last write "
                    f"version {_lw}); probes green in the final version"
                ]
        # BACKLOG #167 step 4 (blocked-branch design §5): a live
        # stand-in caps the verdict. A clause the final plan serves
        # ONLY through an active substitution whose record does not
        # allow production counts as unverified, not verified — the
        # verification on record is the stand-in's own work. The
        # demotion runs after the #90 promotion above, on the final
        # plan's own service, so it is the last word on what the
        # shipped plan itself proves; the ordinary accounting below
        # then caps the run at PARTIAL for that clause.
        sub_records = active_substitution_records(plan.metadata)
        if sub_records:
            for _cid, _info in states.items():
                if _info["state"] != "verified":
                    continue
                _record = clause_substitution_cap(
                    _cid, plan.nodes, sub_records
                )
                if _record is not None:
                    _info["state"] = "unverified"
                    _limits = (
                        "; ".join(
                            str(item)
                            for item in _record.get("functional_limits")
                            or []
                        )
                        or "none declared"
                    )
                    _info["reasons"] = list(_info.get("reasons") or []) + [
                        "served only by active substitution "
                        f"{_record.get('id')} (stand-in node "
                        f"'{_record.get('node_id')}' for blocked node "
                        f"'{_record.get('blocked_node_id')}', "
                        "production_allowed: false); functional "
                        f"limits: {_limits}"
                    ]
        verified = sorted(
            cid for cid, info in states.items() if info["state"] == "verified"
        )
        waived = sorted(
            cid for cid, info in states.items() if info["state"] == "waived"
        )
        failed = sorted(
            cid for cid, info in states.items() if info["state"] == "failed"
        )
        unverified = sorted(
            cid for cid, info in states.items() if info["state"] == "unverified"
        )
        accounting = (
            f"contract clauses: {len(verified) + len(waived)}/{len(clauses)} "
            "verified or waived"
        )
        if failed:
            accounting += f"; failed: {', '.join(failed)}"
        if unverified:
            accounting += f"; unverified: {', '.join(unverified)}"
        detail = f"{detail} [{accounting}]"
        if verdict == VERDICT_PASS:
            if not failed and not unverified:
                return VERDICT_PASS, detail
            if failed and not verified and not waived:
                return VERDICT_FAIL, detail
            return VERDICT_PARTIAL, detail
        if verdict == VERDICT_FAIL and kind in ("escalation", "plan_failed"):
            if not failed and not unverified:
                # BACKLOG #161 (F-C): the conversion's premise --
                # "every contract clause verified or waived" -- is
                # judged on the final plan plus cross-version
                # promotion. When the run shipped an earlier
                # version's restored tree, the premise must ALSO
                # hold for the shipped version's own accounting:
                # verification #5 run 19 shipped v1 restored (its
                # server verifier had timed out and never passed)
                # on clause evidence earned by later versions, and
                # was labelled COMPLETED at 6/22. A restored tree
                # whose own accounting does not support the premise
                # ends the run inconclusive/partial, not PASS.
                _ship_gap = _shipped_override_gap(
                    states, shipped_clause_states, shipped_version
                )
                if _ship_gap is not None:
                    if kind == "escalation":
                        return VERDICT_INCONCLUSIVE, detail + _ship_gap
                    return VERDICT_PARTIAL, detail + _ship_gap
                # BACKLOG #90: every clause stands verified or
                # waived and the final probes do not fail any of
                # them -- the run's checks are green, so a terminal
                # escalation (a spent re-plan budget, a re-planner
                # failure after the work was verified) does not
                # override the completed verification. The label
                # follows the checks.
                return (
                    VERDICT_PASS,
                    detail
                    + " -- every contract clause verified or waived; "
                    "the terminal escalation does not override the "
                    "completed verification",
                )
            if not failed and unverified:
                # Verdict layer (2026-12-27): a process ending —
                # escalation, repair stall, blocked ledger,
                # auxiliary timeout — with NO clause failed is
                # inconclusive, whatever the verified count. The
                # old ladder returned PARTIAL (hence FAILED)
                # when some clauses verified and the rest were
                # merely unverified, and FAIL when none had
                # verified yet: execution history held veto
                # power over the tree. FAIL/PARTIAL now require
                # failed-clause evidence; unverified caps the
                # run at INCONCLUSIVE and blocks PASS exactly
                # as before.
                return (
                    VERDICT_INCONCLUSIVE,
                    detail
                    + " — the run ended before verification completed; "
                    "no clause failed",
                )
            if (verified or waived) and failed:
                return VERDICT_PARTIAL, detail
        return verdict, detail

    def _evaluate_goal_base(
        self,
        contract: GoalContract,
        plan: ExecutionPlan,
        measurements: list[dict[str, Any]],
        elapsed_s: float,
        escalation: str | None,
    ) -> tuple[str, str, str]:
        """The pre-build-#3 goal evaluation, plus a failure kind.

        The kind names which channel produced a FAIL (wall clock,
        escalation, plan state, or the contract's own measures) so
        the clause adjustment can tell a budget-ended run from a
        verified-unmet one without sniffing the detail text. The
        base rule stands as before: a run that passes every node
        but misses the contract's success measures is a goal
        failure — and evidence the criteria need strengthening, by
        a human, between runs.
        """
        if elapsed_s > contract.budget.max_wall_clock_s:
            return VERDICT_FAIL, (
                f"wall-clock budget exceeded: {elapsed_s:.1f}s > "
                f"{contract.budget.max_wall_clock_s}s"
            ), "wall_clock"
        if escalation is not None:
            return VERDICT_FAIL, f"escalated: {escalation}", "escalation"
        if plan.status == PlanStatus.FAILED:
            failed = [n.id for n in plan.nodes if n.status == PlanStatus.FAILED]
            return VERDICT_FAIL, f"plan failed; failed nodes: {failed}", "plan_failed"
        if plan.status == PlanStatus.NEEDS_TOOL:
            return VERDICT_FAIL, "plan needs a tool that does not exist yet", "needs_tool"
        if plan.status == PlanStatus.INCONCLUSIVE:
            return (
                VERDICT_INCONCLUSIVE,
                "plan ended inconclusive; no deterministic evidence either way",
                "plan_failed",
            )
        if plan.status == PlanStatus.AWAITING_APPROVAL:
            return VERDICT_UNMEASURABLE, "plan paused awaiting approval", "awaiting"
        if not contract.success_measures:
            return VERDICT_PASS, "plan completed; no success measures declared", "pass"

        merged: dict[str, Any] = {}
        for measurement in measurements:
            merged.update(measurement.get("metrics") or {})
        for measure in contract.success_measures:
            if measure.metric not in merged:
                return VERDICT_UNMEASURABLE, (
                    f"success measure {measure.name!r} unmeasurable: "
                    f"metric {measure.metric!r} not reported"
                ), "measure_missing"
            value = merged[measure.metric]
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                return VERDICT_FAIL, (
                    f"success measure {measure.name!r}: metric "
                    f"{measure.metric!r} is not numeric: {value!r}"
                ), "measure_unmet"
            if not _compare(measure.op, float(value), float(measure.value)):
                return VERDICT_FAIL, (
                    f"success measure {measure.name!r}: {measure.metric} "
                    f"{value} {measure.op} {measure.value} is false"
                ), "measure_unmet"
        return VERDICT_PASS, "all success measures met", "pass"

    def _resolve_verdict_seam(
        self,
        run_id: str,
        plan: ExecutionPlan,
        goal_verdict: str,
        goal_detail: str,
        escalation: str | None,
        decision_history: list[dict[str, Any]],
    ) -> tuple[str, str]:
        """QUEUE W W1: reach verdict_seam_resolution at finish.

        Called only on a process-terminal INCONCLUSIVE verdict.
        The seam's default verification pass is the terminal
        scoped contract probes over the shipped tree
        (contract_clauses.run_contract_probes over
        plan.metadata["repo_root"], with the plan's frozen
        clauses) -- no model call. A verified PASS/FAIL/PARTIAL
        from the seam becomes the run's criteria verdict; a
        no-verdict-yet outcome, a missing tree/clauses, or any
        seam error leaves the standing verdict untouched (the
        seam never breaks a finish).
        """
        try:
            clauses = clauses_from_metadata(plan.metadata)
            root_value = (plan.metadata or {}).get("repo_root")
            if not clauses or not root_value:
                return goal_verdict, goal_detail
            from freetalon.screening.failure_visibility import (
                failure_record_fragment,
                verdict_seam_resolution,
            )

            classification = failure_record_fragment(
                plan.status,
                goal_verdict=goal_verdict,
                goal_detail=goal_detail,
                escalation=escalation,
                decision_history=decision_history,
            ).get("failure_classification")
            resolution = verdict_seam_resolution(
                None,
                criteria_verdict=goal_verdict,
                failure_classification=classification,
                plan_status=plan.status,
                shipped_tree_root=root_value,
                clauses=clauses,
            )
        except Exception as exc:  # noqa: BLE001 - reported, not raised
            self._log(
                "loop.verdict_seam.error",
                run_id=run_id,
                plan_id=plan.plan_id,
                error=f"{type(exc).__name__}: {exc}",
            )
            return goal_verdict, goal_detail
        self._log(
            "loop.verdict_seam.resolution",
            run_id=run_id,
            plan_id=plan.plan_id,
            verification_invoked=resolution.get("verification_invoked"),
            verdict_state=resolution.get("verdict_state"),
            criteria_verdict=resolution.get("criteria_verdict"),
            failure_classification=resolution.get(
                "failure_classification"
            ),
        )
        if not resolution.get("verification_invoked"):
            return goal_verdict, goal_detail
        verified = resolution.get("criteria_verdict")
        reasons = "; ".join(
            str(r) for r in (resolution.get("verification_reasons") or [])
        )
        if verified == VERDICT_PASS:
            return (
                VERDICT_PASS,
                f"{goal_detail} — verdict seam: process-terminal "
                f"ending resolved by the verification pass over "
                f"the shipped tree ({reasons})",
            )
        if verified == VERDICT_FAIL:
            return (
                VERDICT_FAIL,
                f"{goal_detail} — verdict seam: verification pass "
                f"over the shipped tree failed ({reasons})",
            )
        if verified == VERDICT_PARTIAL:
            return (
                VERDICT_PARTIAL,
                f"{goal_detail} — verdict seam: verification pass "
                f"over the shipped tree was partial ({reasons})",
            )
        return (
            goal_verdict,
            f"{goal_detail} — verdict seam: verification pass over "
            f"the shipped tree produced no verdict yet ({reasons})",
        )

    # ── Summary ──────────────────────────────────────────────────────────

    def _write_summary(
        self,
        run_id: str,
        plan: ExecutionPlan,
        contract: GoalContract,
        measurements: list[dict[str, Any]],
        goal_verdict: str,
        goal_detail: str,
        started_at: str,
        elapsed_s: float,
        *,
        plan_versions: int,
        attempts: list[dict[str, Any]],
        decision_history: list[dict[str, Any]],
        escalation: str | None,
        shipping: dict[str, Any] | None = None,
        terminal_status: str | None = None,
        operator_message: str | None = None,
    ) -> Path:
        lines = [
            f"# Run {run_id}",
            "",
            f"- Started: {started_at}",
            f"- Elapsed: {elapsed_s:.1f}s",
            f"- Goal: {contract.objective}",
            f"- Risk class: {contract.risk_class.value}",
            f"- Plan: {plan.plan_id} (status {plan.status.value}, "
            f"{plan_versions} version(s))",
            f"- Goal verdict: **{goal_verdict}** — {goal_detail}",
            *([f"- Terminal status: **{terminal_status}**"] if terminal_status is not None else []),
            "",
            "## Attempts",
            "",
        ]
        for attempt in attempts:
            lines.append(
                f"- v{attempt['version']}: {attempt['status']} "
                f"(failed: {attempt['failed'] or 'none'}, "
                f"verdicts: {attempt['verdicts']})"
            )
        if shipping is not None:
            # Campaign build #18: the shipping record — which
            # version's tree the run shipped, every version's rank
            # facts, and (when the shipped version is not the
            # final one) the checks the final version lost.
            lines += ["", "## Shipped version", ""]
            lines.append(
                f"- Shipped: v{shipping['shipped_version']} "
                f"(final version: v{shipping['final_version']})"
            )
            for outcome in shipping.get("versions", []):
                lines.append(
                    f"- v{outcome['version']}: probes green "
                    f"{outcome['probe_green']}/{outcome['probe_total']}, "
                    f"failed nodes {outcome['failed_nodes']}, "
                    f"failed criteria {outcome['failed_criteria']}"
                )
            if shipping["shipped_version"] != shipping["final_version"]:
                if shipping.get("restored"):
                    lines.append(
                        "- The final version's tree was NOT shipped: "
                        f"v{shipping['shipped_version']}'s tree was "
                        "restored from its snapshot."
                    )
                for fact in shipping.get("lost_checks", []):
                    lines.append(
                        f"- Lost in the final version: {fact['label']} "
                        f"(green in v{fact['green_in_version']}, failing "
                        f"in v{fact['current_version']})"
                    )
        lines += ["", "## Judge decisions", ""]
        for entry in decision_history:
            lines.append(
                f"- v{entry['version']}: {entry['decision']} — {entry['reason']}"
            )
        if escalation:
            lines += ["", f"Escalation: {escalation}", ""]
        sub_records = substitutions_from_metadata(plan.metadata)
        if sub_records:
            # BACKLOG #167 step 4: the run's stand-ins on the
            # summary's own account — what each replaced, its
            # status, and (while active) the functional limits the
            # record declares. The operator message (step 5)
            # renders from the branch record; this is the same
            # facts in the run's summary.
            lines += ["", "## Substitutions", ""]
            for record in sub_records:
                lines.append(
                    f"- `{record.get('node_id')}` stands in for "
                    f"`{record.get('blocked_node_id')}` "
                    f"({record.get('status', 'active')}): "
                    f"{record.get('substitute')}"
                )
                if record.get("status", "active") == "active":
                    for limit in record.get("functional_limits") or []:
                        lines.append(f"  - limit: {limit}")
        if operator_message:
            # BACKLOG #167 step 5: the operator message,
            # rendered from the persisted branch record — the
            # same text operator_message.md carries and the
            # RunResult returns, embedded so the summary tells
            # the whole story in one file.
            lines += ["", "## Operator message", "", operator_message]
        lines += ["", "## Nodes (final version)", ""]
        by_id = {m.get("node_id"): m for m in measurements}
        for node in plan.nodes:
            measurement = by_id.get(node.id, node.measurement or {})
            verdict = measurement.get("verdict", "—")
            lines.append(
                f"- `{node.id}` {node.objective} — {node.status.value} "
                f"(verdict {verdict})"
            )
            for result in measurement.get("results", []):
                mark = "✓" if result.get("passed") else (
                    "?" if not result.get("measured") else "✗"
                )
                lines.append(f"  - {mark} {result.get('detail')}")
        lines += ["", "## Measurements", ""]
        for measurement in measurements:
            lines.append(
                f"- `{measurement.get('node_id')}` (v{measurement.get('plan_version', 1)}): "
                f"{measurement.get('verdict')} "
                f"(exit {measurement.get('exit_code')}, "
                f"{measurement.get('duration_s')}s)"
            )
        lines.append("")
        return self._run_store.write_summary(run_id, "\n".join(lines))

    def _replan_with_rebrief(
        self,
        replan: Any,
        brief: dict[str, Any],
        judge: Any,
        *,
        run_id: str,
        plan_id: str,
        version: int,
        progressed: bool,
    ) -> tuple[list[Any] | None, str | None]:
        """Call the whole-task re-planner, re-briefing on failure.

        BACKLOG #154 (thread 2 of the #153 diagnosis): at f4b8b61 a
        re-planner failure escalated once and broke the loop while
        the judge's re-plan budget still held unspent units -- run
        2's 22/22 re-plan died judge-inconclusive with
        replans_used=1 of max_replans=3. While budget remains, a
        failed call now spends one further judge re-plan unit, the
        failure rides back into the brief as
        ``replan_failure_feedback`` (the re-brief), and the call is
        retried. When the budget is genuinely exhausted the
        terminal semantics are exactly the pre-#154 ones: the
        caller escalates with "re-planner failed: {exc}" and
        breaks. Returns (new_nodes, None) on success or
        (None, escalation) on terminal failure.
        """
        # BACKLOG #167 (per-branch decide): a brief stamped with a
        # branch id spends its re-brief units from THAT branch's
        # ledger — the terminal test and the charge are the
        # branch's, so one branch's failing re-planner cannot spend
        # a sibling's budget. An unstamped brief keeps the pre-#167
        # run-wide accounting exactly.
        branch_key = brief.get("branch_id")
        while True:
            try:
                return replan(brief), None
            except Exception as exc:  # noqa: BLE001 - re-planner failure escalates
                # BACKLOG #124C: a terminal re-plan rejection must
                # land in planner_attempts.jsonl.
                try:
                    _record_planner_attempt(phase="replan_skeleton", attempt=0, outcome="rejected", response_text="", errors=[f"terminal re-plan failure: {exc}"])
                except Exception:  # noqa: BLE001 -- observability never fails a run
                    pass
                # Delta pass-2 build (2026-12-19) slice 2: a terminal
                # re-plan failure's delta_recovery accounting (set as
                # an exception attribute by attach_delta_accounting)
                # is serialized to the audit log here, the one
                # consumer that sees every terminal re-plan failure.
                _delta_recovery = getattr(exc, "delta_recovery", None)
                if isinstance(_delta_recovery, dict):
                    self._log(
                        "loop.replan.delta_recovery",
                        run_id=run_id,
                        plan_id=plan_id,
                        version=version,
                        delta_recovery=_delta_recovery,
                    )
                if _replan_repetition_failure(exc):
                    # QUEUE #178: degeneration concludes this
                    # re-plan; no re-brief unit is spent re-asking
                    # the identical prompt (see the helper above).
                    return None, f"re-planner failed: {exc}"
                if _is_localized_blocked(exc):
                    # Run-scoped blocked (2026-12-18): the ledger
                    # has closed this route for the run; no re-brief
                    # unit is spent and no further planning call is
                    # made for this branch. The "blocked:" prefix
                    # lets the caller close the branch with the
                    # blocked classification (see
                    # _replan_failure_class).
                    return None, f"blocked: re-planner failed: {exc}"
                if branch_key is not None:
                    if (
                        judge.replans_by_branch.get(branch_key, 0)
                        >= judge.budget.max_replans
                    ):
                        return None, f"re-planner failed: {exc}"
                    if judge.replans_used >= getattr(
                        judge, "run_wide_replan_cap", judge.budget.max_replans
                    ):
                        # QUEUE W W2: the run-wide cap binds the
                        # re-brief too — a sibling's spend ends this
                        # branch's re-asks; no further model call is
                        # bought with a spent run-wide budget.
                        return None, f"re-planner failed: {exc}"
                    judge.charge_branch_replan(branch_key)
                    judge.progress.note_branch_replan(branch_key, progressed)
                elif judge.replans_used >= getattr(
                    judge, "run_wide_replan_cap", judge.budget.max_replans
                ):
                    return None, f"re-planner failed: {exc}"
                else:
                    judge.replans_used += 1
                judge.progress.note_replan(progressed)
                brief["replan_failure_feedback"] = (
                    f"the previous re-plan attempt in this run failed: {exc}; "
                    "answer the brief again, taking that failure as feedback"
                )
                self._log(
                    "loop.replan.rebrief",
                    run_id=run_id,
                    plan_id=plan_id,
                    version=version,
                    replans_used=judge.replans_used,
                    max_replans=judge.budget.max_replans,
                    failure=str(exc),
                )

    def _log(self, event: str, **fields: Any) -> None:
        if self._audit_logger is not None:
            self._audit_logger.log(event, **fields)

    def _log_decline_records(
        self,
        records: list[dict[str, Any]],
        run_id: str,
        plan_id: str,
        version: int,
        seen: int,
    ) -> int:
        """Audit-log the decline records appended since ``seen``.

        Campaign build #2: one event per record, named for its
        seam (loop.replan.local_repair_declined /
        loop.replan.scoped_edit_repair_declined) and carrying the
        reason code + detail the seam recorded. Returns the new
        high-water mark, so each record is logged exactly once
        across the two seam attempts of one re-plan decision.
        """
        for record in records[seen:]:
            event = (
                "loop.replan.local_repair_declined"
                if record.get("seam") == "local_repair"
                else "loop.replan.scoped_edit_repair_declined"
            )
            self._log(
                event,
                run_id=run_id,
                plan_id=plan_id,
                version=version,
                reason=record.get("reason", ""),
                detail=record.get("detail", ""),
            )
        return len(records)
