"""Core decision types and progress tracking for the Stage 5 judge."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class Decision(str, Enum):
    """The judge's four decisions."""

    CONTINUE = "continue"
    RETRY = "retry"
    REPLAN = "replan"
    ESCALATE = "escalate"


@dataclass
class JudgeDecision:
    """One judge decision, with the reason recorded for the audit trail."""

    decision: Decision
    reason: str
    retry_node_ids: list[str] = field(default_factory=list)
    # BACKLOG #160 (F5): per-node varied commands for a RETRY —
    # a timed-out verify node is never re-executed byte-identically
    # (see _varied_timeout_retry_command). The loop applies an
    # override when it resets the node; nodes absent from the map
    # retry exactly as before.
    retry_command_overrides: dict[str, str] = field(default_factory=dict)
    replan_brief: dict[str, Any] | None = None
    # Campaign build #6: the named failure class of an ESCALATE —
    # the cause the loop's escalation-to-re-plan conversion keys
    # on (see loop._CONVERTIBLE_FAILURE_CLASSES and the design
    # note in the build log). Empty for non-escalation decisions.
    failure_class: str = ""


@dataclass
class BranchDecision:
    """One branch's decision from a finished pass (BACKLOG #167,
    per-branch decide): the whole-plan ladder of ``Judge.decide``,
    scoped to the failures of a single branch, against that
    branch's own re-plan budget and stall counter."""

    branch_id: str
    decision: JudgeDecision
    failed_node_ids: list[str] = field(default_factory=list)


@dataclass
class BranchDecisionSet:
    """``Judge.decide_branches``' return: either one run-level
    decision (``run_decision`` set, ``branches`` empty) — the
    outcomes that stay run-level: a completed plan, a missing
    capability, the wall clock, a parked-only plan, an
    underspecified plan — or one decision per branch that carries
    failures in this pass."""

    run_decision: JudgeDecision | None = None
    branches: list[BranchDecision] = field(default_factory=list)


class ProgressTracker:
    """The progress rule: re-plans must earn new passing criteria.

    If no criterion anywhere has newly passed after a set number of
    re-plans, the run escalates instead of continuing — this bounds
    endless re-planning and budget burn with no progress.

    BACKLOG #167 (per-branch decide): the stall rule is also kept
    per branch — a branch stalls when its own re-plans stop
    producing newly passed criteria among its own nodes'
    measurements (measurements carry node ids, so attribution is
    mechanical). The run-wide set and counter above stay as they
    are: the record keeps them, and the whole-plan ``decide`` still
    reads them. A branch with no attributed measurements yet has
    never progressed, exactly like a fresh run-wide tracker.
    """

    STALL_LIMIT = 2

    def __init__(self) -> None:
        self.passed_signatures: set[str] = set()
        self.stale_replans = 0
        self.passed_signatures_by_branch: dict[str, set[str]] = {}
        self.stale_replans_by_branch: dict[str, int] = {}

    def observe(self, measurements: list[dict[str, Any]]) -> bool:
        """Record newly passing criteria. Returns True if any is new."""
        progressed = False
        for measurement in measurements:
            for result in measurement.get("results", []):
                if result.get("passed"):
                    sig = json.dumps(result.get("criterion"), sort_keys=True, default=str)
                    if sig not in self.passed_signatures:
                        self.passed_signatures.add(sig)
                        progressed = True
        return progressed

    def note_replan(self, progressed: bool) -> None:
        """Call after a re-plan: resets the stall count on progress."""
        self.stale_replans = 0 if progressed else self.stale_replans + 1

    def stalled(self) -> bool:
        return self.stale_replans >= self.STALL_LIMIT

    def observe_branch(
        self, branch_key: str, measurements: list[dict[str, Any]]
    ) -> bool:
        """Record one branch's newly passing criteria (its own
        nodes' measurements only). Returns True if any is new to
        that branch."""
        seen = self.passed_signatures_by_branch.setdefault(branch_key, set())
        progressed = False
        for measurement in measurements:
            for result in measurement.get("results", []):
                if result.get("passed"):
                    sig = json.dumps(
                        result.get("criterion"), sort_keys=True, default=str
                    )
                    if sig not in seen:
                        seen.add(sig)
                        progressed = True
        return progressed

    def note_branch_replan(self, branch_key: str, progressed: bool) -> None:
        """Call after a branch's re-plan is charged: resets that
        branch's stall count on progress, increments it otherwise."""
        self.stale_replans_by_branch[branch_key] = (
            0 if progressed else self.stale_replans_by_branch.get(branch_key, 0) + 1
        )

    def branch_stalled(self, branch_key: str) -> bool:
        return (
            self.stale_replans_by_branch.get(branch_key, 0) >= self.STALL_LIMIT
        )
