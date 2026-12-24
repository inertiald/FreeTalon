"""Repair-stagnation fingerprinting (2026-11-29).

Frontier-panel design, convergent: in a repair loop, compute a
normalized fingerprint of each repair attempt's delta plus its
failure signature; when the same failure signature repeats with
a materially identical delta, cap retries for that signature
and stop that repair path early, reporting the outcome
distinctly as "stalled" rather than lumping it into an ordinary
rejection / "tests failed", so screening can count stagnation
separately.

Evidence: held-out task A6 (partial 18/24) was scored as
implementation shortfall + repair stagnation, and task C runs
showed repeated identical failures burning the repair budget.

This module is the pure fingerprint / tracker half. It makes no
decisions on its own: the planner's repair loops consult a
RepairStagnationTracker only behind
FREETALON_REPAIR_STAGNATION_ENABLED (default off; see
planner._call_llm_with_repair and planner._fill_node_payload).
Flag off, no fingerprint is computed and no behaviour changes.

Normalization choices (also in the commit body):

Failure text:
  * whitespace collapsed, line endings unified, case preserved
    for codes but messages lower-cased for comparison;
  * volatile tokens replaced with a placeholder: UUIDs, ISO
    dates/timestamps and clock times, long hex strings, memory
    addresses (0x...), absolute temp/home paths, and every
    standalone integer (attempt numbers, counts, line numbers,
    ports, sizes) -- these change between otherwise identical
    failures and must not mint a new signature;
  * surrounding punctuation stripped per token stream.

Delta (a repair attempt's payload, usually planner JSON):
  * parsed as JSON when possible and re-emitted canonically:
    object keys sorted, so key ordering never matters;
  * lists of scalars sorted (depends_on / outputs / error-code
    lists are sets semantically); lists of objects carrying an
    "id" sorted by that id (node order in the envelope is not
    the delta's substance); other lists keep their order (code
    line order IS substance);
  * volatile object keys dropped at any depth: timestamp /
    created_at / updated_at / run_id / request_id / trace_id /
    session_id (an attempt's bookkeeping, not its delta);
  * string values whitespace-normalized the same way payloads
    have always been normalized (collapse all whitespace runs),
    with the volatile-token scrub above applied;
  * unparseable deltas fall back to the same text scrub.

A fingerprint is the SHA-256 of the canonical failure signature
joined with the canonical delta. Two attempts stagnate only
when BOTH halves match: same failure with a different delta is
iteration, and a repeated delta that now fails differently is
new information -- neither is counted here.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Iterator
from dataclasses import dataclass, field
from typing import Any, Collection

from .intake import LLMResponseError

REPAIR_STAGNATION_ENABLED_ENV = "FREETALON_REPAIR_STAGNATION_ENABLED"
REPAIR_STAGNATION_LIMIT_ENV = "FREETALON_REPAIR_STAGNATION_LIMIT"
FILL_STAGNATION_ENABLED_ENV = "FREETALON_FILL_STAGNATION_ENABLED"
FILL_STAGNATION_LIMIT_ENV = "FREETALON_FILL_STAGNATION_LIMIT"

#: Default cap: a signature+delta seen this many times in one
#: repair loop is stalled. The panel's "~2": the first attempt
#: establishes the fingerprint, the second identical one proves
#: the loop is not steering, and no third burn is spent.
DEFAULT_STAGNATION_LIMIT = 2

_TRUTHY = ("1", "true", "yes", "on")

_VOLATILE_KEYS = frozenset(
    {
        "timestamp",
        "created_at",
        "updated_at",
        "run_id",
        "request_id",
        "trace_id",
        "session_id",
    }
)

_UUID_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
    re.IGNORECASE,
)
_ISO_TS_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}[t ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:z|[+-]\d{2}:?\d{2})?",
    re.IGNORECASE,
)
_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_TIME_RE = re.compile(r"\b\d{1,2}:\d{2}(?::\d{2})?(?:\s?[ap]m)?\b", re.IGNORECASE)
_ADDRESS_RE = re.compile(r"0x[0-9a-f]+", re.IGNORECASE)
_LONG_HEX_RE = re.compile(r"\b[0-9a-f]{16,}\b", re.IGNORECASE)
_PATH_RE = re.compile(r"(?:/[\w.\-]+){2,}/?")
_NUMBER_RE = re.compile(r"\b\d+(?:\.\d+)?\b")


def repair_stagnation_enabled() -> bool:
    """Is repair-stagnation fingerprinting armed?

    FREETALON_REPAIR_STAGNATION_ENABLED (truthy) -- the env
    style of the critic, formatter and anchor-retry switches.
    Unset or non-truthy, the repair loops run exactly as before
    this plumbing existed.
    """
    return (
        os.environ.get(REPAIR_STAGNATION_ENABLED_ENV, "")
        .strip()
        .lower()
        in _TRUTHY
    )


def _stagnation_limit(env_name: str) -> int:
    raw = os.environ.get(env_name, "").strip()
    if raw:
        try:
            value = int(raw)
        except ValueError:
            return DEFAULT_STAGNATION_LIMIT
        if value >= 1:
            return value
    return DEFAULT_STAGNATION_LIMIT


def fill_stagnation_enabled() -> bool:
    """Is fill-loop stagnation fingerprinting armed?

    FREETALON_FILL_STAGNATION_ENABLED (truthy) -- a separate
    switch from the repair loops, mirroring the fill loops own
    separate switches (anchor retry, chunked emission). Unset
    or non-truthy, the fill loop runs exactly as before.
    """
    return (
        os.environ.get(FILL_STAGNATION_ENABLED_ENV, "")
        .strip()
        .lower()
        in _TRUTHY
    )


def fill_stagnation_limit() -> int:
    """The configured fill stagnation cap (default 2)."""
    return _stagnation_limit(FILL_STAGNATION_LIMIT_ENV)


def repair_stagnation_limit() -> int:
    """The configured stagnation cap (default 2).

    FREETALON_REPAIR_STAGNATION_LIMIT overrides it when it
    parses as an integer >= 1; anything else falls back to the
    default rather than breaking a planning call.
    """
    raw = os.environ.get(REPAIR_STAGNATION_LIMIT_ENV, "").strip()
    if raw:
        try:
            value = int(raw)
        except ValueError:
            return DEFAULT_STAGNATION_LIMIT
        if value >= 1:
            return value
    return DEFAULT_STAGNATION_LIMIT


def normalize_failure_text(text: str) -> str:
    """One failure message, scrubbed of volatile variation."""
    scrubbed = str(text).replace("\r\n", "\n").replace("\r", "\n")
    scrubbed = _UUID_RE.sub("<id>", scrubbed)
    scrubbed = _ISO_TS_RE.sub("<ts>", scrubbed)
    scrubbed = _DATE_RE.sub("<ts>", scrubbed)
    scrubbed = _TIME_RE.sub("<ts>", scrubbed)
    scrubbed = _ADDRESS_RE.sub("<addr>", scrubbed)
    scrubbed = _LONG_HEX_RE.sub("<hex>", scrubbed)
    scrubbed = _PATH_RE.sub("<path>", scrubbed)
    scrubbed = _NUMBER_RE.sub("<n>", scrubbed)
    return " ".join(scrubbed.lower().split())


def _normalize_string(value: str) -> str:
    scrubbed = _UUID_RE.sub("<id>", value)
    scrubbed = _ISO_TS_RE.sub("<ts>", scrubbed)
    scrubbed = _ADDRESS_RE.sub("<addr>", scrubbed)
    scrubbed = _LONG_HEX_RE.sub("<hex>", scrubbed)
    return " ".join(scrubbed.split())


def _canonicalize(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            str(key): _canonicalize(value[key])
            for key in sorted(value, key=str)
            if str(key) not in _VOLATILE_KEYS
        }
    if isinstance(value, (list, tuple)):
        items = [_canonicalize(item) for item in value]
        if items and all(
            isinstance(item, (str, int, float, bool)) or item is None
            for item in items
        ):
            return sorted(items, key=lambda item: json.dumps(item))
        if items and all(
            isinstance(item, dict) and isinstance(item.get("id"), str)
            for item in items
        ):
            return sorted(items, key=lambda item: item["id"])
        return items
    if isinstance(value, str):
        return _normalize_string(value)
    return value


def normalize_delta(delta: Any) -> str:
    """A repair attempt's delta as a canonical string.

    Accepts raw text (parsed as JSON when possible) or an
    already-parsed object. See the module docstring for the
    normalization choices.
    """
    parsed: Any = delta
    if isinstance(delta, str):
        try:
            parsed = json.loads(delta)
        except (ValueError, TypeError):
            return normalize_failure_text(delta)
    canonical = _canonicalize(parsed)
    return json.dumps(canonical, sort_keys=True, ensure_ascii=False)


def failure_signature(
    error_codes: Collection[str] = (),
    errors: Collection[str] = (),
) -> str:
    """A failure's canonical signature: codes + scrubbed text.

    Codes are the stable half (sorted, deduplicated); the
    normalized messages ride along so two failures sharing a
    code for genuinely different reasons do not collide.
    """
    codes = sorted({str(code) for code in error_codes if str(code)})
    messages = sorted({normalize_failure_text(e) for e in errors if str(e)})
    return json.dumps(
        {"codes": codes, "messages": messages},
        sort_keys=True,
        ensure_ascii=False,
    )


@dataclass(frozen=True)
class RepairFingerprint:
    """One repair attempt's fingerprint (delta + failure)."""

    failure_signature: str
    delta_hash: str
    fingerprint: str


