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

Delta caller (2026-12-18, slice 4 -- the last untested leg of
the consultation prescription): the routing above now exists.
``extract_plan_nodes`` / ``parse_delta_nodes`` read node dicts
leniently out of raw model text (a rejected candidate never
survived parse, so its nodes exist only as raw dicts in the
rejected envelope -- that raw envelope, at the rejection point
in planner._call_llm_with_repair, is where the validated-as-
standing nodes are available to lock). ``delta_repair_prompt``
presents the locked prefix verbatim, the frontier nodes, and
the EXACT validator payload (the rejection's structured
records); the model answers with a minimal delta (``{"nodes":
[...]}`` -- only replacements / additions). Deterministic code
applies it via apply_delta and the merged plan goes through the
planner's full parse, so a delta that fixes one constraint and
breaks another is revalidated and rejected, never silently
accepted; a delta that mutates a locked node is refused whole
by apply_delta and the caller converts the refusal into a named
rejection (``delta_locked_mutation``), never a partial apply.
``DeltaAccounting`` counts requested / applied / refused /
revalidation-failed, so a pricing batch can prove the caller
actually fired. Lifetime: the accounting is RUN-SCOPED, carried
on the run stagnation budget beside the ledger (created lazily
by the planner on first flag-on use; per planning call when no
run budget is in effect). Against the sequential queue: since
this slice the SequentialRepairPlan is carried on the same
budget when a run budget is in effect (per planning call
otherwise, exactly as slice 3 landed it), so a delta repair
consults the ONE sequential plan for its call -- it filters the
validator payload to the active code and carries the deferred
codes in its prompt -- and never resets the deferred queue;
deferred codes survive across planning calls in a run exactly
as ledger counts do. Flag off, nothing here is consulted.

