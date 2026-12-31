"""Verdict classification methods for the FreeTalon orchestrator Judge."""

from __future__ import annotations

from typing import Any

from ..branches import build_registry as _build_registry
from ..models import ExecutionPlan, PlanNode, PlanStatus
from .diagnostics import (
    _is_environment_failure,
    _is_timeout,
    _varied_timeout_retry_command,
)
from .types import (
    BranchDecision,
    BranchDecisionSet,
    Decision,
    JudgeDecision,
    ProgressTracker,
)


class _VerdictsMixin:
    """Run-level and per-branch verdict classification methods for Judge."""

    def _run_level_decision(
        self, plan: ExecutionPlan
    ) -> JudgeDecision | None:
        """The outcomes that stay run-level under per-branch decide
        (design §2: the per-branch ladder plus "the run-level checks
        that stay run-level: wall clock, and the plan-COMPLETED
        case" — and, as landed, a missing capability and a repeated
        UNMEASURABLE, which are verdicts on the plan as specified,
        not on one branch's work). Returns the decision when one of
        them governs this pass, else None: the pass's failures are
        branch business. The constructions are decide()'s own head,
        shared verbatim so the two entry points cannot drift."""
        if plan.status == PlanStatus.COMPLETED:
            return JudgeDecision(Decision.CONTINUE, "all nodes succeeded")

        needs_tool = [n for n in plan.nodes if n.status == PlanStatus.NEEDS_TOOL]
        if needs_tool:
            return JudgeDecision(
                Decision.ESCALATE,
                "missing capability: "
                + ", ".join(n.assigned_claw or n.id for n in needs_tool),
                failure_class="missing_tool",
            )
        if self.wall_clock_exceeded():
            return JudgeDecision(
                Decision.ESCALATE,
                f"wall-clock budget spent ({self.budget.max_wall_clock_s}s)",
                failure_class="wall_clock",
            )

        failed = [n for n in plan.nodes if n.status == PlanStatus.FAILED]
        if not failed:
            # BACKLOG #167: a plan whose only unfinished business is a
            # parked branch (a node waiting on external input, its
            # dependents WAITING) is not an escalation and spends no
            # budget. The walk stops at the parked node; every other
            # branch has already run. Report per-branch and continue.
            parked = [n for n in plan.nodes if n.status == PlanStatus.PARKED]
            if parked:
                return JudgeDecision(
                    Decision.CONTINUE,
                    "branch parked on external input: "
                    + "; ".join(
                        f"{n.id}: {n.park_reason or 'waiting on external input'}"
                        for n in parked
                    ),
                )
            # Plan is not COMPLETED but nothing failed (e.g. cancelled).
            return JudgeDecision(
                Decision.ESCALATE,
                f"plan ended in state {plan.status.value}",
                failure_class="plan_state",
            )

        # Repeated UNMEASURABLE is an escalation, not a re-plan: the plan
        # is underspecified and re-planning the same way will not fix it.
        for node in failed:
            if self.unmeasurable_streak.get(node.id, 0) >= 2:
                return JudgeDecision(
                    Decision.ESCALATE,
                    f"node {node.id!r} unmeasurable twice in a row; "
                    "the plan is underspecified",
                    failure_class="unmeasurable",
                )
        return None

    def decide(
        self, plan: ExecutionPlan, measurements: list[dict[str, Any]]
    ) -> JudgeDecision:
        """Decide the next step from a finished executor pass."""
        run_level = self._run_level_decision(plan)
        if run_level is not None:
            return run_level
        if plan.status == PlanStatus.COMPLETED:
            return JudgeDecision(Decision.CONTINUE, "all nodes succeeded")

        needs_tool = [n for n in plan.nodes if n.status == PlanStatus.NEEDS_TOOL]
        if needs_tool:
            return JudgeDecision(
                Decision.ESCALATE,
                "missing capability: "
                + ", ".join(n.assigned_claw or n.id for n in needs_tool),
                failure_class="missing_tool",
            )
        if self.wall_clock_exceeded():
            return JudgeDecision(
                Decision.ESCALATE,
                f"wall-clock budget spent ({self.budget.max_wall_clock_s}s)",
                failure_class="wall_clock",
            )

        failed = [n for n in plan.nodes if n.status == PlanStatus.FAILED]
        if not failed:
            # BACKLOG #167: a plan whose only unfinished business is a
            # parked branch (a node waiting on external input, its
            # dependents WAITING) is not an escalation and spends no
            # budget. The walk stops at the parked node; every other
            # branch has already run. Report per-branch and continue.
            parked = [n for n in plan.nodes if n.status == PlanStatus.PARKED]
            if parked:
                return JudgeDecision(
                    Decision.CONTINUE,
                    "branch parked on external input: "
                    + "; ".join(
                        f"{n.id}: {n.park_reason or 'waiting on external input'}"
                        for n in parked
                    ),
                )
            # Plan is not COMPLETED but nothing failed (e.g. cancelled).
            return JudgeDecision(
                Decision.ESCALATE,
                f"plan ended in state {plan.status.value}",
                failure_class="plan_state",
            )

        # Repeated UNMEASURABLE is an escalation, not a re-plan: the plan
        # is underspecified and re-planning the same way will not fix it.
        for node in failed:
            if self.unmeasurable_streak.get(node.id, 0) >= 2:
                return JudgeDecision(
                    Decision.ESCALATE,
                    f"node {node.id!r} unmeasurable twice in a row; "
                    "the plan is underspecified",
                    failure_class="unmeasurable",
                )

        # Transient failures only: retry the timed-out nodes, unchanged.
        timeout_nodes = [n for n in failed if _is_timeout(n)]
        # Environment failures (build #21): the node's command never
        # started — its interpreter/binary does not exist here. That
        # is not evidence about the work and re-planning cannot fix
        # it (the planner's commands are grounded deterministically),
        # so such nodes are not informative either; a pass whose only
        # failures are environmental escalates as an environment
        # failure instead of spending the re-plan budget.
        environment_nodes = [n for n in failed if _is_environment_failure(n)]
        informative = [
            n
            for n in failed
            if n not in timeout_nodes and n not in environment_nodes
        ]
        if environment_nodes and not informative and not timeout_nodes:
            return JudgeDecision(
                Decision.ESCALATE,
                "environment failure: "
                + "; ".join(
                    f"{n.id}: {n.error or 'command could not start'}"
                    for n in environment_nodes
                )
                + " — the command's interpreter/binary does not exist "
                "in this environment (exit 127); re-planning cannot fix it",
                failure_class="environment",
            )
        if timeout_nodes and not informative:
            retryable = [
                n
                for n in timeout_nodes
                if self.retries_by_node.get(n.id, 0) < n.max_retries
                and self.attempts_by_hypothesis.get(n.hypothesis or n.id, 0)
                < self.budget.max_attempts_per_hypothesis
            ]
            if retryable:
                # BACKLOG #160 (F5): a retry never replays a
                # timed-out verify command byte-identically —
                # against a deterministic hang that spends the
                # whole retry budget on one outcome (run 1 at
                # 5d2ec08: 3 x 300.0s). Each retryable node gets
                # the varied invocation for its retry number when
                # one can be derived (see
                # _varied_timeout_retry_command); the loop applies
                # the overrides as it resets the nodes.
                overrides: dict[str, str] = {}
                for node in retryable:
                    self.retries_by_node[node.id] = (
                        self.retries_by_node.get(node.id, 0) + 1
                    )
                    varied = _varied_timeout_retry_command(
                        node, self.retries_by_node[node.id]
                    )
                    if varied:
                        overrides[node.id] = varied
                return JudgeDecision(
                    Decision.RETRY,
                    "transient timeout; retries remain",
                    retry_node_ids=[n.id for n in retryable],
                    retry_command_overrides=overrides,
                )
            return JudgeDecision(
                Decision.ESCALATE,
                "timed-out nodes exhausted their retries",
                failure_class="timeout_retries_exhausted",
            )

        # Informative failure: re-plan if budget and progress allow.
        if self.replans_used >= self.run_wide_replan_cap:
            return JudgeDecision(
                Decision.ESCALATE,
                f"re-plan budget spent ({self.run_wide_replan_cap} re-plans)",
                failure_class="replan_budget_spent",
            )
        if self.progress.stalled():
            return JudgeDecision(
                Decision.ESCALATE,
                "no criterion has newly passed across "
                f"{ProgressTracker.STALL_LIMIT} re-plans; stalled",
                failure_class="stalled",
            )
        return JudgeDecision(
            Decision.REPLAN,
            "informative failure: "
            + "; ".join(f"{n.id}: {n.error or 'failed'}" for n in failed),
        )

    def decide_branches(
        self,
        plan: ExecutionPlan,
        measurements: list[dict[str, Any]],
        key_fn: Any = None,
    ) -> BranchDecisionSet:
        """Decide the next step per branch (BACKLOG #167, design §2).

        The run-level outcomes are checked first and returned as
        ``run_decision`` (see _run_level_decision). Otherwise the
        pass's FAILED nodes are grouped by branch — ``key_fn`` maps
        a node to its branch key (the loop passes the run's
        effective key: responds_to grouping, then the version's
        provenance branch, then the plan registry's root key; with
        no key_fn the registry key is used) — and each branch gets
        decide()'s own ladder scoped to its failures: its timeouts
        retry within the branch, its environment failures close it
        without a charge, and its informative failures re-plan
        against ITS OWN budget (``replans_by_branch``) and stall
        counter, closing FAILED with cause ``replan_budget_spent``
        or ``stalled`` when either is spent — scoped to itself, so
        a sibling branch's budget and verdict are untouched.
        """
        run_level = self._run_level_decision(plan)
        if run_level is not None:
            return BranchDecisionSet(run_decision=run_level, branches=[])
        failed = [n for n in plan.nodes if n.status == PlanStatus.FAILED]
        registry = _build_registry(plan)
        key_of = key_fn or (lambda node: registry.branch_key(node.id))
        groups: dict[str, list[PlanNode]] = {}
        order: list[str] = []
        for node in failed:
            key = key_of(node)
            if key not in groups:
                groups[key] = []
                order.append(key)
            groups[key].append(node)
        # QUEUE W W2: REPLANs granted earlier in THIS pass count
        # against the run-wide cap for the branches decided after
        # them — charges land in the loop after the whole set is
        # decided, so the judge accounts its own grants here or a
        # single pass could mint a full per-branch budget per
        # branch in one decision point.
        branches: list[BranchDecision] = []
        granted = 0
        for key in order:
            branch_decision = self._decide_branch(
                key, groups[key], granted_replans=granted
            )
            if branch_decision.decision.decision == Decision.REPLAN:
                granted += 1
            branches.append(branch_decision)
        return BranchDecisionSet(run_decision=None, branches=branches)

    def _decide_branch(
        self,
        branch_key: str,
        failed: list[PlanNode],
        granted_replans: int = 0,
    ) -> BranchDecision:
        """decide()'s ladder, scoped to one branch's failed nodes.

        The classifications and reason strings are decide()'s own;
        what changes is the scope: retries are this branch's nodes,
        the budget read is this branch's ledger, the stall read is
        this branch's counter, and an ESCALATE here closes this
        branch — the loop, not the judge, decides what the run does
        with the branches that remain.
        """
        failed_ids = [n.id for n in failed]
        # Transient failures only: retry the timed-out nodes, unchanged.
        timeout_nodes = [n for n in failed if _is_timeout(n)]
        # Environment failures (build #21): the node's command never
        # started — its interpreter/binary does not exist here. That
        # is not evidence about the work and re-planning cannot fix
        # it, so such nodes are not informative either; a branch whose
        # only failures are environmental closes as an environment
        # failure instead of spending its re-plan budget.
        environment_nodes = [n for n in failed if _is_environment_failure(n)]
        informative = [
            n
            for n in failed
            if n not in timeout_nodes and n not in environment_nodes
        ]
        if environment_nodes and not informative and not timeout_nodes:
            return BranchDecision(
                branch_key,
                JudgeDecision(
                    Decision.ESCALATE,
                    "environment failure: "
                    + "; ".join(
                        f"{n.id}: {n.error or 'command could not start'}"
                        for n in environment_nodes
                    )
                    + " — the command's interpreter/binary does not exist "
                    "in this environment (exit 127); re-planning cannot fix it",
                    failure_class="environment",
                ),
                failed_ids,
            )
        if timeout_nodes and not informative:
            retryable = [
                n
                for n in timeout_nodes
                if self.retries_by_node.get(n.id, 0) < n.max_retries
                and self.attempts_by_hypothesis.get(n.hypothesis or n.id, 0)
                < self.budget.max_attempts_per_hypothesis
            ]
            if retryable:
                # BACKLOG #160 (F5): a retry never replays a
                # timed-out verify command byte-identically (see
                # decide()). Each retryable node gets the varied
                # invocation for its retry number when one can be
                # derived; the loop applies the overrides as it
                # resets the nodes.
                overrides: dict[str, str] = {}
                for node in retryable:
                    self.retries_by_node[node.id] = (
                        self.retries_by_node.get(node.id, 0) + 1
                    )
                    varied = _varied_timeout_retry_command(
                        node, self.retries_by_node[node.id]
                    )
                    if varied:
                        overrides[node.id] = varied
                return BranchDecision(
                    branch_key,
                    JudgeDecision(
                        Decision.RETRY,
                        "transient timeout; retries remain",
                        retry_node_ids=[n.id for n in retryable],
                        retry_command_overrides=overrides,
                    ),
                    failed_ids,
                )
            return BranchDecision(
                branch_key,
                JudgeDecision(
                    Decision.ESCALATE,
                    "timed-out nodes exhausted their retries",
                    failure_class="timeout_retries_exhausted",
                ),
                failed_ids,
            )

        # Informative failure: re-plan if the BRANCH's budget and
        # the BRANCH's progress allow (design §2: max_replans reads
        # as re-plans per branch).
        if self.replans_by_branch.get(branch_key, 0) >= self.budget.max_replans:
            return BranchDecision(
                branch_key,
                JudgeDecision(
                    Decision.ESCALATE,
                    f"re-plan budget spent ({self.budget.max_replans} re-plans)",
                    failure_class="replan_budget_spent",
                ),
                failed_ids,
            )
        # QUEUE W W2 (2026-12-29): the run-wide cap. This branch's
        # own ledger may hold units while the RUN's total is spent
        # — by siblings in earlier passes, or by REPLANs already
        # granted in this pass (granted_replans). Exhaustion is the
        # same named outcome as a per-branch spend, decided here
        # deterministically with no model call: the branch closes
        # replan_budget_spent, and the c9ae8b7 verdict layer reads
        # the closure exactly as it reads a per-branch spend.
        if self.replans_used + granted_replans >= self.run_wide_replan_cap:
            return BranchDecision(
                branch_key,
                JudgeDecision(
                    Decision.ESCALATE,
                    "run-wide re-plan budget spent "
                    f"({self.run_wide_replan_cap} re-plans across the run)",
                    failure_class="replan_budget_spent",
                ),
                failed_ids,
            )
        if self.progress.branch_stalled(branch_key):
            return BranchDecision(
                branch_key,
                JudgeDecision(
                    Decision.ESCALATE,
                    "no criterion has newly passed across "
                    f"{ProgressTracker.STALL_LIMIT} re-plans; stalled",
                    failure_class="stalled",
                ),
                failed_ids,
            )
        return BranchDecision(
            branch_key,
            JudgeDecision(
                Decision.REPLAN,
                "informative failure: "
                + "; ".join(f"{n.id}: {n.error or 'failed'}" for n in failed),
            ),
            failed_ids,
        )