def repair_fingerprint(
    delta: Any,
    error_codes: Collection[str] = (),
    errors: Collection[str] = (),
) -> RepairFingerprint:
    """The fingerprint of one failed repair attempt."""
    signature = failure_signature(error_codes, errors)
    delta_hash = hashlib.sha256(
        normalize_delta(delta).encode("utf-8")
    ).hexdigest()
    combined = hashlib.sha256(
        (signature + "\n" + delta_hash).encode("utf-8")
    ).hexdigest()
    return RepairFingerprint(
        failure_signature=signature,
        delta_hash=delta_hash,
        fingerprint=combined,
    )


@dataclass
class RepairStagnationTracker:
    """Counts fingerprints inside one repair loop.

    ``observe`` returns the count for that fingerprint so far
    (including this attempt); ``stalled`` is true once the
    count reaches ``limit`` -- with the default limit of 2, the
    second materially identical attempt under the same failure
    signature is the stall.
    """

    limit: int = DEFAULT_STAGNATION_LIMIT
    counts: dict[str, int] = field(default_factory=dict)
    last: RepairFingerprint | None = None

    def observe(self, fp: RepairFingerprint) -> int:
        count = self.counts.get(fp.fingerprint, 0) + 1
        self.counts[fp.fingerprint] = count
        self.last = fp
        return count

    def stalled(self, fp: RepairFingerprint) -> bool:
        return self.counts.get(fp.fingerprint, 0) >= self.limit