Sequential single-constraint repair (2026-12-18, slice 3): the
0342cd9 run-scoped flag-ON batch measured first-repair success
at 1/12 (8.3%), and every oscillation repair scored 0 -- the
model never satisfied (verify_command) and (clause_coverage)
TOGETHER when both were presented jointly in one repair prompt
(diagnosis: stewbert/tracking/runscoped-batch-diagnosis-2026-
12-18.md). The joint presentation this module introduced at a
policy switch is therefore itself the suspect for multi-code
failures. ``SequentialRepairPlan`` is the counter-mechanism:
when a repair would present 2+ jointly-failing constraint
codes, they are presented ONE AT A TIME, in deterministic
(sorted) order, in separate repair calls -- fix the active
code, let the normal validation judge the result, then present
the next deferred code. The planner wires it behind the same
flag, only where the ledger already governs the round: a
sequential step replaces the joint-constraint block for a
multi-code policy switch, and the repair prompt's rejection
reason is filtered to the active code's records. The ledger's
decisions (localized repair / policy switch / blocked) are
unchanged -- only the PRESENTATION of a multi-code failure
changes. Flag off, nothing here is consulted.
"""

from __future__ import annotations

import json
import os
import re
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


@dataclass
class SequentialRepairPlan:
    """One-at-a-time presentation state for a joint failure.

    ``observe`` is called once per counted rejection in a
    planning call, with the codes that rejection (or, at a
    policy switch, the switch's joint set) would present. When
    2+ codes are in play, the plan queues them in sorted order
    and names one ACTIVE code; the rest are DEFERRED. Each later
    observation is the re-validation verdict on the active
    step: the active code still failing keeps the step; the
    active code cleared advances the queue to the next deferred
    code the re-validation still names (codes the re-validation
    no longer names drop out -- they were fixed as a side
    effect); a code never seen before joins the queue's tail.
    When nothing is queued, ``observe`` returns None and the
    repair prompt is the ordinary one. Step numbering counts
    PRESENTED steps only, so a dropped deferred code never
    inflates it.
    """

    queue: list = field(default_factory=list)
    presented: list = field(default_factory=list)

    @property
    def active(self) -> str | None:
        """The one code the next repair prompt presents."""
        return self.queue[0] if self.queue else None

    @property
    def deferred(self) -> tuple:
        """Codes held back for later repair calls, in order."""
        return tuple(self.queue[1:])

    @property
    def step_number(self) -> int:
        """1-based count of presented steps, active included."""
        return len(self.presented) if self.active is not None else 0

    @property
    def total(self) -> int:
        """Presented steps plus the steps still queued."""
        if self.active is None:
            return len(self.presented)
        return len(self.presented) + len(self.queue) - 1

    def observe(self, codes: Collection) -> str | None:
        """Fold one re-validation verdict in; return the active code."""
        codes = sorted({str(code) for code in codes})
        if not codes:
            return None
        if not self.queue:
            if len(codes) < 2:
                return None
            self.queue = list(codes)
            self.presented = [codes[0]]
            return self.active
        active = self.queue[0]
        if active in codes:
            for code in codes:
                if code not in self.queue and code not in self.presented:
                    self.queue.append(code)
            return active
        # The active code cleared re-validation: advance.
        self.queue.pop(0)
        self.queue = [code for code in self.queue if code in codes]
        if not self.queue:
            # Every sequenced code cleared; what re-validation
            # names now is a FRESH failure, not a continuation:
            # 2+ new codes start a new sequence, a lone new code
            # is an ordinary repair.
            self.presented = []
            if len(codes) >= 2:
                self.queue = list(codes)
                self.presented = [codes[0]]
                return self.active
            return None
        for code in codes:
            if code not in self.queue and code not in self.presented:
                self.queue.append(code)
        self.presented.append(self.queue[0])
        return self.active


def sequential_constraint_block(plan: SequentialRepairPlan) -> str:
    """The sequential-step prompt block: one constraint, alone.

    The counter-presentation to ``joint_constraint_block`` for
    a multi-code failure, on the 0342cd9 evidence: a repair
    asked to satisfy (verify_command) and (clause_coverage) in
    one prompt satisfied neither, 0-for-every-oscillation. This
    block names ONLY the active code as this repair's target
    and names the deferred codes as explicitly not this
    repair's business -- they return, one at a time, in later
    repair calls after this repair is re-validated.
    """
    deferred = ", ".join(plan.deferred) or "(none -- this is the last step)"
    return (
        "\nSEQUENTIAL REPAIR -- STEP "
        f"{plan.step_number} OF {plan.total}: this repair fixes "
        f"ONE constraint only: {plan.active}.\n"
        "The rejection above is filtered to that constraint. "
        f"Other constraints from the same rejection are DEFERRED "
        f"({deferred}): they will be presented one at a time in "
        "later repair calls, after this repair is re-validated. "
        "Do not change anything aimed at them in this repair -- "
        "attempting every constraint in a single repair is the "
        "joint repair that has already failed repeatedly.\n"
        f"Make a MINIMAL change aimed only at the {plan.active} "
        "rejection, and return every other node exactly as it "
        "stood in the rejected plan.\n"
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


@dataclass
class DeltaAccounting:
    """Run-scoped counts for the delta caller (slice 4).

    requested: delta prompts issued. applied: deltas apply_delta
    accepted and handed to full revalidation. refused_locked:
    deltas refused whole for mutating a locked node (or carrying
    no parseable node list). revalidation_failed: applied deltas
    whose merged plan the full validator then rejected. Carried
    on the run stagnation budget by the planner when a run budget
    is in effect -- one accounting per run, never reset by a
    planning call, a re-brief, or a delta repair itself.
    """

    requested: int = 0
    applied: int = 0
    refused_locked: int = 0
    revalidation_failed: int = 0

    def as_dict(self) -> dict[str, int]:
        return {
            "requested": self.requested,
            "applied": self.applied,
            "refused_locked": self.refused_locked,
            "revalidation_failed": self.revalidation_failed,
        }


#: Attribution for plan-level clause_coverage rejections
#: (attribution fix, 2026-12-18). A clause_coverage record names a
#: CLAUSE, not a node: the clause is implemented by no node and
#: verified by no node, so there is no validator-named node to
#: attribute it to. The explicit frontier rule -- named here, not
#: a silent guess -- is ALL_CANDIDATE_NODES: any node in the
#: rejected candidate could declare the clause implemented or
#: verified, so every candidate node is frontier for such a
#: record and no node is locked against it. Per-node
#: clause_coverage records (a malformed declaration, an invented
#: clause id) DO name their node and are attributed to that node
#: alone; only the plan-level coverage form takes the frontier.
CLAUSE_COVERAGE_FRONTIER_RULE = "all_candidate_nodes"

_VALIDATOR_NODE_PREFIX_RE = re.compile(r"^(?:Planner node|node) '([^']+)'")


def validator_node_id_from_message(message: str) -> str | None:
    """The node a validator message names, in either prefix form.

    Per-node validators in this codebase open their messages in
    one of two forms: ``Planner node '<id>' ...`` (the planner's
    own validators) and ``node '<id>' ...`` (the delta validators,
    e.g. _delta_verify_command_errors, and the contract-clause
    declaration errors). planner._node_id_from_message accepts
    only the first form, which is why the delta caller at f9ec625
    never fired: every verify_command rejection in its pricing
    batch parsed to node_id=None. This reader accepts both forms;
    it is used ONLY on flag-gated attribution paths, so flag-off
    records keep their historical node_id exactly.
    """
    match = _VALIDATOR_NODE_PREFIX_RE.match(message or "")
    return match.group(1) if match else None


def _record_field(record: Any, field: str) -> Any:
    if isinstance(record, dict):
        return record.get(field)
    return getattr(record, field, None)


def delta_failing_node_ids(
    records: Collection,
    candidate_nodes: Collection,
    *,
    active_code: str | None = None,
) -> list[str]:
    """Node ids a rejection attributes to the delta frontier.

    The delta caller's eligibility input (attribution fix,
    2026-12-18), computed from the rejection's structured records
    and the rejected candidate's node dicts:

      * a record carrying node_id attributes that node;
      * a record whose message names its node in either validator
        prefix form attributes that node (validator-carried
        attribution for the string-form validators);
      * a plan-level clause_coverage record (no node named)
        attributes EVERY candidate node, per
        CLAUSE_COVERAGE_FRONTIER_RULE above;
      * any other unattributed record attributes nothing.

    When ``active_code`` is set (a sequential repair step is
    live), only that code's records attribute -- mirroring the
    payload filtering the caller already applies for the same
    step; if no record carries the active code, all records
    attribute, exactly as the payload fallback does. Result order
    is candidate order, then any attributed id absent from the
    candidate in record order. Pure function; no state.
    """
    selected = list(records or [])
    if active_code is not None:
        active = [r for r in selected if _record_field(r, "code") == active_code]
        if active:
            selected = active
    candidate_ids = [
        str(node.get("id"))
        for node in candidate_nodes or []
        if isinstance(node, dict) and node.get("id") is not None
    ]
    attributed: list[str] = []
    frontier_all = False
    for record in selected:
        node_id = _record_field(record, "node_id")
        if node_id:
            if str(node_id) not in attributed:
                attributed.append(str(node_id))
            continue
        parsed = validator_node_id_from_message(
            str(_record_field(record, "message") or "")
        )
        if parsed:
            if parsed not in attributed:
                attributed.append(parsed)
            continue
        if _record_field(record, "code") == "clause_coverage":
            frontier_all = True
    if frontier_all:
        for candidate_id in candidate_ids:
            if candidate_id not in attributed:
                attributed.append(candidate_id)
    ordered = [cid for cid in candidate_ids if cid in attributed]
    ordered.extend(nid for nid in attributed if nid not in ordered)
    return ordered


def attach_delta_accounting(exc: BaseException, accounting: Any) -> BaseException:
    """Persist DeltaAccounting on a terminal/blocked exception.

    Pure metadata persistence (attribution fix, 2026-12-18): the
    accepted path stamps the accounting into plan metadata, but a
    fully rejected or blocked episode returns no plan, so its
    counters were lost -- a pricing batch could not read
    requested/applied/refused/revalidation_failed for exactly the
    runs it priced. The accounting now rides the terminal
    exception as ``delta_recovery`` (the same key the accepted
    path stamps into metadata). Attaching it changes no planning
    decision; the accounting object only ever exists when the
    localized-recovery flag is on.
    """
    if accounting is not None:
        try:
            exc.delta_recovery = accounting.as_dict()  # type: ignore[attr-defined]
        except Exception:
            pass
    return exc


def attach_completion_accounting(
    exc: BaseException,
    *,
    suite_gate_completions: Any = None,
    unittest_module_completions: Any = None,
) -> BaseException:
    """Persist per-call completion counters on a terminal exception.

    Observability rider (2026-12-23, blocked/oscillation
    diagnosis): the suite-gate and unittest-module completion
    counters are per-planning-call locals the accepted path
    stamps into plan metadata -- but a fully rejected or blocked
    call returns no plan, so its counters were persisted nowhere
    and a diagnosis had to reconstruct consultation by offline
    simulation. Mirroring attach_delta_accounting, the counters
    now ride the terminal exception as ``suite_gate_completions``
    / ``unittest_module_completions`` dict attributes, for the
    planning-failure stamp and run_state to serialize. Attaching
    changes no planning decision; a counter is attached only
    when it counted at least one consultation.
    """
    for key, counts in (
        ("suite_gate_completions", suite_gate_completions),
        ("unittest_module_completions", unittest_module_completions),
    ):
        if isinstance(counts, dict) and (
            counts.get("fired") or counts.get("not_fired")
        ):
            try:
                setattr(
                    exc,
                    key,
                    {
                        "fired": int(counts.get("fired") or 0),
                        "not_fired": int(counts.get("not_fired") or 0),
                    },
                )
            except Exception:
                pass
    return exc


# ---------------------------------------------------------------------------
# Monotone re-plan freeze (2026-12-23, blocked/oscillation diagnosis).
#
# The diagnosed runs died of stateless whole-fragment re-emission:
# every repair attempt re-drew every field of the fragment, so a
# property one attempt won (a clause shape that cleared
# clause_coverage, a verifier command that cleared
# unittest_module) was re-sampled -- and lost -- by the next. The
# model's verifier-node prior couples the constraints into two
# attractors; each repair switches attractor wholesale, fixing the
# named rejection and re-breaking the other (run 43 inv 1:
# A/B/A/B across three attempts, closed by the period-2 detector
# over the run-scoped history).
#
# The freeze is the ratchet the delta path's locked nodes already
# give code fields, applied to the two coupled constraint fields:
# once any attempt in the run CLEARS a constraint class, the
# satisfying field values are frozen and re-imposed
# deterministically on every later candidate (recorded, like the
# suite-gate and unittest-module completions). First clearing
# wins; a freeze is never overwritten by a later attempt. A freeze
# YIELDS to a named rejection on the same field: a candidate that
# carries the imposed value and still draws the rejection proves
# the frozen value wrong for this fragment shape, so the freeze
# on that field is dropped and the model repairs freely again.
# State lives on the run budget beside signature_history when a
# budget is in effect (per planning call otherwise), so it
# survives re-briefs exactly as the ledger does. Flag-gated with
# the rest of this module: the planner consults it only when the
# localized-recovery ledger exists.
# ---------------------------------------------------------------------------


@dataclass
class ReplanFreeze:
    """Run-scoped monotone freeze over coupled repair fields.

    ``clause_declarations``: node id -> {"implements": tuple,
    "verifies": tuple}, frozen from the first attempt in the run
    whose rejection carried no clause_coverage record.
    ``commands``: node id -> the node's own command string,
    frozen from the first attempt whose rejection carried no
    unittest_module record naming that node. ``yielded`` counts
    freezes dropped after a named rejection on the frozen field.
    """

    clause_declarations: dict = field(default_factory=dict)
    clause_frozen: bool = False
    commands: dict = field(default_factory=dict)
    yielded: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "clause_frozen": self.clause_frozen,
            "clause_nodes": sorted(self.clause_declarations),
            "command_nodes": sorted(self.commands),
            "yielded": self.yielded,
        }


_UNITTEST_INVOCATION_RE = re.compile(r"-m\s+unittest\b")


def _node_command(node: dict) -> tuple[str | None, str | None]:
    """(key, command) for a node dict's own command input."""
    inputs = node.get("inputs")
    if not isinstance(inputs, dict):
        return None, None
    key = "command" if inputs.get("command") else "cmd"
    command = inputs.get(key)
    if isinstance(command, str) and command.strip():
        return key, command
    return None, None


