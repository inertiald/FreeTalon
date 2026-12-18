"""Localized recovery: bounded repair instead of whole-plan re-emission.

Consultation 2026-12-17 (Pat-requested; Gemini + GPT-6 Luna legs,
filed at stewbert/tracking/consult-recovery-loop-2026-12-17.md).
Both legs converge on the same shape for a system whose initial
plans validate but whose recovery never converges:

  * preserve the validated plan and completed nodes (locked);
  * feed the exact validator payload + observed state;
  * the model emits a minimal delta / single next action;
  * deterministic code applies the delta and revalidates;
  * a repeated rejection signature triggers a POLICY CHANGE
    (different route / rollback / blocked status), never the
    same repair again;
  * on oscillation, present BOTH conflicting constraints
    jointly, not one complaint at a time.

Where the pre-slice machinery stood (discovery 2026-12-18 at
91fa846): planner._call_llm_with_repair re-prompts on every
validator rejection with the rejection text and steering blocks,
and the model re-emits the ENTIRE plan envelope -- the docstring
states the rejected output itself is never carried ("never the
output itself"), so no node of a rejected candidate is locked or
carried forward as structure. The signature machinery
(_rejection_signature, the streak detector, _signature_oscillation,
the #184 P3 run-scoped history) DETECTS repeats and oscillation
and escalates with StuckRepairError, whose exit is another
whole-plan re-emission one level up (loop._replan_with_rebrief
re-briefs and re-invokes the same whole-task re-planner while
budget remains). Detection without a policy change: the same
repair route is asked again, harder, until the budget exhausts
(4744a7e batch: 0/6 completions, 92/102 checks).

This module is the deterministic half of the consultation shape:

  * ``RecoveryLedger`` -- the policy state machine over rejection
    signatures (the planner's own frozenset shape, (code, node,
    payload) triples). First sight of a signature -> localized
    repair. A repeat of a signature, or the completion of a
    period-2 A/B/A/B oscillation -> policy switch: the next
    repair presents BOTH conflicting signatures' constraints
    jointly and is restricted to a minimal delta over the locked
    prefix. A signature that returns after its policy switch ->
    blocked, a terminal structured exit; the same repair is
    never asked again.
  * ``partition_locked`` / ``apply_delta`` -- the locked-prefix
    split and the deterministic minimal-delta application over
    node dicts. A delta may replace frontier (rejected) nodes
    and add new nodes; unmentioned frontier nodes stand; a delta
    that mutates a locked node is refused whole, by canonical
    comparison (stagnation.normalize_delta), never partially
    applied. The caller revalidates the merged plan.
  * ``joint_constraint_block`` -- the prompt block that presents
    the conflicting constraints jointly at a policy switch.

Flag: FREETALON_LOCALIZED_RECOVERY_ENABLED (truthy), default
OFF -- the env style of the repair-stagnation and anchor-retry
switches. Flag off, nothing consults this module and behaviour
is exactly the pre-slice behaviour. The one wired call site is
planner._call_llm_with_repair's signature accounting (the repair
cycle every planning call -- initial, re-plan skeleton -- runs
through): with the flag on, the ledger observes the same counted
signatures the streak / oscillation detectors see; a policy
switch arms the joint-constraint block for the next repair
prompt in that call (replacing the oscillation raise for that
round -- the switch IS the productive exit), and a blocked
decision raises LocalizedRecoveryBlockedError instead of
spending another repair on a route already proven closed.
partition_locked / apply_delta are the apply half for delta
callers; no existing caller routes deltas through them yet (the
repair cycle still receives whole envelopes) -- that routing is
the follow-on slice, and this module's tests pin the shape.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any, Collection

from .intake import LLMResponseError
from .stagnation import normalize_delta

LOCALIZED_RECOVERY_ENABLED_ENV = "FREETALON_LOCALIZED_RECOVERY_ENABLED"

_TRUTHY = ("1", "true", "yes", "on")

#: Ledger actions. A repair episode moves localized_repair ->
#: policy_switch -> blocked per signature; it never moves back.
ACTION_LOCALIZED_REPAIR = "localized_repair"
ACTION_POLICY_SWITCH = "policy_switch"
ACTION_BLOCKED = "blocked"


def localized_recovery_enabled() -> bool:
    """Is localized recovery armed?

    FREETALON_LOCALIZED_RECOVERY_ENABLED (truthy) -- the env
    style of the critic, formatter, anchor-retry and repair-
    stagnation switches. Unset or non-truthy, the repair loops
    run exactly as before this plumbing existed.
    """
    return (
        os.environ.get(LOCALIZED_RECOVERY_ENABLED_ENV, "")
        .strip()
        .lower()
        in _TRUTHY
    )


def signature_codes(signature: Collection) -> tuple[str, ...]:
    """The rejection codes a signature carries, sorted, deduped."""
    return tuple(
        sorted({str(code) for code, _node, _payload in signature})
    )


def signature_key(signature: Collection) -> str:
    """A signature's canonical string form (stable across runs).

    Triples are stringified before sorting so a signature mixing
    None and str payloads still keys deterministically.
    """
    parts = sorted(
        (str(code), str(node), str(payload))
        for code, node, payload in signature
    )
    return ";".join(
        f"{code}|{node}|{payload}" for code, node, payload in parts
    )


@dataclass(frozen=True)
class RecoveryDecision:
    """One ledger verdict on one observed rejection signature."""

    action: str
    signature: frozenset
    joint: tuple = ()
    occurrence: int = 1
    reason: str = ""

    @property
    def joint_codes(self) -> tuple[str, ...]:
        """Every code the joint presentation must satisfy at once."""
        codes: set[str] = set()
        for signature in self.joint:
            codes.update(signature_codes(signature))
        return tuple(sorted(codes))


@dataclass
class RecoveryLedger:
    """Rejection-signature policy state for one recovery episode.

    ``observe`` is called once per counted rejection signature,
    in order. The ledger never forgets within its episode: a
    signature's occurrence count and switch state only grow.
    Since 2026-12-18 (slice 2) the planner carries ONE ledger
    per loop run on the run-scoped stagnation budget, so the
    episode is the run, not a single planning call; without a
    run budget the ledger is per planning call, as before.
    """

    history: list = field(default_factory=list)
    counts: dict = field(default_factory=dict)
    switched_signatures: set = field(default_factory=set)
    switched_pairs: set = field(default_factory=set)

    def _tail_oscillation(self) -> tuple | None:
        """The period-2 cycle at the tail of the history.

        The same shape planner._signature_oscillation detects
        (BACKLOG #160 F4): the last four signatures are A, B, A, B
        with A != B.
        """
        if len(self.history) < 4:
            return None
        first, second, third, fourth = self.history[-4:]
        if first == third and second == fourth and first != second:
            return first, second
        return None

    def observe(self, signature: Collection) -> RecoveryDecision:
        """Record one rejection signature; return the policy."""
        signature = frozenset(signature)
        self.history.append(signature)
        occurrence = self.counts.get(signature, 0) + 1
        self.counts[signature] = occurrence
        oscillation = self._tail_oscillation()
        if oscillation is not None:
            pair = frozenset(oscillation)
            if pair in self.switched_pairs:
                return RecoveryDecision(
                    ACTION_BLOCKED,
                    signature,
                    joint=oscillation,
                    occurrence=occurrence,
                    reason=(
                        "the A/B oscillation completed again after "
                        "its policy switch; the joint repair did "
                        "not break the cycle"
                    ),
                )
            self.switched_pairs.add(pair)
            self.switched_signatures.update(oscillation)
            return RecoveryDecision(
                ACTION_POLICY_SWITCH,
                signature,
                joint=oscillation,
                occurrence=occurrence,
                reason=(
                    "period-2 oscillation A/B/A/B: each attempt "
                    "fixes one rejection and regresses the other; "
                    "present both constraints jointly and repair "
                    "with a minimal delta only"
                ),
            )
        if signature in self.switched_signatures:
            return RecoveryDecision(
                ACTION_BLOCKED,
                signature,
                joint=(signature,),
                occurrence=occurrence,
                reason=(
                    "this rejection signature returned after its "
                    "policy switch; the same repair is not asked "
                    "again"
                ),
            )
        if occurrence >= 2:
            self.switched_signatures.add(signature)
            return RecoveryDecision(
                ACTION_POLICY_SWITCH,
                signature,
                joint=(signature,),
                occurrence=occurrence,
                reason=(
                    "the same rejection signature recurred; the "
                    "repair policy changes instead of repeating "
                    "the same repair"
                ),
            )
        return RecoveryDecision(
            ACTION_LOCALIZED_REPAIR,
            signature,
            joint=(signature,),
            occurrence=occurrence,
            reason="first sight of this rejection signature",
        )


def joint_constraint_block(decision: RecoveryDecision) -> str:
    """The policy-switch prompt block: both constraints, jointly.

    Gemini's diagnosis of the A/B cycle is a dual-constraint
    tug-of-war fed one complaint at a time; the mitigation is
    joint / co-present framing plus a minimal-delta restriction
    over the locked prefix. This block is that framing, stated
    at the point of repair.
    """
    codes = ", ".join(decision.joint_codes) or "(unnamed rejection)"
    return (
        "\nLOCALIZED RECOVERY -- POLICY SWITCH: this repair has "
        "already been attempted and the rejection repeated, so "
        "the repair policy changes here.\n"
        "Conflicting constraints, presented jointly -- the "
        f"corrected plan must satisfy ALL of them at once: {codes}.\n"
        "Do not trade one constraint for another: a plan that "
        "fixes one and regresses a property the other rejection "
        "named is the cycle that brought us here.\n"
        "Make a MINIMAL change: alter only the nodes the "
        "rejections name, and return every other node exactly "
        "as it stood in the rejected plan -- the nodes no "
        "rejection named are locked and already validated.\n"
    )


def partition_locked(
    nodes: list[dict[str, Any]],
    failing_node_ids: Collection[str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split node dicts into (locked, frontier) by rejection.

    Locked: nodes no rejection named -- validated as they stand,
    preserved verbatim. Frontier: the named nodes, the only ones
    a delta may replace. Original order is kept in both halves.
    """
    failing = {str(node_id) for node_id in failing_node_ids}
    locked: list[dict[str, Any]] = []
    frontier: list[dict[str, Any]] = []
    for node in nodes:
        if str(node.get("id")) in failing:
            frontier.append(node)
        else:
            locked.append(node)
    return locked, frontier


def apply_delta(
    nodes: list[dict[str, Any]],
    failing_node_ids: Collection[str],
    delta_nodes: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]] | None, list[str]]:
    """Apply a minimal delta over the locked prefix, in code.

    Returns (merged, []) on a clean apply, (None, violations)
    when the delta reaches outside its authority -- a locked
    node mutated is a refusal of the whole delta, never a
    partial apply. A delta node naming a locked id with
    canonically identical content (stagnation.normalize_delta)
    is a no-op restatement, not a mutation. Frontier nodes the
    delta does not mention stand as they were; new ids append
    after the original order. The caller revalidates the merged
    plan -- this function judges authority, not validity.
    """
    locked, _frontier = partition_locked(nodes, failing_node_ids)
    locked_by_id = {str(node.get("id")): node for node in locked}
    frontier_ids = {
        str(node.get("id"))
        for node in nodes
        if str(node.get("id")) not in locked_by_id
    }
    replacements: dict[str, dict[str, Any]] = {}
    additions: list[dict[str, Any]] = []
    violations: list[str] = []
    for delta in delta_nodes:
        delta_id = str(delta.get("id"))
        if delta_id in locked_by_id:
            if normalize_delta(delta) != normalize_delta(
                locked_by_id[delta_id]
            ):
                violations.append(f"locked_node_mutation:{delta_id}")
            continue
        if delta_id in frontier_ids:
            replacements[delta_id] = delta
        else:
            additions.append(delta)
    if violations:
        return None, violations
    merged = [
        replacements.get(str(node.get("id")), node) for node in nodes
    ]
    merged.extend(additions)
    return merged, []


class LocalizedRecoveryBlockedError(LLMResponseError):
    """The recovery episode is blocked: the policy's last exit.

    Raised when a rejection signature returns after its policy
    switch -- the consultation's terminal move (a structured
    blocked status) instead of another identical repair or
    another whole-plan re-emission asked in the same words.
    Distinct from StuckRepairError (the streak detector's
    escalation): screening keys on ``outcome == "blocked"`` /
    the class name.
    """

    outcome = "blocked"

    def __init__(
        self,
        message: str,
        *,
        decision: RecoveryDecision | None = None,
    ) -> None:
        super().__init__(message)
        self.decision = decision
