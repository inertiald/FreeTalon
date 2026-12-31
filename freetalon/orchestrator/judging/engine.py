"""Core Judge class: budget tracking, state snapshots, and composed verdict/brief/gate mixins."""

from __future__ import annotations

import time
from typing import Any

from ..branches import branch_verdicts as _branch_verdicts
from ..branches import build_registry as _build_registry
from ..models import ExecutionPlan, PlanNode, PlanStatus, RunBudget
from .delta_gate import _DeltaGateMixin
from .diagnostics import _is_unmeasurable
from .replan_brief import _ReplanBriefMixin
from .types import ProgressTracker
from .verdicts import _VerdictsMixin


class Judge(_VerdictsMixin, _ReplanBriefMixin, _DeltaGateMixin):
    """Stateful per-run judge: budget accounting, decisions, re-plan briefs."""

    def __init__(self, budget: RunBudget) -> None:
        self.budget = budget
        self.started = time.monotonic()
        self.replans_used = 0
        # BACKLOG #167: per-branch re-plan accounting. The run-global
        # counter above is kept for compatibility, but charges are
        # recorded per branch (root-ancestor key, see branches.py);
        # a parked branch is never charged — parking waits on
        # external input and is not evidence about the work.
        self.replans_by_branch: dict[str, int] = {}
        self.attempts_by_hypothesis: dict[str, int] = {}
        self.retries_by_node: dict[str, int] = {}
        self.unmeasurable_streak: dict[str, int] = {}
        self.progress = ProgressTracker()
        # Diagnostic fingerprints of the briefs this judge has already
        # issued in this run, keyed by fingerprint with the plan
        # version first briefed — a later brief whose failed node
        # reproduces one names the repeat (see build_replan_brief).
        self._briefed_diagnostics: dict[str, int] = {}
        # Re-plan anchoring state (2026-11-23): the failing-test set
        # of the previous brief this judge issued and the plan
        # version that set was first briefed at, plus the run's
        # write history — each declared target's last-writing plan
        # version, and every target ever declared — from which the
        # brief's stagnation record and file lists are computed.
        self._previous_failing_tests: frozenset[str] | None = None
        self._failing_tests_since: int | None = None
        # BACKLOG #151 Fix C: the previous brief's per-failing-test
        # definition hashes (see _failing_test_definition_hashes),
        # the comparison base for the stagnation record's
        # definitions_identical verdict, and the stagnation
        # episodes (failing set + unchanged-since version) that
        # have already spent their one feedback retry.
        self._previous_failing_definitions: dict[str, str] = {}
        self._stagnation_feedback_episodes: set[
            tuple[frozenset[str], Any]
        ] = set()
        self._file_last_written: dict[str, int] = {}
        self._declared_targets: set[str] = set()
        # BACKLOG #164 (A-1): repair no-op records, in the order
        # the loop noted them (one per no-op candidate version).
        self._repair_noops: list[dict[str, Any]] = []
        # Historical warnings from the cross-run substance check in
        # validate_delta_plan: signature matches the check cleared
        # to proceed. The loop drains this list into the accepted
        # delta plan's metadata — a cleared repeat is recorded,
        # never silent (see assess_approach_repeat).
        self.repeat_warnings: list[str] = []
        # Check-state history (campaign build #18): every check
        # this judge has recorded, keyed by check identity with a
        # per-version ok map, plus the label and newest detail of
        # its most recent record — the raw material of the brief's
        # regression facts (see _regression_fields). Fed by
        # build_replan_brief from the measurements and probe
        # results of the version being briefed; a version recorded
        # twice (a retry re-executes it before the re-plan) keeps
        # its newest states.
        self._check_history: dict[str, dict[int, bool]] = {}
        self._check_labels: dict[str, str] = {}
        self._check_details: dict[str, str] = {}
        # Clause implement-facts history (clearance-v2 smoke
        # diagnosis, 2026-12-20): per clause, the implement_nodes /
        # implement_passed from the most recent briefed version that
        # declared implementation nodes for that clause. A verify-only
        # version carries no implementation evidence, so _clause_fields
        # carries these forward instead of resetting them to
        # false/[] (run 56 v004 shape). Updated only from versions
        # that declare implementation nodes for the clause.
        # Landed-facts persistence (2026-12-21, run 64): the carry
        # is per-clause — a version that re-declares other clauses
        # but not this one likewise carries this clause's history
        # forward; only a version whose own implement node for the
        # clause stamps new facts (a FAIL revokes the landing).
        self._clause_implement_history: dict[str, dict[str, Any]] = {}

    # ── Bookkeeping ──────────────────────────────────────────────────────

    def record_pass(self, ran_nodes: list[PlanNode]) -> None:
        """Record one executor pass: count attempts per hypothesis."""
        for node in ran_nodes:
            key = node.hypothesis or node.id
            self.attempts_by_hypothesis[key] = self.attempts_by_hypothesis.get(key, 0) + 1
            if _is_unmeasurable(node):
                self.unmeasurable_streak[node.id] = self.unmeasurable_streak.get(node.id, 0) + 1
            else:
                self.unmeasurable_streak[node.id] = 0

    def wall_clock_exceeded(self) -> bool:
        return (time.monotonic() - self.started) > self.budget.max_wall_clock_s

    def charge_replan(self, plan: ExecutionPlan) -> None:
        """Charge one re-plan: the global counter plus one unit to
        each branch that carries a FAILED node in this plan. Parked
        and waiting branches are never charged (BACKLOG #167)."""
        self.replans_used += 1
        registry = _build_registry(plan)
        charged: set[str] = set()
        for node in plan.nodes:
            if node.status == PlanStatus.FAILED:
                charged.add(registry.branch_key(node.id))
        for key in sorted(charged):
            self.replans_by_branch[key] = self.replans_by_branch.get(key, 0) + 1

    def charge_branch_replan(self, branch_key: str) -> None:
        """Charge one re-plan to exactly one branch (BACKLOG #167,
        per-branch decide): the global counter keeps counting every
        re-plan the run produces, and the branch's own ledger takes
        the unit. The loop calls this when a branch's re-plan is
        actually produced — one branch per plan version — so a
        sibling branch's budget is never spent by this branch's
        failures."""
        self.replans_used += 1
        self.replans_by_branch[branch_key] = (
            self.replans_by_branch.get(branch_key, 0) + 1
        )

    @property
    def run_wide_replan_cap(self) -> int:
        """The run-wide re-plan cap (QUEUE W W2, 2026-12-29): the
        total re-plans this run may spend across ALL branches.

        The verdict-layer follow-up named at the c9ae8b7 landing
        (verdict-layer-fix-2026-12-27.md): under the #167 reading
        max_replans is a per-branch budget, so the run's total
        multiplied by branch count — three branches burned 9
        re-plans against a cap of 3 in h3-t1 draw 1. The cap is
        shared and non-resetting (the shared repair-budget shape
        the verdict-layer design took from Aider/SWE-agent):
        every charge, from any branch, draws the one run-wide
        counter ``replans_used``. Reads as the budget's
        ``max_replans_run_wide`` when set, else ``max_replans``
        itself — that field's documented per-run meaning."""
        if self.budget.max_replans_run_wide is not None:
            return self.budget.max_replans_run_wide
        return self.budget.max_replans

    def run_wide_remaining(self) -> int:
        """Re-plans the whole run still holds under the run-wide cap."""
        return max(self.run_wide_replan_cap - self.replans_used, 0)

    def branch_remaining(self, branch_key: str) -> int:
        """Re-plans one branch can still spend: its per-branch
        remaining (max_replans per branch, design §2) bounded by
        the run-wide remaining (QUEUE W W2) — a branch never
        holds more than the run itself holds."""
        return max(
            min(
                self.budget.max_replans
                - self.replans_by_branch.get(branch_key, 0),
                self.run_wide_remaining(),
            ),
            0,
        )

    def snapshot_state(self) -> dict[str, Any]:
        """The judge's full live state as a JSON-safe dict.

        BACKLOG #167 step 2: the loop persists this into
        run_state.json at every decision point, park, and finish, so
        a later resume can reconcile from the file alone. Sets and
        frozensets become sorted lists; the check history's integer
        version keys become strings. The wall clock is the one field
        that cannot persist as a raw value — a monotonic reading is
        meaningless in another process — so it is stored as the
        elapsed seconds against the budget, which is all a resumer
        needs to reconstruct the remaining budget.
        """
        return {
            "budget": self.budget.model_dump(mode="json"),
            "elapsed_s": time.monotonic() - self.started,
            "replans_used": self.replans_used,
            "replans_by_branch": dict(self.replans_by_branch),
            "attempts_by_hypothesis": dict(self.attempts_by_hypothesis),
            "retries_by_node": dict(self.retries_by_node),
            "unmeasurable_streak": self.unmeasurable_streak,
            "progress": {
                "passed_signatures": sorted(self.progress.passed_signatures),
                "stale_replans": self.progress.stale_replans,
                "passed_signatures_by_branch": {
                    key: sorted(signatures)
                    for key, signatures in sorted(
                        self.progress.passed_signatures_by_branch.items()
                    )
                },
                "stale_replans_by_branch": dict(
                    self.progress.stale_replans_by_branch
                ),
            },
            "briefed_diagnostics": sorted(self._briefed_diagnostics),
            "previous_failing_tests": (
                sorted(self._previous_failing_tests)
                if self._previous_failing_tests is not None
                else None
            ),
            "failing_tests_since": self._failing_tests_since,
            "previous_failing_definitions": dict(
                self._previous_failing_definitions
            ),
            "stagnation_feedback_episodes": [
                {
                    "failing_tests": sorted(failing),
                    "unchanged_since_version": since,
                }
                for failing, since in sorted(
                    self._stagnation_feedback_episodes,
                    key=lambda episode: (episode[1], sorted(episode[0])),
                )
            ],
            "file_last_written": dict(self._file_last_written),
            "declared_targets": sorted(self._declared_targets),
            "repair_noops": [dict(noop) for noop in self._repair_noops],
            "repeat_warnings": list(self.repeat_warnings),
            "check_history": {
                check: {
                    str(version): passed
                    for version, passed in sorted(versions.items())
                }
                for check, versions in sorted(self._check_history.items())
            },
            "check_labels": dict(self._check_labels),
            "check_details": dict(self._check_details),
            "clause_implement_history": {
                clause_id: {
                    "implement_nodes": list(fact.get("implement_nodes") or []),
                    "implement_passed": bool(fact.get("implement_passed")),
                }
                for clause_id, fact in sorted(
                    self._clause_implement_history.items()
                )
            },
        }

    @classmethod
    def from_snapshot(
        cls,
        budget: RunBudget,
        snapshot: dict[str, Any],
        *,
        current_version: int = 1,
    ) -> "Judge":
        """Rebuild a judge from a snapshot_state() dict.

        BACKLOG #167 step 3: resume restores the judge from
        run_state.json instead of starting a fresh one with a full
        budget (one of the two named defects of the old resume_run).
        The budget is the caller's — the contract handed to the
        resume — because contracts change between runs by a human
        act; every counter comes from the snapshot. The wall clock
        accumulates across segments: ``started`` is backdated by
        the persisted elapsed seconds, so wall_clock_exceeded
        compares the run's total against the budget, as the design
        specifies. One field restores conservatively:
        briefed_diagnostics persists as bare fingerprints (the
        snapshot keeps no first-briefed version), so each is
        restored as briefed at ``current_version`` — a later brief
        may cite the resume's version for a diagnostic first
        briefed earlier, never the reverse.
        """
        judge = cls(budget)
        if not snapshot:
            return judge
        judge.started = time.monotonic() - float(snapshot.get("elapsed_s") or 0.0)
        judge.replans_used = int(snapshot.get("replans_used") or 0)
        judge.replans_by_branch = {
            str(key): int(value)
            for key, value in (snapshot.get("replans_by_branch") or {}).items()
        }
        judge.attempts_by_hypothesis = {
            str(key): int(value)
            for key, value in (snapshot.get("attempts_by_hypothesis") or {}).items()
        }
        judge.retries_by_node = {
            str(key): int(value)
            for key, value in (snapshot.get("retries_by_node") or {}).items()
        }
        judge.unmeasurable_streak = {
            str(key): int(value)
            for key, value in (snapshot.get("unmeasurable_streak") or {}).items()
        }
        progress = snapshot.get("progress") or {}
        judge.progress.passed_signatures = set(
            progress.get("passed_signatures") or []
        )
        judge.progress.stale_replans = int(progress.get("stale_replans") or 0)
        # BACKLOG #167 (per-branch decide): the per-branch stall
        # state restores when the snapshot carries it; records
        # written before it existed restore empty — a resumed branch
        # then starts with a fresh stall count, never a spent one.
        judge.progress.passed_signatures_by_branch = {
            str(key): {str(sig) for sig in signatures or []}
            for key, signatures in (
                progress.get("passed_signatures_by_branch") or {}
            ).items()
        }
        judge.progress.stale_replans_by_branch = {
            str(key): int(value)
            for key, value in (
                progress.get("stale_replans_by_branch") or {}
            ).items()
        }
        judge._briefed_diagnostics = {
            str(fingerprint): int(current_version)
            for fingerprint in snapshot.get("briefed_diagnostics") or []
        }
        previous_failing = snapshot.get("previous_failing_tests")
        judge._previous_failing_tests = (
            frozenset(str(test) for test in previous_failing)
            if previous_failing is not None
            else None
        )
        judge._failing_tests_since = snapshot.get("failing_tests_since")
        judge._previous_failing_definitions = {
            str(key): str(value)
            for key, value in (
                snapshot.get("previous_failing_definitions") or {}
            ).items()
        }
        judge._stagnation_feedback_episodes = {
            (
                frozenset(
                    str(test) for test in episode.get("failing_tests") or []
                ),
                episode.get("unchanged_since_version"),
            )
            for episode in snapshot.get("stagnation_feedback_episodes") or []
        }
        judge._file_last_written = {
            str(key): int(value)
            for key, value in (snapshot.get("file_last_written") or {}).items()
        }
        judge._declared_targets = {
            str(target) for target in snapshot.get("declared_targets") or []
        }
        judge._repair_noops = [
            dict(noop) for noop in snapshot.get("repair_noops") or []
        ]
        judge.repeat_warnings = [
            str(warning) for warning in snapshot.get("repeat_warnings") or []
        ]
        judge._check_history = {
            str(check): {
                int(version): bool(ok) for version, ok in versions.items()
            }
            for check, versions in (snapshot.get("check_history") or {}).items()
        }
        judge._check_labels = {
            str(key): str(value)
            for key, value in (snapshot.get("check_labels") or {}).items()
        }
        judge._check_details = {
            str(key): str(value)
            for key, value in (snapshot.get("check_details") or {}).items()
        }
        judge._clause_implement_history = {
            str(clause_id): {
                "implement_nodes": [
                    str(node) for node in fact.get("implement_nodes") or []
                ],
                "implement_passed": bool(fact.get("implement_passed")),
            }
            for clause_id, fact in (
                snapshot.get("clause_implement_history") or {}
            ).items()
            if isinstance(fact, dict)
        }
        return judge

    def branch_verdicts(self, plan: ExecutionPlan) -> dict[str, dict]:
        """Per-branch verdicts for this plan (branches.branch_verdicts),
        each stamped with that branch's re-plan charge so far."""
        verdicts = _branch_verdicts(plan)
        for key, entry in verdicts.items():
            entry["replans_charged"] = self.replans_by_branch.get(key, 0)
        return verdicts

    def remaining_budget(self) -> dict[str, Any]:
        return {
            "replans": self.run_wide_remaining(),
            "wall_clock_s": max(
                self.budget.max_wall_clock_s - (time.monotonic() - self.started), 0.0
            ),
            "max_attempts_per_hypothesis": self.budget.max_attempts_per_hypothesis,
            "max_nodes": self.budget.max_nodes,
            "max_money": self.budget.max_money,
        }