def freeze_observe(
    freeze: ReplanFreeze,
    nodes: list,
    error_records: Collection,
    *,
    imposed_clause: bool = False,
    imposed_commands: Collection = (),
) -> int:
    """Learn from one rejected candidate; returns freezes yielded.

    ``nodes`` are the judged candidate's node dicts (post any
    freeze imposition -- the values validation actually saw) and
    ``error_records`` the rejection's structured records.
    ``imposed_clause`` / ``imposed_commands`` name the fields the
    freeze itself imposed on this candidate, so a rejection that
    lands on an imposed field yields that freeze instead of
    re-learning from it.
    """
    records = list(error_records or [])
    codes = {_record_field(record, "code") for record in records}
    yielded = 0
    # Clause declarations: freeze from the first attempt that
    # clears clause_coverage; yield when a rejection names
    # clause_coverage on a candidate the freeze was imposed on.
    if "clause_coverage" in codes:
        if imposed_clause and freeze.clause_frozen:
            freeze.clause_declarations = {}
            freeze.clause_frozen = False
            freeze.yielded += 1
            yielded += 1
    elif not freeze.clause_frozen:
        learned: dict[str, dict[str, tuple]] = {}
        for node in nodes or []:
            if not isinstance(node, dict):
                continue
            inputs = node.get("inputs")
            if not isinstance(inputs, dict):
                continue
            clauses = inputs.get("clauses")
            if not isinstance(clauses, dict):
                continue
            learned[str(node.get("id"))] = {
                "implements": tuple(
                    str(item) for item in clauses.get("implements") or ()
                ),
                "verifies": tuple(
                    str(item) for item in clauses.get("verifies") or ()
                ),
            }
        if learned:
            freeze.clause_declarations = learned
            freeze.clause_frozen = True
    # Verifier commands: freeze per node from the first attempt
    # that draws no unittest_module record naming the node; yield
    # a node's freeze when a record names that node on a
    # candidate the freeze was imposed on.
    named: set[str] = set()
    for record in records:
        if _record_field(record, "code") != "unittest_module":
            continue
        node_id = _record_field(record, "node_id")
        if not node_id:
            node_id = validator_node_id_from_message(
                str(_record_field(record, "message") or "")
            )
        if node_id:
            named.add(str(node_id))
    imposed = {str(node_id) for node_id in imposed_commands or ()}
    for node in nodes or []:
        if not isinstance(node, dict):
            continue
        if (node.get("assigned_claw") or "") not in ("bash", "shell_exec"):
            continue
        node_id = str(node.get("id"))
        _key, command = _node_command(node)
        if node_id in named:
            if node_id in imposed and node_id in freeze.commands:
                del freeze.commands[node_id]
                freeze.yielded += 1
                yielded += 1
            continue
        # Only a command that actually invokes the unittest
        # module runner was JUDGED by the unittest_module
        # validator; a command without one (a placeholder, a
        # discover form, another tool entirely) clears the class
        # only vacuously, and freezing it would pin junk over a
        # later repair's real verifier command.
        if (
            command is not None
            and _UNITTEST_INVOCATION_RE.search(command)
            and node_id not in freeze.commands
        ):
            freeze.commands[node_id] = command
    return yielded