# ---------------------------------------------------------------------------
# Tracker #184 P3: run-scoped stagnation budget.
#
# Before P3 every budget on this surface was per-invocation:
# RepairStagnationTracker was constructed inside each
# _call_llm_with_repair call, the period-2 oscillation detector's
# signature_history was a local list in that call, and the fill
# tracker was re-minted on a strategy switch. A repair oscillation
# split across planning calls (the fc338e1 batch shape: rejections
# (clause_coverage, verify_command) alternating with (verify_command)
# across successive re-plan invocations, 1,920-2,711s per run) never
# accumulated four signatures in any single call, so no detector ever
# fired on it. RunStagnationBudget is the shared, non-resetting home
# for that state: one budget per run, carried across every planning
# and fill invocation in the run via a context variable.
# ---------------------------------------------------------------------------


@dataclass
class RunStagnationBudget:
    """Run-scoped, non-resetting stagnation state (tracker #184 P3).

    ``signature_history`` is the period-2 oscillation detector's
    input, shared across every ``_call_llm_with_repair`` invocation
    in one run instead of being re-created per call. It is never
    cleared, truncated, or re-minted inside a run: a strategy switch,
    a re-brief, or a fresh planning call all keep counting against
    the same history.
    """

    signature_history: list = field(default_factory=list)
    # Localized recovery run-scoping (2026-12-18): the RecoveryLedger
    # for this run, carried on this same budget so it survives every
    # planning call / re-brief in the run exactly as signature_history
    # does. Typed as Any: localized_recovery imports normalize_delta
    # from this module, so importing the ledger class here would be
    # circular. The planner creates it lazily on first flag-on use.
    recovery_ledger: Any = None
    # The blocked decision/exception text once the run-scoped ledger
    # has returned blocked, or None. Once set, no further planning
    # call in this run re-briefs that branch: the planner re-raises
    # blocked immediately and the loop closes the branch.
    recovery_blocked: Any = None
    # The joint-constraint prompt block armed by the latest policy
    # switch in this run (sticky across planning calls, as it was
    # sticky within one call before run-scoping).
    recovery_block: str = ""
    # Sequential repair queue (2026-12-18 slice 4): as landed in
    # slice 3 the SequentialRepairPlan was per planning call.
    # The delta caller consults the queue to filter its validator
    # payload to the active code, and a delta repair must never
    # reset the deferred codes -- so when a run budget is in
    # effect the planner carries the ONE sequential plan here,
    # beside the ledger, and deferred codes survive planning
    # calls in a run exactly as ledger counts do. Per planning
    # call when no run budget is in effect (slice 3 behaviour).
    sequential_plan: Any = None
    # Delta caller accounting (2026-12-18 slice 4): the
    # DeltaAccounting for this run (requested / applied /
    # refused / revalidation-failed), created lazily by the
    # planner on first flag-on use. Typed as Any for the same
    # circular-import reason as recovery_ledger above.
    delta_accounting: Any = None
    # Monotone re-plan freeze (2026-12-23, blocked/oscillation
    # diagnosis): the ReplanFreeze for this run -- the clause
    # declarations and verifier command strings an attempt in
    # this run proved good, re-imposed deterministically on
    # later candidates instead of being re-sampled by the model.
    # Carried here beside signature_history so it survives every
    # planning call / re-brief in the run exactly as the ledger
    # does. Created lazily by the planner on first flag-on use;
    # typed as Any for the same circular-import reason.
    replan_freeze: Any = None

    def observe_signature(self, signature) -> None:
        """Record one counted rejection signature, run-scoped."""
        self.signature_history.append(signature)


