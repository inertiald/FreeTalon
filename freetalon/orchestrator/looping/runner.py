"""Core LoopRunner orchestrator class."""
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
from .helpers import (
    _replan_repetition_failure,
    _is_localized_blocked,
    _replan_failure_class,
    _blocked_closure_applies,
    _version_rank_key,
    _node_is_behavioural,
    _node_behaviourally_passed,
    _best_version_outcome,
    _clause_state_records,
    _shipped_override_gap,
    _repair_noop_record,
)
from .evaluation import _EvaluationMixin
from .experiments import _ExperimentsMixin
from .gates import _GatesMixin
from .persistence import _PersistenceMixin, _resume_bundle
from .repair import _RepairMixin
from .resume import _ResumeMixin

import sys as _sys


def _loop_attr(name: str) -> Any:
    """Resolve mock-patched symbols via freetalon.orchestrator.loop."""
    mod = _sys.modules.get("freetalon.orchestrator.loop")
    if mod is not None and hasattr(mod, name):
        return getattr(mod, name)
    return globals()[name]


class LoopRunner(
    _PersistenceMixin,
    _ResumeMixin,
    _GatesMixin,
    _ExperimentsMixin,
    _RepairMixin,
    _EvaluationMixin,
):
    """Drives a goal contract through plan -> run -> measure -> judge."""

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
            replan = replan_fn or (lambda b: _loop_attr("replan_from_brief")(b))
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
                new_nodes = _loop_attr("try_local_repair")(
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