def freeze_apply(freeze: ReplanFreeze, nodes: list) -> list:
    """Re-impose frozen fields on a candidate; returns records.

    Mutates the node dicts in place, one record per imposed
    field, so the transform is recorded, never silent -- the
    same contract as the deterministic completions. A field
    already carrying the frozen value is left byte-identical
    and records nothing.
    """
    records: list[dict[str, Any]] = []
    for node in nodes or []:
        if not isinstance(node, dict):
            continue
        inputs = node.get("inputs")
        if not isinstance(inputs, dict):
            continue
        node_id = str(node.get("id"))
        if freeze.clause_frozen:
            frozen = freeze.clause_declarations.get(node_id)
            if frozen is not None:
                current = inputs.get("clauses")
                current_pair = None
                if isinstance(current, dict):
                    current_pair = (
                        tuple(
                            str(item)
                            for item in current.get("implements") or ()
                        ),
                        tuple(
                            str(item)
                            for item in current.get("verifies") or ()
                        ),
                    )
                if current_pair != (
                    frozen["implements"],
                    frozen["verifies"],
                ):
                    inputs["clauses"] = {
                        "implements": list(frozen["implements"]),
                        "verifies": list(frozen["verifies"]),
                    }
                    records.append(
                        {
                            "node": node_id,
                            "field": "clauses",
                            "implements": list(frozen["implements"]),
                            "verifies": list(frozen["verifies"]),
                        }
                    )
        frozen_command = freeze.commands.get(node_id)
        if frozen_command is not None and (
            node.get("assigned_claw") or ""
        ) in ("bash", "shell_exec"):
            key, command = _node_command(node)
            if key is not None and command != frozen_command:
                inputs[key] = frozen_command
                records.append(
                    {
                        "node": node_id,
                        "field": "command",
                        "command": frozen_command,
                    }
                )
    return records