_RUN_STAGNATION_BUDGET: ContextVar = ContextVar(
    "freetalon_run_stagnation_budget", default=None
)


def current_run_budget() -> "RunStagnationBudget | None":
    """The run-scoped budget in effect, or None outside a run scope."""
    return _RUN_STAGNATION_BUDGET.get()


@contextmanager
def run_stagnation_scope(
    budget: "RunStagnationBudget | None" = None,
) -> Iterator["RunStagnationBudget"]:
    """Open the run scope that shares one stagnation budget.

    Nested scopes reuse the budget already in effect (a re-brief or
    a resumed run segment must not reset the history it inherits);
    an explicit ``budget`` is used only when no scope is active.
    """
    existing = _RUN_STAGNATION_BUDGET.get()
    if existing is not None:
        yield existing
        return
    active = budget if budget is not None else RunStagnationBudget()
    token = _RUN_STAGNATION_BUDGET.set(active)
    try:
        yield active
    finally:
        _RUN_STAGNATION_BUDGET.reset(token)


class StalledRepairError(LLMResponseError):
    """The repair loop stopped: the repair has stagnated.

    Distinct from an ordinary rejection and from
    StuckRepairError (the pre-existing detector, which keys on
    code+node+exact payload at a limit of 3): this error means
    the same failure signature repeated with a materially
    identical normalized delta at the stagnation cap. Callers
    that catch LLMResponseError are unaffected; screening keys
    on ``outcome == "stalled"`` / the attempt record's outcome.
    """

    outcome = "stalled"

    def __init__(
        self,
        message: str,
        *,
        fingerprint: str = "",
        failure_signature: str = "",
        stagnation_count: int = 0,
    ) -> None:
        super().__init__(message)
        self.fingerprint = fingerprint
        self.failure_signature = failure_signature
        self.stagnation_count = stagnation_count


#: The attempt-record note a stalled attempt carries. The stable
#: "repair_stagnation:" prefix is screening's counting key, on
#: the anchor_retry fill-note precedent.
STAGNATION_NOTE_PREFIX = "repair_stagnation:"


class FillStagnationTracker(RepairStagnationTracker):
    """Counts fingerprints inside one fill loop (same logic)."""


class StalledFillError(LLMResponseError):
    """The fill loop stopped: the fill has stagnated.

    Distinct from an ordinary fill failure: the same failure
    signature repeated with a materially identical normalized
    fill delta at the fill stagnation cap. Callers that catch
    LLMResponseError are unaffected; screening keys on
    ``outcome == "stalled"`` / the attempt records outcome.
    """

    outcome = "stalled"

    def __init__(
        self,
        message: str,
        *,
        fingerprint: str = "",
        failure_signature: str = "",
        stagnation_count: int = 0,
    ) -> None:
        super().__init__(message)
        self.fingerprint = fingerprint
        self.failure_signature = failure_signature
        self.stagnation_count = stagnation_count


#: The attempt-record note a stalled fill attempt carries.
FILL_STAGNATION_NOTE_PREFIX = "fill_stagnation:"