def _json_object_from_text(text: str) -> dict[str, Any] | None:
    """The first JSON object in raw model text, or None.

    Lenient on purpose (code fences, surrounding prose): a
    rejected candidate / a delta reply is judged by the caller's
    validators, not by this reader -- this only recovers the
    node dicts. Never raises.
    """
    if not text:
        return None
    candidates = [text]
    start, end = text.find("{"), text.rfind("}")
    if 0 <= start < end:
        candidates.append(text[start : end + 1])
    for candidate in candidates:
        try:
            payload = json.loads(candidate)
        except (ValueError, TypeError):
            continue
        if isinstance(payload, dict):
            return payload
    return None


def extract_plan_nodes(response_text: str) -> list[dict[str, Any]] | None:
    """Node dicts from a (possibly rejected) plan envelope.

    This is where the rejected candidate's nodes are available
    to lock: parse_planner_response raised, so no PlanNodes
    exist -- the raw envelope's dicts are the only form. Returns
    None when no node list can be recovered (the caller then
    falls back to the whole-plan repair, unchanged).
    """
    payload = _json_object_from_text(response_text)
    if payload is None:
        return None
    nodes = payload.get("nodes")
    if not isinstance(nodes, list):
        return None
    dicts = [node for node in nodes if isinstance(node, dict)]
    if len(dicts) != len(nodes) or not dicts:
        return None
    if any(node.get("id") is None for node in dicts):
        return None
    return dicts


def parse_delta_nodes(response_text: str) -> list[dict[str, Any]] | None:
    """Node dicts from a delta reply (``{"nodes": [...]}``)."""
    return extract_plan_nodes(response_text)


def delta_repair_prompt(
    *,
    user_prompt: str,
    nodes: list[dict[str, Any]],
    failing_node_ids: Collection[str],
    validator_records: list[dict[str, Any]],
    node_shape_example: str = "",
    recovery_block: str = "",
    sequential_block: str = "",
    sequential_active: str | None = None,
) -> str:
    """The delta repair prompt: locked prefix + exact payload.

    The locked nodes are presented verbatim and named locked;
    the frontier nodes are the only ones a delta may replace;
    the validator payload is the rejection's structured records
    exactly as the validator produced them (when a sequential
    step is live the CALLER passes only the active code's
    records, and the sequential block names the deferred codes
    -- a delta repair never resets that queue). The model is
    asked for a minimal delta only, never the whole plan.
    """
    locked, frontier = partition_locked(nodes, failing_node_ids)
    payload_json = json.dumps(validator_records, indent=2, sort_keys=True)
    locked_json = json.dumps(locked, indent=2, sort_keys=True)
    frontier_json = json.dumps(frontier, indent=2, sort_keys=True)
    shape_line = (
        f"\nNODE SHAPE -- {node_shape_example}\n" if node_shape_example else ""
    )
    scope_line = (
        f"fixes ONLY the {sequential_active} rejection presented "
        "above -- the deferred rejections are not yours to fix "
        "in this repair. "
        if sequential_active
        else "fixes ALL of the rejection reasons listed above. "
    )
    return (
        f"{user_prompt}\n\n"
        "Your previous output was REJECTED. Do not repeat it.\n"
        "LOCALIZED RECOVERY -- DELTA REPAIR: this repair is a "
        "MINIMAL DELTA over the rejected plan, not a new plan.\n"
        f"Rejection reason (exact validator payload): {payload_json}\n"
        "LOCKED NODES -- already validated as they stand; return "
        "them NEVER, change them NEVER (a delta that alters a "
        f"locked node is refused whole): {locked_json}\n"
        "FRONTIER NODES -- the only nodes the rejection names, "
        f"and the only ones your delta may replace: {frontier_json}\n"
        f"{recovery_block}"
        f"{sequential_block}"
        f"{shape_line}"
        "Return ONLY a JSON object with a \"nodes\" array that "
        f"{scope_line}"
        "The array carries ONLY the nodes you replace (same id, "
        "corrected) or add (new id); every node you do not "
        "mention stands exactly as it stood. Do not return the "
        "locked nodes, do not return unchanged frontier nodes, "
        "and do not invent a field outside the NODE SHAPE.\n"
        "JSON Output:"
    )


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
