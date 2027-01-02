"""Fleet job channel dispatcher library (slice 1 contract, imported).

Slice 1 of the fleet job channel (2026-12-13) proved generic job
placement on fleet nodes through a directory layout that IS the state
(no database):

    <root>/queue/{pending,claimed,done}/<job_id>/
    <root>/results/<run_id>/<node>/<job_id>/{result.json,stdout.log,
                                              stderr.log,outputs/**}
    <root>/runs/<run_id>.json          (run manifest)
    <root>/nodes.json                  (census: cores/RAM/metrics)
    <root>/seen.json                   (runner liveness timestamps)
    <root>/telemetry.json              (live per-node telemetry,
                                        server-derived, 30s cadence)

A job spec is ``{job_id, run_id, node, argv, env, timeout_s,
submitted_at}`` plus an optional ``inputs.tar.gz`` beside it in the
pending directory. The node runner extracts inputs into a per-job
scratch dir, runs argv there, and posts back result.json
``{exit_code, timed_out, wall_s, stdout_tail, stderr_tail, ...}``
plus anything left under ``./outputs/``.

This module is the importable form of that contract: the runtime
executor submits through here instead of shelling out to the operator
CLI. The layout, spec, manifest, and result shapes are identical to
the operator tool's, so a job submitted through this library is
visible to (and waitable by) the CLI, and vice versa. Census
*production* (probing nodes, ARP identity resolution) stays with the
operator tool; this library only reads the census it publishes.

Generic mechanism only: nothing here knows what a job does.
"""

from __future__ import annotations

import io
import json
import math
import os
import re
import tarfile
import time
from pathlib import Path
from typing import Any, Callable

_NAME = re.compile(r"^[A-Za-z0-9._-]+$")

#: Job states that end a wait. "lost" is declared by the claim-age
#: rule, never inferred from silence alone while a job is pending.
TERMINAL_STATES = frozenset({"done", "runner-failed", "lost", "done-noresult",
                             "queue-expired"})

#: Queue bound (QUEUE V Slice C slice C3): every pending job has
#: one, declared per placement or this channel default. A default
#: exists so the bound is universal; it is generous because
#: suite-gate waits are legitimately long.
DEFAULT_QUEUE_TIMEOUT_S = 3600


def queue_timeout_for(spec_or_placement: Any) -> float:
    """The queue bound for a spec dict or a placement dict.

    The declared ``queue_timeout_s`` (placement top level) wins;
    anything absent or malformed falls back to
    DEFAULT_QUEUE_TIMEOUT_S -- validation at submit rejects a
    malformed declaration BY NAME, so a malformed value reaching
    here came from a hand-written spec and must not invent a
    tighter bound than the default.
    """
    placement = spec_or_placement
    if isinstance(placement, dict) and "placement" in placement:
        placement = placement.get("placement")
    if isinstance(placement, dict):
        value = placement.get("queue_timeout_s")
        if isinstance(value, (int, float)) \
                and not isinstance(value, bool) and value > 0:
            return float(value)
    return float(DEFAULT_QUEUE_TIMEOUT_S)


def timeout_inversion_issues(
    wait_timeout_s: float,
    specs_or_placements: Any,
) -> list[dict[str, Any]]:
    """Flag pending specs whose queue_timeout_s exceeds the caller's wait bound.

    INTAKE 2027-01-01 (Batch 1R shards 8/9 never-claim diagnosis): when a
    gate waits ``wait_timeout_s`` (e.g. 2400s) while submitted jobs inherit
    ``DEFAULT_QUEUE_TIMEOUT_S`` (3600s), the gate times out and fails while
    unclaimed jobs remain live in ``queue/pending/`` and claim/run late.
    Returns one structured record per inverted job/spec.
    """
    if (
        isinstance(wait_timeout_s, bool)
        or not isinstance(wait_timeout_s, (int, float))
        or wait_timeout_s <= 0
    ):
        return []
    wait_s = float(wait_timeout_s)
    items = (
        [specs_or_placements]
        if isinstance(specs_or_placements, dict)
        else list(specs_or_placements or ())
    )
    issues: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        q_s = queue_timeout_for(item)
        if q_s > wait_s:
            issues.append(
                {
                    "job_id": item.get("job_id"),
                    "node": item.get("node"),
                    "queue_timeout_s": q_s,
                    "wait_timeout_s": wait_s,
                    "inversion_s": round(q_s - wait_s, 3),
                }
            )
    return issues


def bounded_queue_timeout_s(
    wait_timeout_s: float,
    *,
    requested_queue_timeout_s: float | None = None,
    margin_s: float = 0.0,
) -> float:
    """Return a non-inverted queue_timeout_s capped to ``wait_timeout_s - margin_s``.

    Guarantees pending jobs expire no later than the caller's own wait
    deadline (floor 1.0s), honoring a tighter valid ``requested_queue_timeout_s``.
    """
    if (
        isinstance(wait_timeout_s, bool)
        or not isinstance(wait_timeout_s, (int, float))
        or wait_timeout_s <= 0
    ):
        raise ValueError(f"wait_timeout_s must be positive: {wait_timeout_s!r}")
    margin = (
        float(margin_s)
        if isinstance(margin_s, (int, float))
        and not isinstance(margin_s, bool)
        and margin_s > 0
        else 0.0
    )
    cap = max(1.0, float(wait_timeout_s) - margin)
    if (
        requested_queue_timeout_s is not None
        and not isinstance(requested_queue_timeout_s, bool)
        and isinstance(requested_queue_timeout_s, (int, float))
        and requested_queue_timeout_s > 0
    ):
        return min(float(requested_queue_timeout_s), cap)
    return cap


#: Job classes a placement may declare. "firm" is the historical
#: default; "spare" jobs run only on donated capacity and yield.
JOB_CLASSES = frozenset({"firm", "spare"})


def spare_yield_due(
    load_per_core_samples: list[float],
    ceiling: float,
    *,
    consecutive: int = 2,
) -> bool:
    """True when a running spare job must yield (QUEUE O slice 1).

    The runner samples local load-per-core once per telemetry
    interval while a spare job runs; ``consecutive`` samples at or
    above the job's declared ceiling, back to back, mean the donor
    node's firm work has arrived and the spare job is killed. One
    hot sample is a spike, not a yield: a single-sample rule would
    thrash spare jobs on noise. The node runner implements the same
    rule inline (it cannot import this package); this function is
    the contract the tests pin.
    """
    if consecutive < 1 or len(load_per_core_samples) < consecutive:
        return False
    return all(v >= ceiling for v in load_per_core_samples[-consecutive:])


#: Telemetry signal fields a runner reports and the server stores
#: verbatim in the node's /fleet record (QUEUE V Slice A slice 1).
#: Before this slice the channel carried no temperature at all; the
#: runner now reads hwmon/thermal sensors and its own occupancy, and
#: these fields are the passthrough contract between the two.
TELEMETRY_SIGNAL_FIELDS = (
    "temp_c", "running", "slots_used", "slots_total", "draining",
    "slots_budget_census", "derate_level", "temp_paused",
    "admission_blocked_reason")


def telemetry_signal(payload: Any) -> dict[str, Any]:
    """Project a runner telemetry payload onto the signal fields.

    Each field degrades independently: an honestly typed value passes
    through, an absent or mistyped one becomes None (``draining`` /
    ``temp_paused``: False). A sensor that cannot be read is reported
    as None by the runner — never faked — and a malformed payload must
    not take the rest of the record down with it. The job server
    implements the same rule inline in ``_store_telemetry`` (it is a
    standalone operator tool and cannot import this package); this
    function is the contract the tests pin.
    """
    if not isinstance(payload, dict):
        payload = {}

    def _number(v: Any) -> float | None:
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            return None
        return float(v)

    def _count(v: Any) -> int | None:
        if isinstance(v, bool) or not isinstance(v, int) or v < 0:
            return None
        return v

    def _reason(v: Any) -> str | None:
        if isinstance(v, str):
            s = v.strip()
            return s or None
        return None

    return {
        "temp_c": _number(payload.get("temp_c")),
        "running": _count(payload.get("running")),
        "slots_used": _count(payload.get("slots_used")),
        "slots_total": _count(payload.get("slots_total")),
        "draining": payload.get("draining") is True,
        "slots_budget_census": _count(
            payload.get("slots_budget_census")),
        "derate_level": _count(payload.get("derate_level")),
        "temp_paused": payload.get("temp_paused") is True,
        "admission_blocked_reason": _reason(
            payload.get("admission_blocked_reason")),
    }


def node_derate_summary(payload: Any) -> dict[str, Any]:
    """Summarize a node's live derate and admission-block state from telemetry.

    Marks ``derated`` True when ``derate_level > 0`` OR when live
    ``slots_total`` is strictly below ``slots_budget_census`` (covering
    older runners that report both slot counts before emitting
    ``derate_level`` explicitly).
    """
    sig = telemetry_signal(payload)
    level = sig["derate_level"]
    slots_total = sig["slots_total"]
    census = sig["slots_budget_census"]
    derated = bool(
        (level is not None and level > 0)
        or (
            slots_total is not None
            and census is not None
            and slots_total < census
        )
    )
    return {
        "derated": derated,
        "derate_level": level,
        "slots_total": slots_total,
        "slots_budget_census": census,
        "temp_paused": sig["temp_paused"],
        "admission_blocked_reason": sig["admission_blocked_reason"],
        "running": sig["running"],
        "temp_c": sig["temp_c"],
    }


#: Built-in donor policy defaults, preserved from the pre-slice
#: hardcoded table in the census CLI: 9c00/9c2c donate spare cycles
#: only, 792b takes nothing until its cooling is resolved, every
#: other node is firm. An operator policy table (census data) wins
#: over these per node.
NODE_POLICY_DEFAULTS = {
    "freetalon-9c00": "spare-only",
    "freetalon-9c2c": "spare-only",
    "freetalon-792b": "none",
}
DEFAULT_NODE_POLICY = "firm"

#: Census donor policies (slice 1). ``firm`` takes any class,
#: ``spare-only`` takes spare-class jobs only, ``none`` takes
#: nothing. Unknown policies take nothing: a policy the channel
#: does not understand must not become an accidental firm node.
NODE_POLICIES = frozenset({"firm", "spare-only", "none"})


def node_policy_for(
    name: str,
    census: dict[str, Any] | None = None,
) -> str:
    """One node's census donor policy, by name.

    The census entry wins; a node the census does not name falls
    back to the built-in defaults (the same table census_capacity_
    fields stamps from), then to firm.
    """
    entry = (census or {}).get(name)
    if isinstance(entry, dict):
        policy = entry.get("node_policy")
        if isinstance(policy, str) and policy:
            return policy
    return NODE_POLICY_DEFAULTS.get(name, DEFAULT_NODE_POLICY)


def policy_allows_class(policy: Any, job_class: Any) -> bool:
    """True when a node with ``policy`` may claim a ``job_class`` job.

    This is the pool-eligibility rule (brief section 3.4): firm
    nodes take firm and spare jobs, spare-only nodes take spare
    jobs only, none (and any unknown policy) takes nothing.
    """
    if job_class not in JOB_CLASSES:
        return False
    if policy == "firm":
        return True
    if policy == "spare-only":
        return job_class == "spare"
    return False


def pool_eligible(
    offer: dict[str, Any],
    node: str,
    census: dict[str, Any] | None = None,
) -> bool:
    """True when ``node`` may claim the pool job behind ``offer``.

    Only a pool offer (node is None) can be pool-eligible; an
    addressed offer is claimable by its own node alone, which is
    not this function's question.
    """
    if not isinstance(offer, dict) or offer.get("node") is not None:
        return False
    return policy_allows_class(
        node_policy_for(node, census), offer.get("class", "firm"))
DEFAULT_TEMP_CEILING_C = 85
MIN_RESERVED_MEM_MIB = 1024


def census_capacity_fields(
    name: str,
    cores: int | None,
    ram_mib: int | None,
    policy_table: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Derive one node's capacity fields for the census (nodes.json).

    ``slots`` is the measured throughput knee — half the cores, at
    least one (fleet-capacity-program-2026-12-26: useful concurrency
    plateaus at cores/2). ``reserved_mem_mib`` is what admission
    later subtracts before declared memory is accounted: the larger
    of 1 GiB and 10% of RAM. ``temp_ceiling_c`` defaults to 85.
    ``node_policy`` comes from the operator policy table when it
    names the node, else the built-in defaults. Unknown probe values
    (cores/RAM None) yield None fields, never invented numbers. The
    census CLI implements the same rule inline (standalone tool);
    this function is the contract the tests pin.
    """
    entry = (policy_table or {}).get(name) or {}
    policy = entry.get("node_policy") \
        or NODE_POLICY_DEFAULTS.get(name, DEFAULT_NODE_POLICY)
    ceiling = entry.get("temp_ceiling_c")
    if isinstance(ceiling, bool) \
            or not isinstance(ceiling, (int, float)):
        ceiling = DEFAULT_TEMP_CEILING_C
    slots = None
    if isinstance(cores, int) and not isinstance(cores, bool) \
            and cores > 0:
        slots = max(1, cores // 2)
    reserved = None
    if isinstance(ram_mib, (int, float)) \
            and not isinstance(ram_mib, bool) and ram_mib > 0:
        reserved = max(MIN_RESERVED_MEM_MIB,
                       math.ceil(ram_mib * 0.10))
    return {"slots": slots, "reserved_mem_mib": reserved,
            "temp_ceiling_c": ceiling, "node_policy": policy}


#: Resource vocabulary (QUEUE V Slice A slice 2, brief section 3.1).
#: A placement may declare what a job consumes, in exactly two
#: fields. The vocabulary is fixed on purpose (Dask's abstract
#: resources, cut down): at ten nodes a general mechanism nobody
#: populates honestly loses to two fields accounting can check.
RESOURCE_FIELDS = frozenset({"cpu_slots", "mem_mib"})

#: Declared memory is quantized UP to this multiple at submit
#: (HTCondor's request quantization, at our scale): accounting is
#: coarse and honest rather than falsely precise. Quantization is
#: bookkeeping, not enforcement (brief section 4, objection 4).
MEM_QUANTUM_MIB = 512


def _quantize_mem_mib(mem_mib: int) -> int:
    return -(-mem_mib // MEM_QUANTUM_MIB) * MEM_QUANTUM_MIB


def _census_capacity_ceiling(
    census: dict[str, Any],
) -> tuple[int | None, int | None]:
    """(max slots, max usable mem_mib) across a census, or Nones.

    Usable memory is ram_mib minus the node's reserve (the census
    field when slice 1 stamped one, else the same rule
    census_capacity_fields derives it by). A node missing a figure
    contributes nothing to that dimension; an empty census yields
    (None, None) and the never-fits check has no basis to run on.
    """
    max_slots: int | None = None
    max_usable: int | None = None
    for info in census.values():
        if not isinstance(info, dict):
            continue
        slots = info.get("slots")
        if not isinstance(slots, int) or isinstance(slots, bool) \
                or slots < 1:
            cores = info.get("cores")
            if isinstance(cores, int) and not isinstance(cores, bool) \
                    and cores > 0:
                slots = max(1, cores // 2)
            else:
                slots = None
        if slots is not None:
            max_slots = slots if max_slots is None \
                else max(max_slots, slots)
        ram = info.get("ram_mib")
        if isinstance(ram, (int, float)) and not isinstance(ram, bool) \
                and ram > 0:
            reserved = info.get("reserved_mem_mib")
            if not isinstance(reserved, (int, float)) \
                    or isinstance(reserved, bool) or reserved < 0:
                reserved = max(MIN_RESERVED_MEM_MIB,
                               math.ceil(ram * 0.10))
            usable = int(ram) - int(reserved)
            max_usable = usable if max_usable is None \
                else max(max_usable, usable)
    return max_slots, max_usable


def normalize_placement(
    placement: Any,
    census: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate a placement and return the copy submit stores.

    The only rewrite is mem_mib quantization; a placement without
    resources comes back unchanged, so pre-slice specs (including
    the claw's spare shape) are stored exactly as before. When a
    census is supplied, a declaration that can never fit any node in
    it fails here, by name -- the never-fits case dies at the door
    instead of becoming a refusal loop at a node (brief section 4,
    objection 3). The standalone operator CLI mirrors this rule
    inline (it cannot import this package); the tests pin it here.
    """
    _validate_placement(placement, census)
    stored = json.loads(json.dumps(placement))
    resources = stored.get("resources") or {}
    if "mem_mib" in resources:
        resources["mem_mib"] = _quantize_mem_mib(resources["mem_mib"])
    return stored


def offer_projection(spec: Any) -> dict[str, Any] | None:
    """Project one job spec onto its offers record (brief 3.3).

    Exactly {job_id, node, class, cpu_slots, mem_mib, retryable,
    submitted_at} -- the admission-relevant projection, nothing
    else. Undeclared cpu_slots/mem_mib project as None: undeclared
    means exclusive, resolved at admission (slice 3), and the
    projection must not invent a number the spec never declared.
    mem_mib is re-quantized defensively, so a spec written by a
    path that skipped submit normalization still projects the
    accounted figure. A spec without job_id, or with no ``node``
    key at all, is not an offer; a pool spec (slice 4) carries
    ``node: None`` explicitly and projects with node None.
    The job server mirrors this inline in its /offers handler.
    """
    if not isinstance(spec, dict):
        return None
    job_id, node = spec.get("job_id"), spec.get("node")
    if not job_id or "node" not in spec:
        return None
    if node is not None and not isinstance(node, str):
        return None
    placement = spec.get("placement") or {}
    if not isinstance(placement, dict):
        placement = {}
    resources = placement.get("resources") or {}
    if not isinstance(resources, dict):
        resources = {}
    cpu_slots = resources.get("cpu_slots")
    if not isinstance(cpu_slots, int) or isinstance(cpu_slots, bool) \
            or cpu_slots < 1:
        cpu_slots = None
    mem_mib = resources.get("mem_mib")
    if isinstance(mem_mib, int) and not isinstance(mem_mib, bool) \
            and mem_mib > 0:
        mem_mib = _quantize_mem_mib(mem_mib)
    else:
        mem_mib = None
    return {
        "job_id": job_id,
        "node": node,
        "class": placement.get("class", "firm"),
        "cpu_slots": cpu_slots,
        "mem_mib": mem_mib,
        "retryable": placement.get("retryable") is True,
        "submitted_at": spec.get("submitted_at"),
    }


#: Admission (QUEUE V Slice A slice 3, brief sections 3.2/3.4/3.6).
#: The runner is the admission authority: it owns the node's budget
#: and admits by declared accounting plus temperature, never by live
#: load. These pure functions are the arithmetic; the standalone
#: runner implements them inline (it cannot import this package) and
#: the tests pin them here, the spare_yield_due precedent.

#: A node whose temperature cannot be read packs cautiously: its
#: effective slots are capped here and the condition is flagged in
#: telemetry -- neither fail-open at full packing nor silently
#: sidelined (brief section 3.2, rule 3).
UNKNOWN_TEMP_SLOT_CAP = 2

#: Temperature hysteresis: once admission pauses at the ceiling it
#: resumes only at ceiling minus this many degrees, so a node
#: hovering at the ceiling does not flap jobs on and off.
TEMP_HYSTERESIS_C = 5.0

#: Sustained-excursion rule (2026-12-28 temp-ceiling measurement):
#: coretemp DTS legitimately swings 40+ C in 1 s when a burn ends, so
#: a single instantaneous sample at/above the ceiling must NOT pause
#: admission. A pause requires at least this many consecutive
#: at/above-ceiling samples spanning at least TEMP_PAUSE_MIN_SPAN_S.
TEMP_PAUSE_MIN_SAMPLES = 3
TEMP_PAUSE_MIN_SPAN_S = 10.0

#: The runner samples package temperature on this interval inside
#: its temp path (never the 10 s offer poll): aliasing a sub-second
#: DTS signal at 10 s made temp_c a coin flip on bursty job mixes.
TEMP_SAMPLE_INTERVAL_S = 1.0

#: Named fallback source when a node exposes no package sensor:
#: acpitz. There is deliberately no other fallback -- a blind max
#: over every sensor binds the ceiling to whichever device (NIC,
#: nvme, pch, GPU) is warmest, which is wrong in both directions.
TEMP_FALLBACK_SOURCE = "acpitz-fallback"

#: How long the oldest exclusive offer must wait before the node
#: drains for it (brief section 3.4): past this, smaller jobs stop
#: being admitted until the exclusive job runs.
DRAIN_THRESHOLD_S = 120.0


def _valid_slots(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) \
            and value >= 1:
        return value
    return None


#: Dynamic concurrency derating (QUEUE V Slice C slice C4): a node
#: under sustained load or near its thermal ceiling halves its
#: effective budget per step, so admission thins before the node is
#: in trouble; recovery is hysteretic (Dask wait_count shape) so a
#: quiet moment does not instantly re-admit the load that derated.
DERATE_HOT_TICKS = 3
DERATE_CALM_TICKS = 3
DERATE_IDLE_CALM_TICKS = 1
DEFAULT_MAX_DERATE_LEVEL = 6
DERATE_LOAD_HOT_PER_CORE = 1.0
DERATE_LOAD_CALM_PER_CORE = 0.5
DERATE_TEMP_HOT_HEADROOM_C = 10.0
DERATE_TEMP_CALM_HEADROOM_C = 15.0


def max_derate_level(slots_total: Any) -> int:
    """Minimum halvings for ``derated_budget(slots_total, level)`` to hit floor 1.

    INTAKE 2027-01-01 (Batch 1R shards 8/9 never-claim diagnosis): ratcheting
    ``SlotDerateTracker.level`` past the floor level adds zero further slot
    reduction while accumulating unbounded unwind debt (e.g. level 60 -> 90m
    blackout on an 8-slot node whose floor is reached at level 3).
    """
    slots = _valid_slots(slots_total)
    if slots is None or slots <= 1:
        return 0
    level = 0
    cur = slots
    while cur > 1:
        cur = max(1, -(-cur // 2))
        level += 1
    return level


def derated_budget(slots_total: Any, derate_level: Any) -> int:
    """Census budget stepped down by ``derate_level`` halvings.

    Each level halves with ceil (an odd budget keeps its odd slot
    until the next step), floored at 1: a derated node still runs
    serial work, it never vanishes. A malformed level counts as 0
    and a malformed total as 1, like effective_slots.
    """
    slots = _valid_slots(slots_total) or 1
    level = derate_level if isinstance(derate_level, int) \
        and not isinstance(derate_level, bool) and derate_level > 0 else 0
    for _ in range(level):
        slots = max(1, -(-slots // 2))
    return slots


class SlotDerateTracker:
    """Stateful per-node derate tracker (telemetry-tick cadence).

    Feed one sample per telemetry tick. A tick is HOT when
    load-per-core >= DERATE_LOAD_HOT_PER_CORE or the temperature
    headroom is under DERATE_TEMP_HOT_HEADROOM_C; DERATE_HOT_TICKS
    consecutive hot ticks step the level up by one (never one
    spike), capped at ``max_level`` (derived from ``slots_total`` or
    ``DEFAULT_MAX_DERATE_LEVEL``) so a long hot run never accumulates
    phantom unwind debt past the 1-slot floor. A tick is CALM when
    load-per-core is under DERATE_LOAD_CALM_PER_CORE AND headroom is
    at least DERATE_TEMP_CALM_HEADROOM_C; DERATE_CALM_TICKS
    consecutive calm ticks step the level down by one (or
    ``DERATE_IDLE_CALM_TICKS`` when the caller reports ``running=0``,
    so an idle cool node unwinds rapidly instead of blocking fresh
    exclusive shards), ceiling = census (level 0). Any other tick
    (mid load, warm band, unknown signals) resets both streaks and
    changes nothing. This composes with, and never replaces,
    TempPauseTracker: the pause still fires at the ceiling itself.
    The runner mirrors this inline; the tests pin it here.
    """

    def __init__(
        self,
        *,
        max_level: int | None = None,
        slots_total: Any = None,
    ) -> None:
        if (
            isinstance(max_level, int)
            and not isinstance(max_level, bool)
            and max_level >= 0
        ):
            self.max_level = max_level
        elif slots_total is not None:
            self.max_level = max_derate_level(slots_total)
        else:
            self.max_level = DEFAULT_MAX_DERATE_LEVEL
        self.level = 0
        self.hot_streak = 0
        self.calm_streak = 0

    def update(
        self,
        load_per_core: float | None,
        temp_c: float | None,
        temp_ceiling_c: float | None,
        *,
        running: int | None = None,
        slots_total: Any = None,
    ) -> int:
        cap = (
            max_derate_level(slots_total)
            if slots_total is not None
            else self.max_level
        )
        hot = False
        calm = True
        if isinstance(load_per_core, (int, float)) \
                and not isinstance(load_per_core, bool):
            hot = hot or load_per_core >= DERATE_LOAD_HOT_PER_CORE
            calm = calm and load_per_core < DERATE_LOAD_CALM_PER_CORE
        else:
            calm = False
        if temp_c is not None and temp_ceiling_c is not None:
            headroom = float(temp_ceiling_c) - float(temp_c)
            hot = hot or headroom < DERATE_TEMP_HOT_HEADROOM_C
            calm = calm and headroom >= DERATE_TEMP_CALM_HEADROOM_C
        else:
            calm = False
        if hot:
            self.hot_streak += 1
            self.calm_streak = 0
            if self.hot_streak >= DERATE_HOT_TICKS:
                self.level = min(cap, self.level + 1)
                self.hot_streak = 0
        elif calm:
            self.calm_streak += 1
            self.hot_streak = 0
            idle = (
                isinstance(running, int)
                and not isinstance(running, bool)
                and running == 0
            )
            need = DERATE_IDLE_CALM_TICKS if idle else DERATE_CALM_TICKS
            if self.calm_streak >= need and self.level > 0:
                self.level -= 1
                self.calm_streak = 0
        else:
            self.hot_streak = 0
            self.calm_streak = 0
        return self.level

    def budget(self, slots_total: Any) -> int:
        return derated_budget(slots_total, self.level)


def effective_slots(
    slots_total: Any,
    temp_c: float | None,
    derate_level: Any = 0,
) -> int:
    """The slot budget admission may actually spend right now.

    Full ``slots_total`` when the temperature is known; capped at
    UNKNOWN_TEMP_SLOT_CAP when it is not. A malformed total falls
    back to the serial runner's 1 -- a budget must never be invented
    upward. Slice C4: the derated budget (SlotDerateTracker) applies
    beside the unknown-temp cap; the two compose by min, so a node
    that is both blind and loaded gets the smaller budget.
    """
    derated = derated_budget(slots_total, derate_level)
    if temp_c is None:
        return min(derated, UNKNOWN_TEMP_SLOT_CAP)
    return derated


def _sane_temp(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool) \
            and 0.0 < float(value) < 120.0:
        return float(value)
    return None


def select_package_temp(
    hwmon_sensors: Any,
    thermal_zones: Any,
) -> tuple[float | None, str | None]:
    """Pick the admission temperature from enumerated sensors.

    ``hwmon_sensors`` yields (chip_name, label, temp_c) and
    ``thermal_zones`` yields (zone_type, temp_c). The admission
    signal is the CPU package temperature ONLY, for every node
    class: coretemp "Package id 0" first, then the x86_pkg_temp
    thermal zone (the same physical sensor; they agreed exactly on
    every firm node measured 2026-12-28). NIC (ice/mlx5), nvme,
    pch and GPU sensors are excluded -- at idle the old blind max
    was set by a NIC sensor on two of four firm nodes. The only
    fallback when no package sensor exists is the NAMED acpitz
    fallback (TEMP_FALLBACK_SOURCE); never a blind max. Returns
    (temp_c, source) with source None when nothing usable exists.
    """
    package = None
    zone_pkg = None
    acpitz = None
    for name, label, value in hwmon_sensors or ():
        c = _sane_temp(value)
        if c is None:
            continue
        if name == "coretemp" and label == "Package id 0":
            package = c
        elif name == "acpitz" and acpitz is None:
            acpitz = c
    for kind, value in thermal_zones or ():
        c = _sane_temp(value)
        if c is None:
            continue
        if kind == "x86_pkg_temp":
            zone_pkg = c
        elif kind == "acpitz" and acpitz is None:
            acpitz = c
    if package is not None:
        return package, "coretemp-package"
    if zone_pkg is not None:
        return zone_pkg, "x86_pkg_temp"
    if acpitz is not None:
        return acpitz, TEMP_FALLBACK_SOURCE
    return None, None


def read_package_temp_c(
    sysfs_root: str = "/sys",
) -> tuple[float | None, str | None]:
    """Read the package temperature from a sysfs tree.

    Scans hwmon (name / temp*_label / temp*_input) and thermal
    zones (type / temp) under ``sysfs_root`` and applies
    select_package_temp. Returns (None, None) when no package or
    acpitz sensor is readable -- never faked, never a blind max.
    """
    hwmon_sensors = []
    hw_base = os.path.join(sysfs_root, "class", "hwmon")
    try:
        chips = sorted(os.listdir(hw_base))
    except OSError:
        chips = []
    for chip in chips:
        cdir = os.path.join(hw_base, chip)
        try:
            with open(os.path.join(cdir, "name")) as f:
                name = f.read().strip()
        except OSError:
            continue
        try:
            entries = sorted(os.listdir(cdir))
        except OSError:
            continue
        for entry in entries:
            if not (entry.startswith("temp") and entry.endswith("_input")):
                continue
            stem = entry[: -len("_input")]
            label = ""
            try:
                with open(os.path.join(cdir, stem + "_label")) as f:
                    label = f.read().strip()
            except OSError:
                pass
            try:
                with open(os.path.join(cdir, entry)) as f:
                    milli = int(f.read().strip())
            except (OSError, ValueError):
                continue
            hwmon_sensors.append((name, label, milli / 1000.0))
    zones = []
    z_base = os.path.join(sysfs_root, "class", "thermal")
    try:
        zone_dirs = sorted(os.listdir(z_base))
    except OSError:
        zone_dirs = []
    for zd in zone_dirs:
        if not zd.startswith("thermal_zone"):
            continue
        zdir = os.path.join(z_base, zd)
        try:
            with open(os.path.join(zdir, "type")) as f:
                kind = f.read().strip()
            with open(os.path.join(zdir, "temp")) as f:
                milli = int(f.read().strip())
        except (OSError, ValueError):
            continue
        zones.append((kind, milli / 1000.0))
    return select_package_temp(hwmon_sensors, zones)


def temp_pause_update(
    temp_c: float | None,
    temp_ceiling_c: float | None,
    paused: bool,
    *,
    hot_streak: int = 0,
    hot_span_s: float = 0.0,
) -> bool:
    """Advance the temperature pause state by one reading.

    Paused and temp at/below ceiling - TEMP_HYSTERESIS_C resumes.
    Not paused: a pause requires a SUSTAINED excursion -- the
    caller supplies ``hot_streak`` (consecutive samples at/above
    the ceiling including this one) and ``hot_span_s`` (seconds
    from the first of those samples to this one); both
    TEMP_PAUSE_MIN_SAMPLES and TEMP_PAUSE_MIN_SPAN_S must be met.
    A lone spike never pauses. An unknown temp or ceiling keeps
    the current state: the unknown-temp slot cap is the guard
    there, not a pause nobody can clear.
    """
    if temp_c is None or temp_ceiling_c is None:
        return paused
    if paused:
        return temp_c > temp_ceiling_c - TEMP_HYSTERESIS_C
    return temp_c >= temp_ceiling_c \
        and hot_streak >= TEMP_PAUSE_MIN_SAMPLES \
        and hot_span_s >= TEMP_PAUSE_MIN_SPAN_S


class TempPauseTracker:
    """Stateful sustained-excursion tracker for one node.

    Feed it package samples with their timestamps (the runner
    samples at TEMP_SAMPLE_INTERVAL_S); ``update`` returns the
    pause state after that sample. A below-ceiling or unknown
    sample resets the hot streak: sustained means consecutive.
    """

    def __init__(self) -> None:
        self.paused = False
        self.hot_streak = 0
        self.hot_span_s = 0.0
        self._streak = 0
        self._first_hot_s: float | None = None

    def update(
        self,
        temp_c: float | None,
        temp_ceiling_c: float | None,
        now: float,
    ) -> bool:
        if temp_c is None or temp_ceiling_c is None \
                or temp_c < temp_ceiling_c:
            self._streak = 0
            self._first_hot_s = None
        else:
            if self._streak == 0:
                self._first_hot_s = now
            self._streak += 1
        span = 0.0
        if self._first_hot_s is not None:
            span = now - self._first_hot_s
        self.hot_streak = self._streak
        self.hot_span_s = span
        self.paused = temp_pause_update(
            temp_c, temp_ceiling_c, self.paused,
            hot_streak=self._streak, hot_span_s=span)
        return self.paused


def resolve_offer_resources(
    offer: dict[str, Any],
    slots_total: Any,
) -> tuple[int, int, bool]:
    """Resolve one offer to (cpu_slots, mem_mib, exclusive).

    Undeclared cpu_slots means exclusive (brief section 3.1): the
    job consumes the node's whole slot budget, resolved here at
    admission. Undeclared or invalid mem_mib accounts as 0 -- the
    live MemAvailable floor in admission_fits is the backstop for
    jobs that under-declare, and slice 5 probes enforcement.
    """
    total = _valid_slots(slots_total) or 1
    cpu = _valid_slots(offer.get("cpu_slots"))
    exclusive = cpu is None or cpu >= total
    if cpu is None:
        cpu = total
    mem = offer.get("mem_mib")
    if not isinstance(mem, int) or isinstance(mem, bool) or mem < 0:
        mem = 0
    return cpu, mem, exclusive


#: Placement scoring (QUEUE V Slice C slice C1). Telemetry fresher
#: than this (seconds) may contribute a score component; older
#: records contribute nothing -- the pair is scored on census
#: fields alone. Same freshness rule merge_live_telemetry applies
#: to load1 in the claw.
PLACEMENT_TELEMETRY_MAX_AGE_S = 90.0

#: Default spare ceiling for placement_score when the offer does
#: not declare one (the claw's DEFAULT_SPARE_MAX_LOAD_PER_CORE).
DEFAULT_SPARE_MAX_LOAD_PER_CORE = 0.5


def placement_score(
    offer: dict[str, Any],
    node: str,
    census_entry: dict[str, Any] | None,
    telemetry_entry: dict[str, Any] | None,
    now: float,
) -> tuple[bool, str | None, tuple | None]:
    """Score one (job, node) pair: the shared Slice C contract.

    Returns (feasible, rejection, score). Feasibility is the landed
    rule set, each refusal named exactly as choose_node has always
    named it: policy allowing the class, node not draining, the
    spare gate on fresh telemetry, declared fit (cpu_slots vs free
    slots, mem_mib vs usable memory); a fresh temperature at/above
    the census ceiling is infeasible, never merely a bad score.

    A feasible pair's score is the deterministic tuple, compared
    lexicographically: (temp_band, best_fit_slots, load_per_core,
    mem_avail_pct desc, name). temp_band: 0 comfortable (headroom
    >= 10 C), 1 warm, 2 unknown temperature (eligible only under
    the unknown-temp slot cap; never preferred over known-temp).
    best_fit_slots is free slots after placing (undeclared
    cpu_slots = exclusive, per resolve_offer_resources).
    load_per_core is fresh load1 / cores, else census load, else
    inf (last-but-finite). The memory component is negated live
    mem_avail_pct (tuple stays ascending); no fresh figure sorts
    below any node with one. Stale telemetry (>90 s) contributes
    no component at all.
    """
    if not isinstance(offer, dict):
        offer = {}
    placement = offer.get("placement")
    if not isinstance(placement, dict):
        placement = {}
    resources = placement.get("resources")
    if not isinstance(resources, dict):
        resources = {}
    job_class = offer.get("class") or placement.get("class") or "firm"

    def _declared(key: str) -> int | None:
        value = offer.get(key, resources.get(key))
        if isinstance(value, int) and not isinstance(value, bool) \
                and value >= 1:
            return value
        return None

    cpu_decl = _declared("cpu_slots")
    mem_decl = _declared("mem_mib")
    entry = census_entry if isinstance(census_entry, dict) else {}
    cores = entry.get("cores")
    if not isinstance(cores, int) or isinstance(cores, bool) \
            or cores < 0:
        cores = 0
    ram = entry.get("ram_mib")
    if not isinstance(ram, (int, float)) or isinstance(ram, bool) \
            or ram < 0:
        ram = 0
    # Fresh live telemetry, under the landed freshness rule. A
    # merged census entry's ``live`` sub-dict stands in when the
    # caller did not pass the raw record separately.
    tel = telemetry_entry
    if not isinstance(tel, dict):
        live = entry.get("live")
        tel = live if isinstance(live, dict) else None
    fresh = False
    sig: dict[str, Any] = telemetry_signal(None)
    if tel is not None:
        ts = tel.get("ts")
        if isinstance(ts, (int, float)) and not isinstance(ts, bool) \
                and now - float(ts) <= PLACEMENT_TELEMETRY_MAX_AGE_S:
            fresh = True
            sig = telemetry_signal(tel)
    temp_c = sig["temp_c"] if fresh else None
    slots_total = _valid_slots(entry.get("slots"))
    if slots_total is None:
        slots_total = max(1, cores // 2) if cores else 1
    budget = effective_slots(slots_total, temp_c)
    slots_used = sig["slots_used"] or 0 if fresh else 0
    free_slots = budget - slots_used
    # Feasibility, in choose_node's historical order.
    if job_class not in JOB_CLASSES:
        return False, f"{node}: unknown job class {job_class!r}", None
    policy = node_policy_for(node, {node: entry})
    if not policy_allows_class(policy, job_class):
        if policy == "none":
            rejection = f"{node}: node_policy=none (donor opted out)"
        elif policy == "spare-only":
            rejection = (f"{node}: node_policy=spare-only rejects "
                         f"class {job_class!r}")
        else:
            rejection = f"{node}: unknown node_policy {policy!r}"
        return False, rejection, None
    if fresh and sig["draining"]:
        return False, f"{node}: node is draining (drain in progress)", None
    if job_class == "spare":
        ceiling_spare = offer.get("spare_max_load_per_core")
        if ceiling_spare is None:
            spare_cfg = offer.get("spare") or placement.get("spare") or {}
            if isinstance(spare_cfg, dict):
                ceiling_spare = spare_cfg.get("max_load_per_core")
        ceiling_spare = float(ceiling_spare) \
            if isinstance(ceiling_spare, (int, float)) \
            and not isinstance(ceiling_spare, bool) \
            else DEFAULT_SPARE_MAX_LOAD_PER_CORE
        if not fresh:
            return False, (
                f"{node}: spare requires fresh telemetry; "
                "no fresh telemetry for this node"), None
        load1 = tel.get("load1") if tel else None
        if not isinstance(load1, (int, float)) \
                or isinstance(load1, bool) or not cores:
            return False, (
                f"{node}: spare requires live load1; telemetry "
                "carries none"), None
        live_lpc = float(load1) / float(cores)
        if live_lpc >= ceiling_spare:
            return False, (
                f"{node}: spare ceiling exceeded: live "
                f"load-per-core {live_lpc:.3f} >= {ceiling_spare}"), None
    if cpu_decl is not None and cpu_decl > free_slots:
        return False, (
            f"{node}: declared cpu_slots {cpu_decl} > free "
            f"slots {free_slots} (slots {budget}, "
            f"slots_used {slots_used})"), None
    if mem_decl is not None:
        reserved = entry.get("reserved_mem_mib")
        if not isinstance(reserved, (int, float)) \
                or isinstance(reserved, bool) or reserved < 0:
            reserved = max(MIN_RESERVED_MEM_MIB,
                           math.ceil(ram * 0.10)) if ram else 0
        usable = int(ram) - int(reserved)
        if mem_decl > usable:
            return False, (
                f"{node}: declared mem_mib {mem_decl} > usable "
                f"mem_mib {usable} (ram_mib {ram}, "
                f"reserved_mem_mib {int(reserved)})"), None
    ceiling_c = entry.get("temp_ceiling_c")
    if not isinstance(ceiling_c, (int, float)) \
            or isinstance(ceiling_c, bool):
        ceiling_c = DEFAULT_TEMP_CEILING_C
    headroom = None
    if temp_c is not None:
        headroom = float(ceiling_c) - float(temp_c)
        if headroom <= 0:
            return False, (
                f"{node}: temp_c {temp_c} at/above ceiling "
                f"{ceiling_c} (no temp headroom)"), None
    # Score components.
    if temp_c is None:
        temp_band = 2
    elif headroom is not None and headroom >= 10.0:
        temp_band = 0
    else:
        temp_band = 1
    cpu_resolved, _mem, _exclusive = resolve_offer_resources(
        {"cpu_slots": cpu_decl, "mem_mib": mem_decl}, budget)
    best_fit_slots = free_slots - cpu_resolved
    load_per_core = float("inf")
    load1 = tel.get("load1") if fresh and tel else None
    if isinstance(load1, (int, float)) and not isinstance(load1, bool) \
            and cores:
        load_per_core = float(load1) / float(cores)
    else:
        census_load = (entry.get("metrics") or {}).get("cpu_load")
        if isinstance(census_load, (int, float)) \
                and not isinstance(census_load, bool) and cores:
            load_per_core = float(census_load) / float(cores)
    mem_component = float("inf")
    if fresh and tel is not None:
        mem_pct = tel.get("mem_avail_pct")
        if isinstance(mem_pct, (int, float)) \
                and not isinstance(mem_pct, bool):
            mem_component = -float(mem_pct)
    score = (temp_band, best_fit_slots, load_per_core, mem_component,
             node)
    return True, None, score


#: Steering (QUEUE V Slice C slice C2). The server routing pass
#: steers a pending POOL job toward its best-scoring node for a
#: short claim window from submission; past the window -- or at
#: once, if the preferred node stops being feasible -- every
#: feasible node may claim it. Steering never applies past the
#: aging bound, permanently for that submission, and never to an
#: addressed job (an address is the submitter's own routing).
STEERING_WINDOW_S = 20.0
STEERING_MAX_PENDING_AGE_S = 120.0


def _score_components(score: tuple) -> dict[str, Any]:
    """Name a placement_score tuple's components for the record."""
    band, best_fit, load, mem_comp, name = score
    return {
        "temp_band": band,
        "best_fit_slots": best_fit,
        "load_per_core": None if load == float("inf") else load,
        "mem_avail_pct": None if mem_comp == float("inf") else -mem_comp,
        "name": name,
    }


def _node_seen_fresh(seen: Any, node: str, now: float) -> bool:
    if not isinstance(seen, dict):
        return False
    ts = seen.get(node)
    return isinstance(ts, (int, float)) and not isinstance(ts, bool) \
        and now - float(ts) <= HEALTHY_NODE_WINDOW_S


def compute_routing(
    offer: dict[str, Any],
    census: dict[str, Any] | None,
    telemetry: dict[str, Any] | None,
    seen: dict[str, Any] | None,
    now: float,
) -> dict[str, Any] | None:
    """The routing record for one pending POOL job, or None.

    Scores every healthy (seen-fresh) census node with
    placement_score and records the best feasible node as
    ``preferred`` plus the runner-up: exactly {preferred, score,
    runner_up, computed_at, components}, score as a list (JSON
    shape) and components naming the winner's tuple parts.
    Addressed jobs are never steered and get no record; a job no
    healthy node can feasibly take gets none either.
    """
    if not isinstance(offer, dict) or offer.get("node") is not None:
        return None
    census = census if isinstance(census, dict) else {}
    telemetry = telemetry if isinstance(telemetry, dict) else {}
    scored: list[tuple] = []
    for node in sorted(census):
        if not _node_seen_fresh(seen, node, now):
            continue
        feasible, _rej, score = placement_score(
            offer, node, census.get(node), telemetry.get(node), now)
        if feasible and score is not None:
            scored.append(score)
    if not scored:
        return None
    scored.sort()
    best = scored[0]
    runner_up = scored[1][-1] if len(scored) > 1 else None
    return {
        "preferred": best[-1],
        "score": list(best),
        "runner_up": runner_up,
        "computed_at": float(now),
        "components": _score_components(best),
    }


def _preferred_viable(
    offer: dict[str, Any],
    preferred: str,
    census: dict[str, Any],
    telemetry: dict[str, Any],
    seen: dict[str, Any] | None,
    now: float,
) -> bool:
    """True while the preferred node could still claim the job:
    seen-fresh and feasible under placement_score right now (which
    refuses draining and at/above-ceiling nodes by name)."""
    if not _node_seen_fresh(seen, preferred, now):
        return False
    feasible, _rej, _score = placement_score(
        offer, preferred, census.get(preferred),
        telemetry.get(preferred), now)
    return feasible


def steering_refusal(
    offer: dict[str, Any],
    record: dict[str, Any] | None,
    node: str,
    census: dict[str, Any] | None = None,
    telemetry: dict[str, Any] | None = None,
    seen: dict[str, Any] | None = None,
    now: float | None = None,
) -> str | None:
    """``STEERED-TO-<preferred>`` when ``node`` may not claim yet.

    All of: the job is a pool job with a routing record naming a
    different preferred node; now is inside the steering window
    (submitted_at + STEERING_WINDOW_S); the job's pending age is
    under STEERING_MAX_PENDING_AGE_S (the aging escape); and the
    preferred node is still viable. Any failure opens the job to
    every feasible node at once. Addressed jobs: always None.
    """
    if not isinstance(offer, dict) or offer.get("node") is not None:
        return None
    if not isinstance(record, dict):
        return None
    preferred = record.get("preferred")
    if not isinstance(preferred, str) or not preferred \
            or preferred == node:
        return None
    submitted = offer.get("submitted_at")
    if not isinstance(submitted, (int, float)) \
            or isinstance(submitted, bool):
        return None
    if now is None:
        now = time.time()
    if now >= float(submitted) + STEERING_WINDOW_S:
        return None
    if now - float(submitted) >= STEERING_MAX_PENDING_AGE_S:
        return None
    census = census if isinstance(census, dict) else {}
    telemetry = telemetry if isinstance(telemetry, dict) else {}
    if not _preferred_viable(offer, preferred, census, telemetry,
                             seen, now):
        return None
    return f"STEERED-TO-{preferred}"


def steered_until(
    offer: dict[str, Any],
    record: dict[str, Any] | None,
    node: str,
    census: dict[str, Any] | None = None,
    telemetry: dict[str, Any] | None = None,
    seen: dict[str, Any] | None = None,
    now: float | None = None,
) -> float | None:
    """The steered_until timestamp an /offers line carries for a
    non-preferred node, or None when the job is open to it."""
    if steering_refusal(offer, record, node, census, telemetry,
                        seen, now) is None:
        return None
    return float(offer["submitted_at"]) + STEERING_WINDOW_S


def admission_fits(
    running: list[tuple[int, int]],
    offer: dict[str, Any],
    *,
    slots_total: Any,
    ram_mib: float | None,
    reserved_mem_mib: float | None,
    mem_available_mib: float | None,
    temp_c: float | None,
    temp_ceiling_c: float | None,
    temp_paused: bool,
    temp_hot_streak: int = 0,
    temp_hot_span_s: float = 0.0,
    derate_level: int = 0,
) -> tuple[bool, str | None, bool]:
    """Decide one candidate against the node's current budget.

    ``running`` is the (cpu_slots, mem_mib) of jobs already admitted.
    Returns (fits, reason, temp_paused): reason names the dimension
    that refused ("temp", "slots", "memory", "memory-floor") or is
    None when the job fits; temp_paused is the pause state after
    this reading, which the caller keeps for hysteresis. Checks run
    in brief order: temperature (a hot node admits nothing, not even
    "for progress"), slots by declared sum against the effective
    budget, declared memory sum against ram minus reserve, and the
    live MemAvailable floor as a veto on the candidate alone.
    """
    paused = temp_pause_update(temp_c, temp_ceiling_c, temp_paused,
                               hot_streak=temp_hot_streak,
                               hot_span_s=temp_hot_span_s)
    if paused:
        return False, "temp", paused
    cpu, mem, _exclusive = resolve_offer_resources(offer, slots_total)
    budget = effective_slots(slots_total, temp_c,
                             derate_level=derate_level)
    if sum(c for c, _m in running) + cpu > budget:
        return False, "slots", paused
    reserve = reserved_mem_mib or 0
    if ram_mib:
        if sum(m for _c, m in running) + mem > ram_mib - reserve:
            return False, "memory", paused
    if mem > 0 and mem_available_mib is not None:
        if mem > mem_available_mib - reserve:
            return False, "memory-floor", paused
    return True, None, paused


def drain_due(
    offers: list[dict[str, Any]],
    now: float,
    *,
    slots_total: Any,
    threshold_s: float = DRAIN_THRESHOLD_S,
    first_seen: dict[str, float] | None = None,
) -> bool:
    """True when the node must drain for its oldest offer.

    Only the oldest pending offer can trigger a drain, and only if
    it is exclusive and has waited at least ``threshold_s``: while
    draining, the runner admits no smaller job, so running work
    finishes, slots free, and the exclusive job runs instead of
    starving under a trickle of small declared jobs (brief 3.4).

    The wait is measured on ONE clock. ``first_seen`` maps job_id to
    when this observer first saw the offer pending, in the same
    clock as ``now``; when it names the oldest offer, it wins.
    ``submitted_at`` is stamped by the submitter on another machine
    and fleet clocks are unsynced (the server derives telemetry
    rates on its own receipt clock for the same reason), so a
    cross-clock subtraction can be hours wrong in either direction
    -- observed live 2026-12-28: a node one hour behind the
    submitter never saw its drain come due. Without a first_seen
    entry the wait is taken from submitted_at, which is only sound
    when submitter and observer share a clock.
    """
    if not offers:
        return False
    oldest = offers[0]
    _cpu, _mem, exclusive = resolve_offer_resources(oldest, slots_total)
    if not exclusive:
        return False
    seen_at = (first_seen or {}).get(oldest.get("job_id"))
    if not isinstance(seen_at, (int, float)) \
            or isinstance(seen_at, bool):
        seen_at = oldest.get("submitted_at")
    if not isinstance(seen_at, (int, float)) \
            or isinstance(seen_at, bool):
        return False
    return now - seen_at >= threshold_s


#: Memory enforcement (QUEUE V Slice A slice 5b). The slice-5 probe
#: adopted systemd-run --user --scope with MemoryMax=<declared MiB>
#: and MemorySwapMax=0: the kernel OOM-killed a 512 MiB-declared
#: liar at exactly its cap (MemoryPeak 536,870,912 B), the whole
#: fork tree died with the scope, neighbours and the runner were
#: unharmed, and legitimate jobs passed at baseline speed.
#: RLIMIT_AS was rejected: a fork-liar escaped it entirely.
#: The standalone runner implements these rules inline (it cannot
#: import this package); the tests pin them here.
MEMORY_FAIL_REASON = "memory_max_exceeded"

#: The scope Result value that means the kernel OOM killer fired
#: inside the scope. The child exit code must NEVER be used for
#: this: scope teardown surfaced 143 (TERM) in the probe and -9
#: (KILL) in the build re-probe for the same kill.
MEMORY_SCOPE_OOM_RESULT = "oom-kill"


def declared_mem_mib(spec: Any) -> int | None:
    """The job's declared memory from its spec, or None.

    Reads placement.resources.mem_mib (slice 2 vocabulary) and
    re-quantizes defensively, like offer_projection. An absent or
    invalid declaration is None: the job runs unwrapped, exactly
    as before this slice.
    """
    if not isinstance(spec, dict):
        return None
    placement = spec.get("placement") or {}
    if not isinstance(placement, dict):
        return None
    resources = placement.get("resources") or {}
    if not isinstance(resources, dict):
        return None
    mem_mib = resources.get("mem_mib")
    if isinstance(mem_mib, int) and not isinstance(mem_mib, bool) \
            and mem_mib > 0:
        return _quantize_mem_mib(mem_mib)
    return None


def memory_scope_unit(job_id: Any) -> str:
    """Deterministic systemd scope unit name (without .scope).

    Sanitized to unit-name characters and bounded in length; the
    name is how the runner asks systemd for the scope's Result
    after the job ends.
    """
    raw = re.sub(r"[^A-Za-z0-9_.-]+", "-", str(job_id or "job"))
    return ("fleet-job-" + raw)[:80]


def memory_wrap_argv(
    argv: Any,
    mem_mib: Any,
    unit: str | None = None,
) -> list[str]:
    """Wrap argv in the adopted memory scope, or return it as-is.

    A job with no valid memory declaration gets its argv back
    unchanged -- byte-identical behaviour to before this slice.
    """
    argv = [str(a) for a in (argv or [])]
    if not isinstance(mem_mib, int) or isinstance(mem_mib, bool) \
            or mem_mib < 1:
        return argv
    return [
        "systemd-run", "--user", "--scope",
        "--unit=" + (unit or memory_scope_unit(None)),
        "-p", "MemoryMax=%dM" % mem_mib,
        "-p", "MemorySwapMax=0",
        "--",
    ] + argv


def parse_scope_result(show_output: Any) -> str | None:
    """The Result= value from `systemctl --user show` output."""
    if not isinstance(show_output, str):
        return None
    for line in show_output.splitlines():
        if line.startswith("Result="):
            return line[len("Result="):].strip() or None
    return None


def memory_scope_failure(
    scope_result: Any,
    mem_mib: Any,
) -> dict[str, Any] | None:
    """Map a finished scope's Result to a named job failure.

    Only an oom-kill Result on a memory-declared job maps, to
    {fail_reason: memory_max_exceeded, scope_result, mem_mib} --
    the additive result.json fields the runner stamps. Every
    other result (success, exit-code, signal, timeout, unreadable)
    is the job's ordinary outcome, not this failure.
    """
    if scope_result != MEMORY_SCOPE_OOM_RESULT:
        return None
    if not isinstance(mem_mib, int) or isinstance(mem_mib, bool) \
            or mem_mib < 1:
        return None
    return {
        "fail_reason": MEMORY_FAIL_REASON,
        "scope_result": MEMORY_SCOPE_OOM_RESULT,
        "mem_mib": mem_mib,
    }


#: Claim lease + fencing (QUEUE V Slice A slice 6, brief sections
#: 2.3/2.4/3.5). A claim is a lease, not a possession: claimed.json
#: carries ``attempt`` (starts at 1) and ``lease_expires_at``; the
#: runner heartbeats to extend the lease; the dispatcher/CLI sweeper
#: returns an expired retryable job to pending and marks an expired
#: non-retryable (or attempt-exhausted) job ``lost`` -- at lease
#: expiry, not at the old timeout+600 silence rule, which stranded
#: claims forever when the server had processed a claim the runner
#: never saw complete (slice-3 live test: 3 RemoteDisconnected, one
#: job stranded in claimed/). Attempt fencing closes the other
#: half: a result posted for a superseded attempt is rejected BY
#: NAME, because a partitioned-but-alive runner's late result must
#: not overwrite its replacement's run. The standalone server,
#: runner, and operator CLI implement these rules inline (they
#: cannot import this package); the tests pin them here.
LEASE_DURATION_S = 180.0

#: A retryable job is claimed at most this many times; the lease
#: expiry of the last attempt marks it lost, by name.
MAX_ATTEMPTS = 3

#: A node not seen (runner poll) within this window is stale for
#: reroute purposes (B1): the same 120s window healthy_nodes uses.
HEALTHY_NODE_WINDOW_S = 120.0


def node_down_nodes(
    seen: Any,
    now: float,
    window_s: float = HEALTHY_NODE_WINDOW_S,
) -> dict[str, float | None]:
    """B2 (G4): nodes declared down from seen.json staleness.

    Pure function over the seen mapping {node: last-poll epoch}.
    A node is down when its age exceeds ``window_s`` (the same
    120 s healthy window reroute uses, named once as
    HEALTHY_NODE_WINDOW_S) or its timestamp is malformed (age
    None: no trustworthy poll was ever recorded). Returns
    {node: seen_age_s-or-None} for down nodes only. A node absent
    from ``seen`` cannot be declared from this mapping alone --
    the sweep attributes never-seen claimed nodes itself (their
    claiming node has no seen entry at all).
    """
    if not isinstance(seen, dict):
        return {}
    down: dict[str, float | None] = {}
    for name, ts in seen.items():
        if not isinstance(name, str) or not name:
            continue
        if isinstance(ts, (int, float)) and not isinstance(ts, bool):
            age = float(now) - float(ts)
            if age > window_s:
                down[name] = age
        else:
            down[name] = None
    return down


def incident_record(
    node: str,
    declared_at: float,
    seen_age_s: float | None,
    jobs: list[dict[str, Any]],
) -> dict[str, Any]:
    """B2 (G7): one persistent incident record for a node-down.

    Shape {node, declared_at, evidence: {seen_age_s}, jobs:
    [{job_id, action, attempt}]} -- one record per incident (per
    node per sweep that lost/rerouted its jobs), not per job.
    """
    return {
        "node": node,
        "declared_at": float(declared_at),
        "evidence": {"seen_age_s": seen_age_s},
        "jobs": [
            {"job_id": j.get("job_id"), "action": j.get("action"),
             "attempt": j.get("attempt")}
            for j in jobs
        ],
    }


def sweep_rollup(
    actions: list[dict[str, Any]],
    down: dict[str, float | None],
) -> dict[str, list[dict[str, Any]]]:
    """B2: group sweep actions by the down node they belong to.

    An action belongs to a node via its ``node`` (the claiming /
    addressed node recorded by sweep_one) or ``rerouted_from``.
    Actions for nodes not in ``down`` are excluded.
    """
    rollup: dict[str, list[dict[str, Any]]] = {}
    for action in actions:
        node = action.get("rerouted_from") or action.get("node")
        if isinstance(node, str) and node in down:
            rollup.setdefault(node, []).append(action)
    return rollup


def spec_retryable(spec: Any) -> bool:
    """True when the job's spec declares itself retryable.

    Retryability is the job's own declaration (placement.retryable,
    slice 2 vocabulary); absent or mistyped is False -- a job that
    did not declare itself safe to rerun is never rerun by the
    channel (brief section 2.3: our argv jobs are not generally
    idempotent, so HTCondor's rerun-on-vacate does not transfer).
    """
    if not isinstance(spec, dict):
        return False
    placement = spec.get("placement") or {}
    if not isinstance(placement, dict):
        return False
    return placement.get("retryable") is True


#: Shed reasons (QUEUE V Slice B B3, G3): a closed enum. "thermal"
#: and "pressure" are the opt-in triggers a job declares in
#: placement.shed.on; "spare-yield" and "operator" are reasons the
#: channel itself produces (spare-yield reroutes a declared spare
#: job through the shed verb, G6; operator is B4's drain).
SHED_REASONS = frozenset({"thermal", "pressure", "spare-yield", "operator",
                          "operator-deadline"})

#: Triggers a job may opt into via placement.shed.on.
SHED_TRIGGERS = frozenset({"thermal", "pressure"})

#: A thermal shed requires the job to have run at least this long:
#: a job admitted before an excursion must not shed-loop instantly.
SHED_GRACE_S = 60.0


def shed_declared(spec: Any) -> list[str]:
    """The job's declared shed triggers (placement.shed.on).

    Absent or malformed shed declaration reads as [] -- never shed
    voluntarily; that is today's behaviour for undeclared jobs.
    """
    if not isinstance(spec, dict):
        return []
    placement = spec.get("placement") or {}
    if not isinstance(placement, dict):
        return []
    shed = placement.get("shed")
    if not isinstance(shed, dict):
        return []
    on = shed.get("on")
    if not isinstance(on, list):
        return []
    return [v for v in on if isinstance(v, str)]


def shed_rejection(spec: Any, reason: Any) -> str | None:
    """By-name rejection of a shed request, or None when it stands.

    A shed that loses the run is a contradiction: only a retryable
    job that declared placement.shed may be shed, and only for a
    reason in the closed enum. "thermal"/"pressure" must also be
    declared triggers; "spare-yield"/"operator" are channel
    reasons, available to any shed-declared retryable job.
    """
    job_id = spec.get("job_id") if isinstance(spec, dict) else None
    if reason not in SHED_REASONS:
        return (f"SHED-REJECTED job={job_id} reason={reason!r} "
                f"unknown shed reason (known: {sorted(SHED_REASONS)})")
    if not spec_retryable(spec):
        return (f"SHED-REJECTED job={job_id} reason={reason} "
                f"job not retryable (placement.retryable is not true)")
    if reason == "operator-deadline":
        # B4: the drain deadline is the operator's explicit
        # override -- a retryable job sheds at the deadline even
        # when it never declared placement.shed.
        return None
    on = shed_declared(spec)
    if not on:
        return (f"SHED-REJECTED job={job_id} reason={reason} "
                f"placement.shed not declared")
    if reason in SHED_TRIGGERS and reason not in on:
        return (f"SHED-REJECTED job={job_id} reason={reason} "
                f"not declared in placement.shed.on {on}")
    return None


def thermal_shed_due(
    temp_paused: bool,
    job_started_at: float | None,
    now: float,
    grace_s: float = SHED_GRACE_S,
) -> bool:
    """True when a running job must shed for heat (B3, G5).

    Requires the TempPauseTracker to ALREADY be paused (a sustained
    package-temp excursion, never a single spike and never a blind
    max) AND the job to have run at least ``grace_s``.
    """
    if not temp_paused or job_started_at is None:
        return False
    return (float(now) - float(job_started_at)) >= grace_s


def pressure_shed_due(
    mem_available_samples_mib: list[float],
    floor_mib: float | None,
    *,
    consecutive: int = 2,
) -> bool:
    """True when memory pressure must shed a running job (B3, G5).

    MemAvailable below the reserve floor on ``consecutive`` back-to-
    back telemetry ticks (the spare_yield_due shape): one low sample
    is a spike, not pressure.
    """
    if floor_mib is None or consecutive < 1:
        return False
    if len(mem_available_samples_mib) < consecutive:
        return False
    return all(v < floor_mib
               for v in mem_available_samples_mib[-consecutive:])


def drain_record(
    node: str,
    now: float,
    deadline_s: float,
) -> dict[str, Any]:
    """B4 (G3): one whole-node drain record (drains/<node>.json).

    Shape {node, started_at, deadline_s, deadline_at, status,
    left_behind}: status "draining" while the drain stands and
    "closed" once the runner reports the deadline outcome;
    left_behind names the non-retryable jobs still running at the
    deadline (reported, never silently killed).
    """
    return {
        "node": node,
        "started_at": float(now),
        "deadline_s": float(deadline_s),
        "deadline_at": float(now) + float(deadline_s),
        "status": "draining",
        "left_behind": None,
    }


def node_draining(record: Any) -> bool:
    """True when a drain record stands for a node (B4).

    This is the NEW node_draining signal: the telemetry field
    ``draining`` is the slice-3 exclusive-job admission drain and
    is a different thing -- the two are never conflated.
    """
    return isinstance(record, dict) and record.get("status") == "draining"


def drain_action_for_job(spec: Any, phase: str) -> str:
    """What a drain does to one running job, per phase (B4).

    Immediate phase (Nomad batch semantics): a retryable job that
    declared placement.shed sheds at once with reason "operator";
    everything else is left to finish. Deadline phase: every
    remaining retryable job sheds regardless of declaration with
    reason "operator-deadline"; a non-retryable job is
    "left-behind" -- reported in the drain record, never killed.
    """
    if phase == "immediate":
        if spec_retryable(spec) and shed_declared(spec):
            return "shed-operator"
        return "finish"
    if phase == "deadline":
        if spec_retryable(spec):
            return "shed-operator-deadline"
        return "left-behind"
    raise ValueError(f"unknown drain phase: {phase!r}")


def _valid_attempt(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) \
            and value >= 1:
        return value
    return None


def _valid_ts(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return None


def claim_record(
    node: str,
    now: float,
    attempt: int = 1,
    lease_s: float = LEASE_DURATION_S,
) -> dict[str, Any]:
    """The claimed.json a fresh claim writes (server mirror).

    ``attempt`` is the claim's fencing token: it starts at 1 and
    increments on every lease-expiry requeue, and result posts must
    carry it. ``lease_expires_at`` is on the SERVER's clock (the
    claim is written server-side; fleet node clocks are unsynced
    and no lease arithmetic may read them).
    """
    return {
        "node": node,
        "claimed_at": float(now),
        "attempt": _valid_attempt(attempt) or 1,
        "lease_expires_at": float(now) + float(lease_s),
    }


def lease_deadline(claimed_info: Any) -> float | None:
    """When the claim in ``claimed_info`` expires, or None.

    The stamped ``lease_expires_at`` wins. A legacy record without
    one (claimed before slice 6) falls back to claimed_at +
    LEASE_DURATION_S: pre-lease claims get one lease's grace from
    their claim, not the old timeout+600 silence. A record with
    neither timestamp has no deadline a sweeper may act on.
    """
    if not isinstance(claimed_info, dict):
        return None
    expires = _valid_ts(claimed_info.get("lease_expires_at"))
    if expires is not None:
        return expires
    claimed_at = _valid_ts(claimed_info.get("claimed_at"))
    if claimed_at is not None:
        return claimed_at + LEASE_DURATION_S
    return None


def lease_expired(claimed_info: Any, now: float) -> bool:
    """True when the claim's lease deadline has passed by ``now``."""
    deadline = lease_deadline(claimed_info)
    return deadline is not None and now > deadline


def heartbeat_extension(
    claimed_info: Any,
    now: float,
    lease_s: float = LEASE_DURATION_S,
) -> dict[str, Any] | None:
    """claimed.json after a heartbeat at ``now``, or None.

    A heartbeat extends the lease to now + lease_s and preserves
    every other field (node, claimed_at, attempt). A record that is
    not a dict has no lease to extend.
    """
    if not isinstance(claimed_info, dict):
        return None
    updated = dict(claimed_info)
    updated["lease_expires_at"] = float(now) + float(lease_s)
    return updated


def sweep_decision(
    spec: Any,
    claimed_info: Any,
    now: float,
) -> dict[str, Any]:
    """What the sweeper does with one claimed job at ``now``.

    Returns {action, attempt, next_attempt, reason}: ``none`` while
    the lease lives; ``requeue`` when the lease expired, the job
    declared itself retryable, and attempts remain (the job returns
    to pending and its next claim is attempt+1); ``lost`` when the
    lease expired and the job is not retryable, or its attempts are
    exhausted at MAX_ATTEMPTS. The reason names the cause so a lost
    job is a named loss, never a silent hole.
    """
    attempt = _valid_attempt(
        (claimed_info or {}).get("attempt")
        if isinstance(claimed_info, dict) else None) or 1
    if not lease_expired(claimed_info, now):
        return {"action": "none", "attempt": attempt,
                "next_attempt": attempt, "reason": "lease live"}
    if spec_retryable(spec) and attempt < MAX_ATTEMPTS:
        return {"action": "requeue", "attempt": attempt,
                "next_attempt": attempt + 1,
                "reason": "lease expired; retryable job requeued"}
    if spec_retryable(spec):
        reason = ("lease expired; attempts exhausted "
                  f"({attempt}/{MAX_ATTEMPTS})")
    else:
        reason = "lease expired; job not retryable"
    return {"action": "lost", "attempt": attempt,
            "next_attempt": attempt, "reason": reason}


def reroute_decision(
    spec: Any,
    claimed_info: Any,
    node_seen_age_s: float | None,
    now: float,
) -> dict[str, Any]:
    """B1 reroute decision for one claimed job at ``now``.

    Returns {action, attempt, next_attempt, reason, rerouted_from,
    reroute_reason} where action is one of ``none``,
    ``requeue-same``, ``requeue-pool`` or ``lost``:

    - lease live -> ``none``; non-retryable / attempts exhausted ->
      ``lost`` (exactly sweep_decision's named losses).
    - expired retryable POOL job -> ``requeue-pool`` (already pool,
      spec unchanged, rerouted_from None).
    - expired retryable ADDRESSED job whose node is seen-stale
      (age > HEALTHY_NODE_WINDOW_S, or never seen / age None) ->
      ``requeue-pool`` with rerouted_from=<addressed node>: the
      pending spec is rewritten to pool so any eligible node may
      claim it (gap G2).
    - expired retryable ADDRESSED job whose node is alive (age
      <= window) -> ``requeue-same``: a partitioned runner on a
      live node; the job requeues addressed and fencing covers
      the zombie attempt.
    """
    base = sweep_decision(spec, claimed_info, now)
    out = {"action": base["action"], "attempt": base["attempt"],
           "next_attempt": base["next_attempt"],
           "reason": base["reason"],
           "rerouted_from": None, "reroute_reason": None}
    if base["action"] != "requeue":
        return out
    addressed = spec.get("node") if isinstance(spec, dict) else None
    if not isinstance(addressed, str) or not addressed:
        out["action"] = "requeue-pool"
        return out
    stale = node_seen_age_s is None or node_seen_age_s > HEALTHY_NODE_WINDOW_S
    if stale:
        reason = ("lease expired; addressed node %s seen stale; "
                  "rerouted to pool" % addressed)
        out.update({"action": "requeue-pool", "reason": reason,
                    "rerouted_from": addressed,
                    "reroute_reason": reason})
        return out
    out.update({"action": "requeue-same",
                "reason": ("lease expired; retryable job requeued "
                           "addressed; node alive")})
    return out


def stale_attempt_error(
    job_id: Any,
    claimed_attempt: Any,
    posted_attempt: Any,
) -> str:
    """The by-name rejection of a superseded attempt's result post.

    Names the job and both attempts: a fencing rejection the caller
    can act on (its claim was requeued and reclaimed) rather than a
    bare refusal.
    """
    return (f"STALE-ATTEMPT job={job_id} attempt={posted_attempt} "
            f"superseded by attempt={_valid_attempt(claimed_attempt) or 1}")


def attempt_accepted(
    claimed_attempt: Any,
    posted_attempt: Any,
) -> tuple[bool, str | None]:
    """Fence one result post: (accepted, rejection-or-None).

    The claimed attempt is the only attempt whose result may land.
    A post carrying a different attempt is rejected with
    stale_attempt_error's by-name message (the caller supplies the
    job id via that function; here the pair is returned so the
    server mirror can format it). A post carrying NO attempt (a
    pre-slice-6 runner, mid-rollout) is accepted: fencing binds
    attempts that declare themselves, and a rollout must not strand
    results from runners that have not restarted yet. An invalid
    claimed attempt reads as attempt 1 (the first claim).
    """
    claimed = _valid_attempt(claimed_attempt) or 1
    if posted_attempt is None:
        return True, None
    posted = _valid_attempt(posted_attempt)
    if posted is not None and posted == claimed:
        return True, None
    return False, (f"attempt={posted_attempt} "
                   f"superseded by attempt={claimed}")


# QUEUE V Slice E E1: authenticated pool proxy contract. The
# fleet-jobs server exposes /pool/<path> on 10.50.0.1:8801, gated
# by the existing jobs token, forwarding ONLY the allowlisted
# paths below to the pool llama-server on 127.0.0.1:8081. The
# operator server mirrors these rules inline (it is standalone);
# the tests pin them here. Rebinding llama-server to the fleet
# interface was rejected: it has no auth of its own and a rebind
# restarts the pool.
POOL_PROXY_ALLOWLIST = frozenset({"/v1/chat/completions", "/health",
                                  "/props", "/slots"})
POOL_PROXY_UPSTREAM_HOST = "127.0.0.1"
POOL_PROXY_UPSTREAM_PORT = 8081
#: Default per-request ceiling when the caller declares none; a
#: caller declares its own via the X-Pool-Timeout-S header and the
#: proxy inherits it (Slice E design: ceiling inherited from the
#: caller, never invented by the proxy).
POOL_PROXY_DEFAULT_TIMEOUT_S = 900.0


def pool_proxy_upstream_path(raw_path: Any) -> str | None:
    """Map a /pool/<path>[?query] request path onto its upstream
    path, or None when the path is not on the allowlist."""
    if not isinstance(raw_path, str):
        return None
    from urllib.parse import urlsplit
    parts = urlsplit(raw_path)
    if not parts.path.startswith("/pool/"):
        return None
    upstream = parts.path[len("/pool"):]
    if upstream not in POOL_PROXY_ALLOWLIST:
        return None
    if parts.query:
        return upstream + "?" + parts.query
    return upstream


def pool_proxy_refusal(raw_path: Any) -> str:
    """The by-name refusal for a non-allowlisted pool path."""
    from urllib.parse import urlsplit
    path = urlsplit(raw_path).path if isinstance(raw_path, str) else raw_path
    upstream = path[len("/pool"):] if isinstance(path, str) \
        and path.startswith("/pool/") else path
    return ("POOL-PROXY-REFUSED path=%s not in allowlist %s"
            % (upstream, sorted(POOL_PROXY_ALLOWLIST)))


def pool_proxy_timeout_s(headers: Any) -> float:
    """The per-request ceiling inherited from the caller: the
    X-Pool-Timeout-S header (case-insensitive) when it parses to a
    positive number, else POOL_PROXY_DEFAULT_TIMEOUT_S."""
    if not headers:
        return POOL_PROXY_DEFAULT_TIMEOUT_S
    raw = None
    try:
        items = headers.items()
    except AttributeError:
        return POOL_PROXY_DEFAULT_TIMEOUT_S
    for key, value in items:
        if isinstance(key, str) and key.lower() == "x-pool-timeout-s":
            raw = value
            break
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return POOL_PROXY_DEFAULT_TIMEOUT_S
    return value if value > 0 else POOL_PROXY_DEFAULT_TIMEOUT_S


def forward_pool_proxy(method: str, raw_path: str, body: bytes = b"",
                       headers: Any = None, write_chunk=None,
                       timeout_s: float | None = None,
                       upstream_host: str = POOL_PROXY_UPSTREAM_HOST,
                       upstream_port: int = POOL_PROXY_UPSTREAM_PORT):
    """Forward one allowlisted pool request to the upstream
    llama-server, streaming the response through write_chunk as
    chunks arrive (never buffering a streamed completion whole).
    Returns (status, content_type). Raises ValueError with the
    by-name refusal for a non-allowlisted path. The jobs token and
    the timeout header are proxy-local and are never forwarded."""
    import http.client
    upstream = pool_proxy_upstream_path(raw_path)
    if upstream is None:
        raise ValueError(pool_proxy_refusal(raw_path))
    if timeout_s is None:
        timeout_s = pool_proxy_timeout_s(headers)
    fwd = {}
    if headers:
        for key, value in headers.items():
            if isinstance(key, str) and key.lower() in (
                    "content-type", "accept"):
                fwd[key] = value
    conn = http.client.HTTPConnection(upstream_host, upstream_port,
                                      timeout=float(timeout_s))
    try:
        conn.request(method, upstream, body=body or None, headers=fwd)
        resp = conn.getresponse()
        while True:
            chunk = resp.read1(65536)
            if not chunk:
                break
            if write_chunk is not None:
                write_chunk(chunk)
        return resp.status, resp.getheader("Content-Type")
    finally:
        conn.close()



#: Cooperative groups (QUEUE V Slice E slice E3). A group is ONE
#: test executed cooperatively by distinct nodes: one ADDRESSED job
#: per shard, group identity carried in groups/<run_id>.json plus
#: the run manifest's ``group`` entry (run_id alone was the only
#: grouping before E3 -- design SS1.1). Exam shards are never
#: retryable: a lost shard is a named hole in the fan-in verdict,
#: never a silent re-draw (SWE-bench run_id/instance lesson, SS3.2).
GROUP_MIN_SHARDS = 2
GROUP_MAX_SHARDS = 4
GROUP_STATES = frozenset({"COMPLETE", "INCOMPLETE"})

#: The exam record a shard job returns under its outputs/ tree
#: (the E2 payload's --out default, returned by the runner).
GROUP_SHARD_RECORD_NAME = "exam-result.json"


def shard_record_key(record: dict[str, Any], host: str) -> tuple:
    """The results_collection dedupe key: (host, task, head, run_index).

    Exactly the key freetalon.screening.results_collection
    .aggregate_collected groups by -- a shard record is evidence
    keyed by the node that produced it, its task, its HEAD, and its
    run index; a second record with the same key is a duplicate,
    never a second count.
    """
    return (host, record.get("task"), record.get("head"),
            record.get("run_index"))


def dedupe_shard_records(
    entries: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """First-wins dedupe of shard entries by shard_record_key.

    ``entries`` are verdict shard dicts carrying ``node`` and
    ``record``; returns (kept, duplicates) in input order, where
    duplicates are the entries whose record key an earlier entry
    already claimed (mirrors aggregate_collected: duplicates are
    reported, never silently double-counted).
    """
    seen: set[tuple] = set()
    kept: list[dict[str, Any]] = []
    duplicates: list[dict[str, Any]] = []
    for entry in entries:
        record = entry.get("record")
        if not isinstance(record, dict):
            kept.append(entry)
            continue
        key = shard_record_key(
            record, str(entry.get("record_node") or entry.get("node")))
        if key in seen:
            duplicates.append(entry)
            continue
        seen.add(key)
        kept.append(entry)
    return kept, duplicates


def shard_completed(record: Any) -> bool:
    """True when a shard record is a completed draw.

    The tool loop's model_terminal vocabulary (E2 record shape):
    a draw completes when it submits (plan_status "submit"); every
    other terminal (give_up / budget / wall / error) is a finished
    draw that did not complete -- counted, never softened.
    """
    return isinstance(record, dict) and record.get("plan_status") == "submit"
# ---------------------------------------------------------------------------
# QUEUE V Slice E E4: pool-paced timeout + concurrency profile.
#
# Design gaps 5-7 (queue-v-slice-e-design-2026-12-29.md SS2/SS4/SS5-E4).
# The 900 s per-request default (intake._DEFAULT_TIMEOUT_SECONDS) was
# priced for a local single-stream backend. At the pool's measured
# single-stream pace (~1.96 tok/s, leg 1) 900 s admits only ~1,750
# generated tokens before prefill, and leg 2 died 0/4 at exactly
# 900.0 s (turns 5-9 of 60). Sharing the pool's 4 slots
# (live /props total_slots=4) degrades per-stream pace further, so
# the per-request layer is priced PER DECLARED CONCURRENT STREAM:
# 900 s x the declared concurrency (3,600 s at the full 4 slots).
# The layers above it are priced for a surviving 60-turn draw, not
# the old defaults: job 14,400 s and wait 18,000 s (vs 3,600/7,200),
# per the design's starting points. A per-turn generation cap keeps
# one turn from consuming the whole window: 2,048 tokens is ~1,045 s
# of generation at the measured single-stream pace, leaving the
# rest of even a shared-slot window for prefill and headroom.
# Ollama-profile defaults are untouched: this profile applies only
# where a pool concurrency is explicitly declared.
POOL_TOTAL_SLOTS = 4
POOL_SINGLE_STREAM_TOK_S = 1.96
POOL_BASE_PER_REQUEST_TIMEOUT_S = 900.0
POOL_JOB_TIMEOUT_S = 14400.0
POOL_WAIT_TIMEOUT_S = 18000.0
POOL_PER_TURN_GENERATION_CAP_TOKENS = 2048


def pool_concurrency_refusal(concurrency, active=0):
    """The by-name refusal for a pool concurrency declaration the
    pool's verified slots cannot honour (design gap 7)."""
    return ("POOL-CONCURRENCY-REFUSED declared=%r active=%r bound=%d "
            "pool slots (POOL_TOTAL_SLOTS): the pool serves at most "
            "%d simultaneous clients; declare concurrency 1..%d and "
            "keep declared+active within the bound"
            % (concurrency, active, POOL_TOTAL_SLOTS,
               POOL_TOTAL_SLOTS, POOL_TOTAL_SLOTS))


def pool_concurrency_profile(concurrency, active=0):
    """The named pool profile for `concurrency` declared clients.

    Returns the priced layers as a dict. Raises FleetJobsError with
    the by-name refusal when concurrency is not an int in
    1..POOL_TOTAL_SLOTS, or when declared+active would oversubscribe
    the pool's slots -- a fifth simultaneous pool client is refused
    by name, never silently queued into degraded streams.
    """
    if isinstance(concurrency, bool) or not isinstance(concurrency, int) \
            or concurrency < 1 or concurrency > POOL_TOTAL_SLOTS \
            or (isinstance(active, bool) or not isinstance(active, int)
                or active < 0 or active + concurrency > POOL_TOTAL_SLOTS):
        raise FleetJobsError(pool_concurrency_refusal(concurrency, active))
    return {
        "profile": "pool",
        "concurrency": concurrency,
        "pool_slots": POOL_TOTAL_SLOTS,
        "per_request_timeout_s": POOL_BASE_PER_REQUEST_TIMEOUT_S * concurrency,
        "job_timeout_s": POOL_JOB_TIMEOUT_S,
        "wait_timeout_s": POOL_WAIT_TIMEOUT_S,
        "per_turn_generation_cap_tokens": POOL_PER_TURN_GENERATION_CAP_TOKENS,
        "single_stream_tok_s": POOL_SINGLE_STREAM_TOK_S,
    }


def pool_profile_from_placement(placement):
    """The pool profile declared in a placement dict, or None.

    A placement declares pool work with ``pool_concurrency`` (int).
    Absent declaration -> None (non-pool jobs keep every existing
    default). A present-but-invalid declaration raises by name via
    pool_concurrency_profile -- a malformed pool declaration must
    not silently fall back to the mispriced 900 s / 3,600 s stack.
    """
    if not isinstance(placement, dict) or "pool_concurrency" not in placement:
        return None
    return pool_concurrency_profile(placement.get("pool_concurrency"))


class FleetJobsError(RuntimeError):
    """Raised when the channel contract cannot be honoured."""


def _load_json(path: Path, default: Any) -> Any:
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _save_json(path: Path, obj: Any) -> None:
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w") as f:
        json.dump(obj, f, indent=2, sort_keys=True)
    os.replace(tmp, path)


def default_fleet_root() -> Path:
    """Where the channel state lives unless configured otherwise.

    ``FREETALON_FLEET_JOBS_ROOT`` wins; otherwise the workspace layout
    the operator tooling maintains (``~/freetalon-workspace/fleet-jobs``).
    """
    env = os.environ.get("FREETALON_FLEET_JOBS_ROOT")
    if env:
        return Path(env).expanduser()
    return Path.home() / "freetalon-workspace" / "fleet-jobs"


class FleetJobsDispatcher:
    """Submit jobs to fleet nodes and collect their results.

    ``server_alive`` is an optional zero-arg probe for the channel's
    HTTP server. It is only used for the dead-channel fail-fast in
    :meth:`wait` (zero results + server down => INFRA, not a stall);
    placement and submission are pure directory operations, so a job
    submitted while the server is down simply waits in the on-disk
    queue and runs when it returns (store-and-forward).
    """

    def __init__(
        self,
        root: Path | str | None = None,
        *,
        server_alive: Callable[[], bool] | None = None,
    ) -> None:
        self.root = Path(root).expanduser() if root else default_fleet_root()
        self._server_alive = server_alive

    # -- layout ------------------------------------------------------
    @property
    def pending_dir(self) -> Path:
        return self.root / "queue" / "pending"

    @property
    def claimed_dir(self) -> Path:
        return self.root / "queue" / "claimed"

    @property
    def done_dir(self) -> Path:
        return self.root / "queue" / "done"

    @property
    def incidents_dir(self) -> Path:
        return self.root / "incidents"

    @property
    def drains_dir(self) -> Path:
        return self.root / "drains"

    @property
    def routing_dir(self) -> Path:
        return self.root / "routing"

    # -- steering (C2) ---------------------------------------------
    def load_routing(self, job_id: str) -> dict[str, Any] | None:
        rec = _load_json(self.routing_dir / f"{job_id}.json", None)
        return rec if isinstance(rec, dict) else None

    def routing_pass(
        self, now: float | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Score every pending POOL job and write its routing
        record (routing/<job_id>.json). Jobs with no feasible
        healthy node lose any stale record. Returns the records
        written, keyed by job_id. Addressed jobs are skipped."""
        if now is None:
            now = time.time()
        census = self.load_census()
        telemetry = self.load_telemetry()
        seen = self.load_seen()
        records: dict[str, dict[str, Any]] = {}
        if self.pending_dir.is_dir():
            for job_dir in sorted(self.pending_dir.iterdir()):
                if not job_dir.is_dir():
                    continue
                offer = offer_projection(
                    _load_json(job_dir / "spec.json", None))
                if offer is None or offer["node"] is not None:
                    continue
                rec = compute_routing(offer, census, telemetry,
                                      seen, now)
                path = self.routing_dir / f"{offer['job_id']}.json"
                if rec is None:
                    try:
                        path.unlink()
                    except OSError:
                        pass
                    continue
                self.routing_dir.mkdir(parents=True, exist_ok=True)
                _save_json(path, rec)
                records[offer["job_id"]] = rec
        return records

    def steering_refusal_for(
        self, job_id: str, node: str, now: float | None = None,
    ) -> str | None:
        """The named steering refusal for one pending job + node,
        from the on-disk spec and routing record, or None."""
        if now is None:
            now = time.time()
        spec = _load_json(self.pending_dir / job_id / "spec.json", None)
        offer = offer_projection(spec)
        if offer is None:
            return None
        return steering_refusal(
            offer, self.load_routing(job_id), node,
            self.load_census(), self.load_telemetry(),
            self.load_seen(), now)

    # -- queue expiry (C3) -------------------------------------------
    def _queue_expired_record(
        self, job_id: str, spec: dict[str, Any], now: float,
    ) -> dict[str, Any]:
        """The queue_expired record for one pending job, exact shape
        {job_id, submitted_at, expired_at, queue_timeout_s,
        last_routing}: last_routing is the routing record's
        preferred node + score when one exists (on disk or freshly
        computed), else the named reason no node was ever feasible.
        """
        bound = queue_timeout_for(spec)
        routing = self.load_routing(job_id)
        if routing is None:
            offer = offer_projection(spec)
            if offer is not None:
                routing = compute_routing(
                    offer, self.load_census(), self.load_telemetry(),
                    self.load_seen(), now)
        if routing is not None:
            last_routing: dict[str, Any] = {
                "preferred": routing.get("preferred"),
                "score": routing.get("score"),
            }
        else:
            offer = offer_projection(spec) or {}
            reasons: list[str] = []
            census = self.load_census()
            telemetry = self.load_telemetry()
            for node in sorted(census):
                feasible, rejection, _s = placement_score(
                    offer, node, census.get(node),
                    telemetry.get(node), now)
                if rejection:
                    reasons.append(str(rejection))
            last_routing = {"reason": (
                "no node was ever feasible: "
                + ("; ".join(reasons) if reasons
                   else "no census nodes"))}
        return {
            "job_id": job_id,
            "submitted_at": spec.get("submitted_at"),
            "expired_at": float(now),
            "queue_timeout_s": bound,
            "last_routing": last_routing,
        }

    def expire_queue_job(
        self, job_id: str, now: float | None = None,
    ) -> dict[str, Any] | None:
        """Expire one pending job past its queue bound, or None.

        The job directory moves pending -> done with
        queue_expired.json inside it (the lost.json family shape).
        A claimed job is never touched: claimed before the bound
        means the queue did its job.
        """
        if now is None:
            now = time.time()
        pending = self.pending_dir / job_id
        if not pending.is_dir():
            return None
        if (pending / "lease.json").is_file():
            # A requeued job (lease expiry / shed) is in a fresh
            # pending stint governed by the lease machinery, not
            # by its original submission's queue bound.
            return None
        spec = _load_json(pending / "spec.json", None)
        if not isinstance(spec, dict):
            return None
        submitted = spec.get("submitted_at")
        if not isinstance(submitted, (int, float)) \
                or isinstance(submitted, bool):
            return None
        if now - float(submitted) < queue_timeout_for(spec):
            return None
        record = self._queue_expired_record(job_id, spec, now)
        _save_json(pending / "queue_expired.json", record)
        self.done_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.rename(pending, self.done_dir / job_id)
        except OSError:
            return None
        return record

    def queue_sweep(
        self, now: float | None = None,
    ) -> list[dict[str, Any]]:
        """Expire every pending job past its queue bound."""
        if now is None:
            now = time.time()
        actions: list[dict[str, Any]] = []
        if self.pending_dir.is_dir():
            for job_dir in sorted(self.pending_dir.iterdir()):
                if not job_dir.is_dir():
                    continue
                record = self.expire_queue_job(job_dir.name, now)
                if record is not None:
                    actions.append({"job_id": job_dir.name,
                                    "action": "queue-expired",
                                    "queue_expired": record})
        return actions

    def queue_summary(
        self, now: float | None = None,
    ) -> dict[str, Any]:
        """{pending_count, oldest_pending_age_s} for /fleet."""
        if now is None:
            now = time.time()
        count = 0
        oldest: float = 0.0
        if self.pending_dir.is_dir():
            for job_dir in self.pending_dir.iterdir():
                if not job_dir.is_dir():
                    continue
                spec = _load_json(job_dir / "spec.json", None)
                if not isinstance(spec, dict):
                    continue
                count += 1
                submitted = spec.get("submitted_at")
                if isinstance(submitted, (int, float)) \
                        and not isinstance(submitted, bool):
                    oldest = max(oldest, now - float(submitted))
        return {"pending_count": count,
                "oldest_pending_age_s": float(oldest)}

    # -- node drain (B4) ---------------------------------------------
    def load_drain(self, node: str) -> dict[str, Any] | None:
        rec = _load_json(self.drains_dir / f"{node}.json", None)
        return rec if isinstance(rec, dict) else None

    def start_drain(
        self, node: str, deadline_s: float, now: float | None = None,
    ) -> dict[str, Any]:
        """Open a whole-node drain: while it stands, pending_offers
        offers this node NOTHING (eligibility off, Nomad phase a)."""
        if now is None:
            now = time.time()
        rec = drain_record(node, now, deadline_s)
        self.drains_dir.mkdir(parents=True, exist_ok=True)
        _save_json(self.drains_dir / f"{node}.json", rec)
        return rec

    def close_drain(
        self, node: str, left_behind: list[str],
        now: float | None = None,
    ) -> dict[str, Any]:
        """Close a drain with its deadline outcome: the names of
        the non-retryable jobs left behind (never silently killed)."""
        if now is None:
            now = time.time()
        rec = self.load_drain(node) or drain_record(node, now, 0.0)
        rec["status"] = "closed"
        rec["closed_at"] = float(now)
        rec["left_behind"] = list(left_behind)
        self.drains_dir.mkdir(parents=True, exist_ok=True)
        _save_json(self.drains_dir / f"{node}.json", rec)
        return rec

    @property
    def results_dir(self) -> Path:
        return self.root / "results"

    @property
    def runs_dir(self) -> Path:
        return self.root / "runs"

    def result_dir(self, run_id: str, node: str, job_id: str) -> Path:
        return self.results_dir / run_id / node / job_id

    # -- census / liveness -------------------------------------------
    def load_census(self) -> dict[str, dict[str, Any]]:
        """The published census: {node name: {cores, ram_mib, metrics, ...}}."""
        census = _load_json(self.root / "nodes.json", {})
        return census if isinstance(census, dict) else {}

    def load_seen(self) -> dict[str, float]:
        seen = _load_json(self.root / "seen.json", {})
        return seen if isinstance(seen, dict) else {}

    def load_telemetry(self) -> dict[str, dict[str, Any]]:
        """Live per-node telemetry the server maintains (30s cadence).

        Shape: {node: {load1, cpu_busy_pct, mem_avail_pct, gpu_pct,
        ts}} with ``ts`` an epoch float. Absent or malformed file
        reads as {} \u2014 placement then falls back to the census, as
        before live telemetry existed.
        """
        telemetry = _load_json(self.root / "telemetry.json", {})
        return telemetry if isinstance(telemetry, dict) else {}

    def node_is_draining(
        self,
        node: str,
        now: float | None = None,
    ) -> tuple[bool, str | None]:
        """Return ``(True, reason)`` if ``node`` is draining via either channel.

        Checks both the B4 operator drain record (``drains/<node>.json``)
        and fresh live telemetry (``draining: True`` within
        ``PLACEMENT_TELEMETRY_MAX_AGE_S``). Returns ``(False, None)``
        when neither drain signal is active.
        """
        if node_draining(self.load_drain(node)):
            return True, f"{node}: node is draining (operator drain active)"
        if now is None:
            now = time.time()
        tel = self.load_telemetry().get(node)
        if isinstance(tel, dict):
            ts = tel.get("ts")
            if (
                isinstance(ts, (int, float))
                and not isinstance(ts, bool)
                and now - float(ts) <= PLACEMENT_TELEMETRY_MAX_AGE_S
                and telemetry_signal(tel)["draining"]
            ):
                return True, f"{node}: node is draining (drain in progress)"
        return False, None

    def healthy_nodes(
        self,
        max_age_s: float = HEALTHY_NODE_WINDOW_S,
        *,
        exclude_draining: bool = False,
    ) -> list[str]:
        """Nodes whose runner polled within ``max_age_s`` seconds.

        When ``exclude_draining`` is True, nodes with an active operator
        drain record or fresh ``draining: True`` telemetry are omitted.
        """
        now = time.time()
        return sorted(
            name
            for name, ts in self.load_seen().items()
            if isinstance(ts, (int, float))
            and now - ts <= max_age_s
            and (not exclude_draining or not self.node_is_draining(name, now=now)[0])
        )

    # -- submit --------------------------------------------------------
    def submit(
        self,
        run_id: str,
        node: str | None,
        argv: list[str],
        *,
        env: dict[str, str] | None = None,
        inputs_tar: bytes | Path | str | None = None,
        timeout_s: float = 3600.0,
        placement: dict[str, Any] | None = None,
        reject_draining: bool = False,
    ) -> str:
        """Queue one job for ``node``; return its job_id.

        The job_id is ``<run_id>--<node>--<n>`` where n counts prior
        jobs for that node in the run manifest — the same derivation
        the operator CLI uses, so ids never collide across submitters
        sharing a run_id. ``node=None`` submits a POOL job (slice 4):
        its spec carries ``node: None``, its id segment is ``pool``,
        and any node whose census policy allows its class may claim
        it — spill is a hot or full node simply not claiming.
        """
        if not _NAME.match(run_id):
            raise FleetJobsError(f"bad run id: {run_id!r}")
        if node is not None and not _NAME.match(node):
            raise FleetJobsError(f"bad node name: {node!r}")
        if not argv or not all(isinstance(a, str) and a for a in argv):
            raise FleetJobsError("argv must be a non-empty list of strings")
        if reject_draining and node is not None:
            draining, drain_reason = self.node_is_draining(node)
            if draining:
                raise FleetJobsError(f"SUBMIT-REFUSED {drain_reason}")

        stored_placement = None
        if placement is not None:
            stored_placement = normalize_placement(
                placement, self.load_census())
        pool_profile = pool_profile_from_placement(placement)
        if pool_profile is not None:
            # E4 priced layers win over the generic defaults: a pool
            # job declared at the 3,600 s default would die inside
            # its own per-request pricing. An explicitly longer
            # caller timeout is honoured; a shorter one is raised
            # to the profile's job layer (stated in the spec).
            timeout_s = max(float(timeout_s), pool_profile["job_timeout_s"])
        manifest_path = self.runs_dir / f"{run_id}.json"
        manifest = _load_json(
            manifest_path,
            {"run_id": run_id, "submitted_at": time.time(), "jobs": []},
        )
        idx = sum(1 for j in manifest.get("jobs", []) if j.get("node") == node)
        job_id = f"{run_id}--{node if node is not None else 'pool'}--{idx}"
        job_dir = self.pending_dir / job_id
        if job_dir.exists():
            raise FleetJobsError(f"job already exists: {job_id}")

        self.pending_dir.mkdir(parents=True, exist_ok=True)
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        job_dir.mkdir()
        spec = {
            "job_id": job_id,
            "run_id": run_id,
            "node": node,
            "argv": list(argv),
            "env": {str(k): str(v) for k, v in (env or {}).items()},
            "timeout_s": float(timeout_s),
            "submitted_at": time.time(),
        }
        if stored_placement is not None:
            # Optional and additive: a job with no placement writes
            # exactly the slice-1 spec shape above, byte for byte.
            spec["placement"] = stored_placement
        if pool_profile is not None:
            spec["pool_profile"] = pool_profile
        _save_json(job_dir / "spec.json", spec)
        if inputs_tar is not None:
            data = (
                inputs_tar
                if isinstance(inputs_tar, (bytes, bytearray))
                else Path(inputs_tar).read_bytes()
            )
            (job_dir / "inputs.tar.gz").write_bytes(bytes(data))
        manifest.setdefault("jobs", []).append(
            {"job_id": job_id, "node": node, "argv": list(argv),
             "timeout_s": float(timeout_s)}
        )
        _save_json(manifest_path, manifest)
        return job_id

    def pending_offers(
        self,
        node: str,
        census: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Offers for ``node``: the admission projections of every
        pending job addressed to it, plus every pool job this node's
        census policy makes it eligible for (slice 4), oldest first
        (submitted_at, then job_id -- deterministic). This is the
        directory-side twin of the server's GET /offers/<node>; the
        runner's pre-claim admission (slice 3) reads one of the two.
        Addressed jobs are offered to their node regardless of its
        donor policy — policy binds the pool, not an address.
        """
        if census is None:
            census = self.load_census()
        if node_draining(self.load_drain(node)):
            # B4: a draining node is offered NOTHING.
            return []
        offers: list[dict[str, Any]] = []
        if self.pending_dir.is_dir():
            for job_dir in self.pending_dir.iterdir():
                if not job_dir.is_dir():
                    continue
                offer = offer_projection(
                    _load_json(job_dir / "spec.json", None))
                if offer is not None and (
                        offer["node"] == node
                        or pool_eligible(offer, node, census)):
                    offers.append(offer)
        offers.sort(key=lambda o: (o["submitted_at"] or 0, o["job_id"]))
        # C2: annotate pool offers with their steering state. The
        # record on disk (written by routing_pass) wins; without
        # one, compute inline so a fresh submit is steered from
        # its first window. Non-preferred nodes inside the window
        # carry steered_until; the preferred node carries only
        # ``preferred``. Addressed offers are never annotated.
        now = time.time()
        census_now = census
        telemetry = self.load_telemetry()
        seen = self.load_seen()
        for offer in offers:
            if offer["node"] is not None:
                continue
            rec = self.load_routing(offer["job_id"]) or compute_routing(
                offer, census_now, telemetry, seen, now)
            if rec is None:
                continue
            offer["preferred"] = rec["preferred"]
            until = steered_until(offer, rec, node, census_now,
                                  telemetry, seen, now)
            if until is not None:
                offer["steered_until"] = until
        return offers

    # -- lease sweep (slice 6) ----------------------------------------
    def sweep_one(self, job_id: str, now: float | None = None) -> dict[str, Any]:
        """Apply the lease sweep to one claimed job; return the action.

        An expired retryable claim returns to pending: the directory
        move claimed->pending is the same atomic rename the claim
        itself uses, claimed.json is replaced by lease.json carrying
        the expired attempt (the next claim increments it), and a
        partitioned-but-alive runner's late result is fenced by that
        attempt. An expired non-retryable / attempt-exhausted claim
        moves to done with a lost.json naming the reason -- lost at
        lease expiry, not at timeout+600. A live lease is untouched.
        """
        if now is None:
            now = time.time()
        claimed = self.claimed_dir / job_id
        if not claimed.is_dir():
            return {"job_id": job_id, "action": "none",
                    "reason": "not claimed"}
        spec = _load_json(claimed / "spec.json", None)
        info = _load_json(claimed / "claimed.json", {})
        addressed = spec.get("node") if isinstance(spec, dict) else None
        claim_node = info.get("node") if isinstance(info, dict) else None
        sweep_node = claim_node if isinstance(claim_node, str) and claim_node else addressed
        seen_age = None
        if isinstance(addressed, str) and addressed:
            ts = self.load_seen().get(addressed)
            if isinstance(ts, (int, float)) and not isinstance(ts, bool):
                seen_age = now - float(ts)
        decision = reroute_decision(spec, info, seen_age, now)
        if decision["action"] == "none":
            return {"job_id": job_id, "action": "none", "node": sweep_node,
                    "attempt": decision["attempt"],
                    "next_attempt": decision["next_attempt"],
                    "reason": decision["reason"]}
        if decision["action"] in ("requeue", "requeue-same", "requeue-pool"):
            lease_rec = {
                "attempt": decision["attempt"],
                "requeued_at": now,
                "reason": decision["reason"],
            }
            if decision.get("rerouted_from"):
                lease_rec["rerouted_from"] = decision["rerouted_from"]
                lease_rec["reroute_reason"] = decision["reason"]
                new_spec = dict(spec)
                new_spec["node"] = None
                new_spec["rerouted_from"] = decision["rerouted_from"]
                new_spec["reroute_reason"] = decision["reason"]
                _save_json(claimed / "spec.json", new_spec)
            _save_json(claimed / "lease.json", lease_rec)
            try:
                (claimed / "claimed.json").unlink()
            except OSError:
                pass
            self.pending_dir.mkdir(parents=True, exist_ok=True)
            try:
                os.rename(claimed, self.pending_dir / job_id)
            except OSError:
                # A result landed concurrently (server moved the job
                # to done): the claim resolved itself, no sweep.
                return {"job_id": job_id, "action": "none",
                        "attempt": decision["attempt"],
                        "next_attempt": decision["next_attempt"],
                        "reason": "claim resolved during sweep"}
            return {"job_id": job_id, "action": "requeue", "node": sweep_node,
                    "reroute_action": decision["action"],
                    "attempt": decision["attempt"],
                    "next_attempt": decision["next_attempt"],
                    "reason": decision["reason"],
                    "rerouted_from": decision.get("rerouted_from")}
        _save_json(claimed / "lost.json", {
            "job_id": job_id,
            "attempt": decision["attempt"],
            "reason": decision["reason"],
            "lost_at": now,
        })
        self.done_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.rename(claimed, self.done_dir / job_id)
        except OSError:
            return {"job_id": job_id, "action": "none", "node": sweep_node,
                    "attempt": decision["attempt"],
                    "next_attempt": decision["next_attempt"],
                    "reason": "claim resolved during sweep"}
        return {"job_id": job_id, "action": "lost", "node": sweep_node,
                "attempt": decision["attempt"],
                "next_attempt": decision["next_attempt"],
                "reason": decision["reason"],
                "rerouted_from": None}

    def shed_job(
        self,
        job_id: str,
        node: str,
        attempt: Any,
        reason: Any,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Voluntarily shed one live claim (B3, G3): requeue FIRST.

        Attempt-fenced exactly like a result post (a superseded
        attempt is rejected BY NAME with STALE-ATTEMPT), ownership-
        checked, and validated by shed_rejection (non-retryable or
        shed-undeclared jobs are rejected BY NAME). On acceptance
        the job returns to pending IMMEDIATELY -- lease.json gains
        {shed: true, reason, from_node, attempt} -- so it is
        claimable elsewhere before the shedding runner kills its
        local copy. A job addressed to the shedding node is
        requeued to the pool (node cleared) so attempt 2 can land
        on another node.
        """
        if now is None:
            now = time.time()
        claimed = self.claimed_dir / job_id
        if not claimed.is_dir():
            raise FleetJobsError(
                f"SHED-REJECTED job={job_id} reason={reason} not claimed")
        spec = _load_json(claimed / "spec.json", None)
        info = _load_json(claimed / "claimed.json", {})
        claimed_attempt = _valid_attempt(info.get("attempt")) or 1
        posted = _valid_attempt(attempt)
        if posted is None or posted != claimed_attempt:
            raise FleetJobsError(
                stale_attempt_error(job_id, claimed_attempt, attempt))
        if info.get("node") != node:
            raise FleetJobsError(
                f"SHED-REJECTED job={job_id} reason={reason} "
                f"not your job (claimed by {info.get('node')!r})")
        rejection = shed_rejection(spec, reason)
        if rejection is not None:
            raise FleetJobsError(rejection)
        if claimed_attempt >= MAX_ATTEMPTS:
            raise FleetJobsError(
                f"SHED-REJECTED job={job_id} reason={reason} "
                f"attempts exhausted ({claimed_attempt}/{MAX_ATTEMPTS})")
        lease_rec = {
            "attempt": claimed_attempt,
            "requeued_at": now,
            "reason": reason,
            "shed": True,
            "from_node": node,
        }
        if isinstance(spec, dict) and spec.get("node"):
            new_spec = dict(spec)
            new_spec["node"] = None
            new_spec["shed_from"] = node
            _save_json(claimed / "spec.json", new_spec)
        _save_json(claimed / "lease.json", lease_rec)
        try:
            (claimed / "claimed.json").unlink()
        except OSError:
            pass
        self.pending_dir.mkdir(parents=True, exist_ok=True)
        os.rename(claimed, self.pending_dir / job_id)
        return {"job_id": job_id, "action": "shed", "node": node,
                "from_node": node, "attempt": claimed_attempt,
                "next_attempt": claimed_attempt + 1, "reason": reason}

    def force_reroute(
        self,
        job_id: str,
        evidence: Any,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Force-unlock fast path (B4, G4): B1's reroute, NOW.

        Applies the reroute immediately regardless of lease expiry,
        for when the operator KNOWS the claiming node is down. The
        ``evidence`` string is required and is written into
        lease.json -- fencing (attempt+1) is the safety case, the
        evidence is the audit case. No automatic trigger calls this.
        """
        if now is None:
            now = time.time()
        if not isinstance(evidence, str) or not evidence.strip():
            raise FleetJobsError(
                f"FORCE-REROUTE-REJECTED job={job_id} "
                f"evidence required (a non-empty --evidence string)")
        claimed = self.claimed_dir / job_id
        if not claimed.is_dir():
            raise FleetJobsError(
                f"FORCE-REROUTE-REJECTED job={job_id} not claimed")
        spec = _load_json(claimed / "spec.json", None)
        info = _load_json(claimed / "claimed.json", {})
        attempt = _valid_attempt(info.get("attempt")) or 1
        if not spec_retryable(spec):
            raise FleetJobsError(
                f"FORCE-REROUTE-REJECTED job={job_id} job not "
                f"retryable (placement.retryable is not true)")
        if attempt >= MAX_ATTEMPTS:
            raise FleetJobsError(
                f"FORCE-REROUTE-REJECTED job={job_id} attempts "
                f"exhausted ({attempt}/{MAX_ATTEMPTS})")
        from_node = info.get("node") if isinstance(info, dict) else None
        addressed = spec.get("node") if isinstance(spec, dict) else None
        rerouted_from = addressed if isinstance(addressed, str) \
            and addressed else from_node
        reason = f"force-reroute: {evidence.strip()}"
        lease_rec = {
            "attempt": attempt,
            "requeued_at": now,
            "reason": reason,
            "force_rerouted": True,
            "evidence": evidence.strip(),
            "rerouted_from": rerouted_from,
            "reroute_reason": reason,
        }
        if isinstance(spec, dict) and spec.get("node"):
            new_spec = dict(spec)
            new_spec["node"] = None
            new_spec["rerouted_from"] = rerouted_from
            new_spec["reroute_reason"] = reason
            _save_json(claimed / "spec.json", new_spec)
        _save_json(claimed / "lease.json", lease_rec)
        try:
            (claimed / "claimed.json").unlink()
        except OSError:
            pass
        self.pending_dir.mkdir(parents=True, exist_ok=True)
        os.rename(claimed, self.pending_dir / job_id)
        return {"job_id": job_id, "action": "force-reroute",
                "node": from_node, "rerouted_from": rerouted_from,
                "attempt": attempt, "next_attempt": attempt + 1,
                "reason": reason, "evidence": evidence.strip()}

    def reroute_unclaimed_pending(
        self,
        job_id: str,
        *,
        min_pending_age_s: float = 0.0,
        now: float | None = None,
        require_draining: bool = True,
    ) -> dict[str, Any] | None:
        """Re-route an unclaimed addressed pending job away from a draining node.

        Addresses the 2026-12-30 fleet-gate stall where an addressed shard
        assigned to a draining node sat pending until the 3,600 s timeout
        because lease sweeps only act on claimed jobs.

        Returns None when the job is not an eligible addressed pending job
        (or has not waited ``min_pending_age_s``, or its target is not
        draining when ``require_draining`` is True). Returns a structured
        action dict when a reroute is performed or skipped for lack of a
        feasible replacement node.
        """
        if now is None:
            now = time.time()
        pending = self.pending_dir / job_id
        if not pending.is_dir():
            return None
        spec = _load_json(pending / "spec.json", None)
        if not isinstance(spec, dict):
            return None
        node = spec.get("node")
        if not isinstance(node, str) or not node:
            return None
        submitted_at = spec.get("submitted_at")
        age_s = (
            max(0.0, now - float(submitted_at))
            if isinstance(submitted_at, (int, float))
            and not isinstance(submitted_at, bool)
            else 0.0
        )
        if age_s < min_pending_age_s:
            return None
        draining, drain_reason = self.node_is_draining(node, now=now)
        if require_draining and not draining:
            return None

        reason = (
            drain_reason
            if drain_reason
            else f"{node}: unclaimed pending after {round(age_s, 1)}s"
        )
        offer = offer_projection(spec) or {
            "job_id": job_id,
            "node": None,
            "class": "firm",
            "retryable": False,
            "submitted_at": submitted_at if isinstance(submitted_at, (int, float)) else now,
        }
        # Evaluate replacement candidates via placement_score (firm/class rules)
        # while excluding the original node and any draining node.
        census = self.load_census()
        telemetry = self.load_telemetry()
        target: str | None = None
        if census:
            scored: list[tuple] = []
            for cand in sorted(census):
                if cand == node:
                    continue
                if self.node_is_draining(cand, now=now)[0]:
                    continue
                feasible, _rej, score = placement_score(
                    offer, cand, census.get(cand), telemetry.get(cand), now
                )
                if feasible and score is not None:
                    scored.append(score)
            scored.sort()
            if scored:
                target = str(scored[0][-1])
        else:
            healthy = [
                cand
                for cand in self.healthy_nodes(exclude_draining=True)
                if cand != node
            ]
            if healthy:
                target = healthy[0]

        if target is None:
            return {
                "job_id": job_id,
                "action": "reroute-skipped",
                "from_node": node,
                "to_node": None,
                "reason": f"no feasible non-draining replacement ({reason})",
                "pending_age_s": round(age_s, 1),
            }

        new_spec = dict(spec)
        new_spec["node"] = target
        new_spec["rerouted_from"] = node
        new_spec["reroute_reason"] = reason
        new_spec["rerouted_at"] = now
        _save_json(pending / "spec.json", new_spec)

        run_id = spec.get("run_id")
        if isinstance(run_id, str) and run_id:
            manifest_path = self.runs_dir / f"{run_id}.json"
            manifest = _load_json(manifest_path, None)
            if isinstance(manifest, dict) and isinstance(manifest.get("jobs"), list):
                changed = False
                for entry in manifest["jobs"]:
                    if isinstance(entry, dict) and entry.get("job_id") == job_id:
                        entry["node"] = target
                        entry["rerouted_from"] = node
                        entry["reroute_reason"] = reason
                        changed = True
                if changed:
                    _save_json(manifest_path, manifest)
            group_path = self.group_path(run_id)
            group = _load_json(group_path, None)
            if isinstance(group, dict) and isinstance(group.get("shards"), list):
                g_changed = False
                for shard in group["shards"]:
                    if isinstance(shard, dict) and shard.get("job_id") == job_id:
                        shard["node"] = target
                        shard["rerouted_from"] = node
                        g_changed = True
                if g_changed:
                    _save_json(group_path, group)

        return {
            "job_id": job_id,
            "action": "reroute-unclaimed-pending",
            "from_node": node,
            "to_node": target,
            "reason": reason,
            "pending_age_s": round(age_s, 1),
        }

    def sweep_expired(self, now: float | None = None) -> list[dict[str, Any]]:
        """Sweep every claimed job; return the non-``none`` actions.

        B2: after the sweep, actions are rolled up per node. For
        each node declared down (seen staleness via
        node_down_nodes, or never seen at all) that rerouted or
        lost >=1 job in this sweep, ONE incident record is written
        to incidents/<node>-<epoch>.json. A returning node gets
        nothing back: its old claims were already moved and are
        fenced by attempt, and no code here resurrects them.
        """
        if now is None:
            now = time.time()
        actions = []
        if self.claimed_dir.is_dir():
            for entry in sorted(self.claimed_dir.iterdir()):
                if entry.is_dir():
                    action = self.sweep_one(entry.name, now)
                    if action["action"] != "none":
                        actions.append(action)
        if actions:
            seen = self.load_seen()
            down = node_down_nodes(seen, now)
            # A claiming/addressed node with NO seen entry at all
            # is never-seen: down with age None (G4).
            for action in actions:
                node = action.get("rerouted_from") or action.get("node")
                if isinstance(node, str) and node and node not in seen:
                    down.setdefault(node, None)
            rollup = sweep_rollup(actions, down)
            for node, node_actions in sorted(rollup.items()):
                record = incident_record(node, now, down[node], node_actions)
                self.incidents_dir.mkdir(parents=True, exist_ok=True)
                path = self.incidents_dir / f"{node}-{int(now)}.json"
                _save_json(path, record)
                for action in node_actions:
                    action["incident"] = path.name
        return actions

    # -- state / wait --------------------------------------------------
    def run_jobs(self, run_id: str) -> list[dict[str, Any]] | None:
        manifest = _load_json(self.runs_dir / f"{run_id}.json", None)
        if manifest is None:
            return None
        return [dict(j, run_id=run_id) for j in manifest.get("jobs", [])]

    def job_state(self, job: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        """Derive one job's state from the directory layout."""
        run_id, node, job_id = job["run_id"], job.get("node"), job["job_id"]
        result = None
        if node:
            result = _load_json(
                self.result_dir(run_id, node, job_id) / "result.json",
                None)
            if result is None:
                # B1: a rerouted job's result lands under the node
                # that actually ran attempt 2, not the addressed one.
                run_results = self.results_dir / run_id
                if run_results.is_dir():
                    for node_dir in sorted(run_results.iterdir()):
                        candidate = _load_json(
                            node_dir / job_id / "result.json", None)
                        if candidate is not None:
                            result = candidate
                            break
        if node is None:
            # Pool job: the claiming node is known only from where
            # its result landed — scan the run's result tree.
            run_results = self.results_dir / run_id
            if run_results.is_dir():
                for node_dir in sorted(run_results.iterdir()):
                    candidate = _load_json(
                        node_dir / job_id / "result.json", None)
                    if candidate is not None:
                        result = candidate
                        break
        if result is not None:
            if result.get("state") == "runner-failed":
                return "runner-failed", result
            return "done", result
        claimed = self.claimed_dir / job_id
        if claimed.is_dir():
            # Slice 6: reading state IS the sweep -- an expired lease
            # is acted on here (requeue or lost), never just aged.
            swept = self.sweep_one(job_id)
            if swept["action"] == "requeue":
                return "pending", {
                    "attempt": swept["next_attempt"],
                    "requeued_from_attempt": swept["attempt"],
                    "rerouted_from": swept.get("rerouted_from"),
                    "reason": swept["reason"]}
            if swept["action"] == "lost":
                return "lost", {
                    "attempt": swept["attempt"],
                    "reason": swept["reason"]}
            info = _load_json(claimed / "claimed.json", {})
            age = time.time() - info.get("claimed_at", time.time())
            return "claimed", {
                "claimed_age_s": round(age),
                "attempt": _valid_attempt(info.get("attempt")) or 1,
                "lease_expires_at": lease_deadline(info),
            }
        if (self.pending_dir / job_id).is_dir():
            # C3: reading state IS the queue sweep for this job --
            # a job past its queue bound expires here, never just
            # ages silently in pending/.
            expired = self.expire_queue_job(job_id)
            if expired is not None:
                return "queue-expired", expired
            lease = _load_json(
                self.pending_dir / job_id / "lease.json", None)
            if isinstance(lease, dict) \
                    and _valid_attempt(lease.get("attempt")):
                return "pending", {
                    "attempt": (lease["attempt"] or 0) + 1,
                    "requeued_from_attempt": lease["attempt"],
                    "rerouted_from": lease.get("rerouted_from"),
                    "shed": lease.get("shed") is True,
                    "shed_reason": lease.get("reason")
                    if lease.get("shed") is True else None,
                    "shed_from": lease.get("from_node"),
                    "reason": lease.get("reason")}
            pending_detail: dict[str, Any] = {}
            if node is None:
                routing = self.load_routing(job_id)
                if routing is not None:
                    pending_detail["routing"] = routing
                    pending_detail["preferred"] = routing.get("preferred")
                    pending_detail["score"] = routing.get("score")
            # C3: QUEUED is a named state with age + bound.
            spec = _load_json(
                self.pending_dir / job_id / "spec.json", None)
            if isinstance(spec, dict):
                submitted = spec.get("submitted_at")
                age = time.time() - float(submitted) \
                    if isinstance(submitted, (int, float)) \
                    and not isinstance(submitted, bool) else 0.0
                pending_detail["queued"] = True
                pending_detail["queue_age_s"] = float(age)
                pending_detail["queue_timeout_s"] = \
                    queue_timeout_for(spec)
            return "pending", pending_detail
        if (self.done_dir / job_id).is_dir():
            expired_rec = _load_json(
                self.done_dir / job_id / "queue_expired.json", None)
            if isinstance(expired_rec, dict) and expired_rec:
                return "queue-expired", expired_rec
            lost = _load_json(self.done_dir / job_id / "lost.json", None)
            if isinstance(lost, dict) and lost.get("reason"):
                return "lost", lost
            return "done-noresult", {}
        return "missing", {}

    def pending_block_diagnostics(
        self,
        run_id: str,
        *,
        wait_timeout_s: float | None = None,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        """Diagnose still-pending jobs in ``run_id`` with live derate + timeout state.

        Joins each unclaimed job's ``spec.json`` against ``telemetry.json``
        (``node_derate_summary``) and ``timeout_inversion_issues`` so a timed-out
        gate immediately distinguishes admission-blocked derating / thermal pause
        / timeout inversion from a lost or dropped claim.
        """
        jobs = self.run_jobs(run_id)
        if not jobs:
            return []
        if now is None:
            now = time.time()
        telemetry = self.load_telemetry()
        diagnostics: list[dict[str, Any]] = []
        for job in jobs:
            job_id = job["job_id"]
            spec_path = self.pending_dir / job_id / "spec.json"
            if not spec_path.is_file():
                continue
            spec = _load_json(spec_path, {})
            if not isinstance(spec, dict):
                spec = {}
            node = spec.get("node") or job.get("node")
            q_timeout = queue_timeout_for(spec)
            submitted_at = spec.get("submitted_at")
            age_s = (
                round(max(0.0, float(now) - float(submitted_at)), 3)
                if isinstance(submitted_at, (int, float))
                and not isinstance(submitted_at, bool)
                else None
            )
            inv = (
                timeout_inversion_issues(wait_timeout_s, spec)
                if wait_timeout_s is not None
                else []
            )
            tel = telemetry.get(node) if isinstance(node, str) else None
            ds = node_derate_summary(tel)
            diagnostics.append(
                {
                    "job_id": job_id,
                    "node": node,
                    "queue_age_s": age_s,
                    "queue_timeout_s": q_timeout,
                    "timeout_inverted": bool(inv),
                    "inversion_s": inv[0]["inversion_s"] if inv else 0.0,
                    **ds,
                }
            )
        return diagnostics

    def wait(
        self,
        run_id: str,
        *,
        timeout_s: float = 7200.0,
        lost_after_s: float | None = None,
        dead_after_s: float = 180.0,
        poll_s: float = 5.0,
        unclaimed_reroute_after_s: float | None = None,
    ) -> dict[str, Any]:
        """Block until every job in the run is terminal.

        Returns ``{run_id, states: {job_id: state}, results:
        {job_id: result.json dict}, lost: [...], infra_dead: bool,
        timed_out: bool}`` and records final states + the lost list
        back into the run manifest, exactly as the operator CLI does.

        A job claimed longer than ``lost_after_s`` (default: its own
        timeout + 600s grace) with no result is declared lost — a
        dead node surfaces as a named loss, never a silent hole.
        Since slice 6 the lease sweep inside job_state acts first:
        an expired lease requeues a retryable job (wait keeps
        waiting for its next attempt) and marks a non-retryable one
        lost at expiry, so the grace rule remains only as a backstop
        for claims whose lease record is unreadable.
        With a ``server_alive`` probe configured, zero results plus a
        dead server after ``dead_after_s`` returns early with
        ``infra_dead`` set: the channel, not the workload, is broken.
        """
        jobs = self.run_jobs(run_id)
        if jobs is None:
            raise FleetJobsError(f"no such run: {run_id!r}")
        manifest_path = self.runs_dir / f"{run_id}.json"
        lost = set(_load_json(manifest_path, {}).get("lost", []))
        started = time.time()
        deadline = started + timeout_s
        states: dict[str, str] = {}
        results: dict[str, dict[str, Any]] = {}
        rerouted: list[dict[str, Any]] = []
        while True:
            for job in jobs:
                job_id = job["job_id"]
                if job_id in lost:
                    states[job_id] = "lost"
                    continue
                state, detail = self.job_state(job)
                if state == "pending" and unclaimed_reroute_after_s is not None:
                    ev = self.reroute_unclaimed_pending(
                        job_id,
                        min_pending_age_s=unclaimed_reroute_after_s,
                        require_draining=True,
                    )
                    if ev and ev.get("action") == "reroute-unclaimed-pending":
                        job["node"] = ev["to_node"]
                        rerouted.append(ev)
                if state == "lost":
                    # Declared by the lease sweep inside job_state
                    # (slice 6): record it in the manifest's lost
                    # list exactly like a grace-rule loss.
                    lost.add(job_id)
                if state == "claimed":
                    grace = lost_after_s
                    if grace is None:
                        grace = (job.get("timeout_s") or 3600) + 600
                    if detail.get("claimed_age_s", 0) > grace:
                        lost.add(job_id)
                        state = "lost"
                states[job_id] = state
                if state in ("done", "runner-failed"):
                    results[job_id] = detail
            if all(s in TERMINAL_STATES for s in states.values()):
                manifest = _load_json(manifest_path, {})
                manifest["lost"] = sorted(lost)
                manifest["finished_at"] = time.time()
                manifest["final"] = dict(states)
                _save_json(manifest_path, manifest)
                out = {
                    "run_id": run_id,
                    "states": states,
                    "results": results,
                    "lost": sorted(lost),
                    "infra_dead": False,
                    "timed_out": False,
                }
                if unclaimed_reroute_after_s is not None:
                    out["rerouted"] = rerouted
                return out
            if (
                self._server_alive is not None
                and time.time() - started > dead_after_s
                and not results
                and not self._server_alive()
            ):
                return {
                    "run_id": run_id,
                    "states": states,
                    "results": results,
                    "lost": sorted(lost),
                    "infra_dead": True,
                    "timed_out": False,
                }
            if time.time() > deadline:
                pending_diag = self.pending_block_diagnostics(
                    run_id, wait_timeout_s=timeout_s
                )
                out = {
                    "run_id": run_id,
                    "states": states,
                    "results": results,
                    "lost": sorted(lost),
                    "infra_dead": False,
                    "timed_out": True,
                }
                if pending_diag:
                    out["pending_diagnostics"] = pending_diag
                    out["timeout_inversions"] = [
                        d for d in pending_diag if d.get("timeout_inverted")
                    ]
                return out
            time.sleep(poll_s)


    # -- cooperative groups (E3) --------------------------------------
    @property
    def groups_dir(self) -> Path:
        return self.root / "groups"

    def group_path(self, run_id: str) -> Path:
        return self.groups_dir / f"{run_id}.json"

    def group_verdict_path(self, run_id: str) -> Path:
        return self.groups_dir / f"{run_id}-verdict.json"

    def load_group(self, run_id: str) -> dict[str, Any] | None:
        rec = _load_json(self.group_path(run_id), None)
        return rec if isinstance(rec, dict) else None

    def select_group_nodes(
        self,
        offer: dict[str, Any],
        count: int,
        *,
        candidates: list[str] | None = None,
        now: float | None = None,
    ) -> list[str]:
        """Pick ``count`` distinct feasible firm nodes, best first.

        Every candidate is scored with placement_score (Slice C);
        infeasible nodes are refused by that function's own names
        and never picked. Fewer feasible nodes than ``count`` is a
        by-name GROUP-REFUSED listing every rejection -- a group
        never silently shrinks below its declared node count.
        """
        if now is None:
            now = time.time()
        census = self.load_census()
        telemetry = self.load_telemetry()
        names = candidates if candidates is not None else sorted(census)
        scored: list[tuple] = []
        rejections: list[str] = []
        for node in names:
            if node_draining(self.load_drain(node)):
                rejections.append(
                    f"{node}: node is draining (operator drain active)"
                )
                continue
            feasible, rejection, score = placement_score(
                offer, node, census.get(node), telemetry.get(node), now)
            if feasible and score is not None:
                scored.append(score)
            elif rejection:
                rejections.append(rejection)
        scored.sort()
        if len(scored) < count:
            raise FleetJobsError(
                f"GROUP-REFUSED run needs {count} distinct feasible "
                f"firm nodes, only {len(scored)} feasible: "
                + ("; ".join(rejections) if rejections
                   else "no census nodes"))
        return [str(score[-1]) for score in scored[:count]]

    def submit_group(
        self,
        run_id: str,
        shards: list[dict[str, Any]],
        *,
        node_count: int | None = None,
        nodes: list[str] | None = None,
        env: dict[str, str] | None = None,
        inputs_tar: bytes | Path | str | None = None,
        timeout_s: float = 3600.0,
        placement: dict[str, Any] | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Submit ONE cooperative group: one addressed job per shard.

        ``shards`` is a list of {run_index, argv} with distinct
        run-indices; the group size (2-4, GROUP_MIN/MAX_SHARDS) is
        the shard count unless ``node_count`` declares it, in which
        case they must agree. Nodes are distinct firm nodes chosen
        by placement_score, best first, unless ``nodes`` names them
        explicitly -- explicit nodes are still placement-checked
        and an infeasible one refuses the whole group by name
        (nothing is submitted on a refusal: selection happens
        before the first submit). Every shard's placement carries
        class firm and retryable: false, whatever the caller asked:
        a lost exam shard is a named hole, never a silent re-draw.

        Returns (and writes, to groups/<run_id>.json and the run
        manifest's ``group`` entry) the group record: group_id,
        run_id, and per-shard {run_index, job_id, node,
        placement_score} -- the group identity beyond the run_id
        string the channel had before E3.
        """
        if not _NAME.match(run_id):
            raise FleetJobsError(f"bad run id: {run_id!r}")
        if self.load_group(run_id) is not None \
                or self.run_jobs(run_id) is not None:
            raise FleetJobsError(f"GROUP-REFUSED run already exists: {run_id}")
        if not isinstance(shards, list) or not shards:
            raise FleetJobsError("GROUP-REFUSED shards must be a non-empty list")
        count = node_count if node_count is not None else len(shards)
        if count != len(shards):
            raise FleetJobsError(
                f"GROUP-REFUSED node_count {count} != shard count "
                f"{len(shards)} (one addressed job per shard)")
        if not GROUP_MIN_SHARDS <= count <= GROUP_MAX_SHARDS:
            raise FleetJobsError(
                f"GROUP-REFUSED group size {count} outside "
                f"{GROUP_MIN_SHARDS}-{GROUP_MAX_SHARDS} nodes")
        indices: list[Any] = []
        for shard in shards:
            if not isinstance(shard, dict) \
                    or not isinstance(shard.get("run_index"), int) \
                    or isinstance(shard.get("run_index"), bool):
                raise FleetJobsError(
                    f"GROUP-REFUSED shard run_index must be an int: {shard!r}")
            argv = shard.get("argv")
            if not argv or not all(isinstance(a, str) and a for a in argv):
                raise FleetJobsError(
                    f"GROUP-REFUSED shard argv must be a non-empty list "
                    f"of strings: run_index={shard.get('run_index')!r}")
            indices.append(shard["run_index"])
        if len(set(indices)) != len(indices):
            raise FleetJobsError(
                f"GROUP-REFUSED duplicate shard run_index in {indices}")
        group_placement: dict[str, Any] = dict(placement or {})
        group_placement["class"] = "firm"
        group_placement["retryable"] = False
        offer = {"job_id": f"{run_id}--group--0", "node": None,
                 "class": "firm",
                 "cpu_slots": (group_placement.get("resources") or {}).get(
                     "cpu_slots") if isinstance(
                         group_placement.get("resources"), dict) else None,
                 "mem_mib": (group_placement.get("resources") or {}).get(
                     "mem_mib") if isinstance(
                         group_placement.get("resources"), dict) else None,
                 "retryable": False, "submitted_at": now or time.time()}
        if nodes is not None:
            if len(nodes) != count or len(set(nodes)) != len(nodes):
                raise FleetJobsError(
                    f"GROUP-REFUSED explicit nodes must be {count} "
                    f"distinct nodes: {nodes}")
            census = self.load_census()
            telemetry = self.load_telemetry()
            chosen: list[str] = []
            scores: dict[str, Any] = {}
            for node in nodes:
                if node_draining(self.load_drain(node)):
                    raise FleetJobsError(
                        f"GROUP-REFUSED explicit node infeasible: "
                        f"{node}: node is draining (operator drain active)"
                    )
                feasible, rejection, score = placement_score(
                    offer, node, census.get(node), telemetry.get(node),
                    now or time.time())
                if not feasible:
                    raise FleetJobsError(
                        f"GROUP-REFUSED explicit node infeasible: {rejection}")
                chosen.append(node)
                scores[node] = list(score) if score is not None else None
        else:
            chosen = self.select_group_nodes(offer, count, now=now)
            census = self.load_census()
            telemetry = self.load_telemetry()
            scores = {}
            for node in chosen:
                _f, _r, score = placement_score(
                    offer, node, census.get(node), telemetry.get(node),
                    now or time.time())
                scores[node] = list(score) if score is not None else None
        group: dict[str, Any] = {
            "group_id": f"{run_id}-group",
            "run_id": run_id,
            "submitted_at": time.time(),
            "node_count": count,
            "state": "SUBMITTED",
            "shards": [],
        }
        for shard, node in zip(shards, chosen):
            shard_env = {str(k): str(v) for k, v in (env or {}).items()}
            shard_env["FLEET_GROUP_ID"] = group["group_id"]
            shard_env["FLEET_GROUP_RUN_INDEX"] = str(shard["run_index"])
            job_id = self.submit(
                run_id, node, list(shard["argv"]), env=shard_env,
                inputs_tar=inputs_tar, timeout_s=timeout_s,
                placement=group_placement)
            group["shards"].append({
                "run_index": shard["run_index"], "job_id": job_id,
                "node": node, "placement_score": scores.get(node)})
        self.groups_dir.mkdir(parents=True, exist_ok=True)
        _save_json(self.group_path(run_id), group)
        manifest_path = self.runs_dir / f"{run_id}.json"
        manifest = _load_json(manifest_path, {})
        if isinstance(manifest, dict):
            manifest["group"] = group
            _save_json(manifest_path, manifest)
        return group

    def _shard_record(
        self, run_id: str, node: str, job_id: str,
    ) -> tuple[dict[str, Any] | None, str | None, str | None]:
        """One shard's exam record, evidence pointer, producing host.

        The record lives under the producing node's result tree at
        outputs/<GROUP_SHARD_RECORD_NAME>; the addressed node's
        tree is checked first, then every node tree in sorted order
        (a record's own evidence is where it landed). The pointer
        is the path relative to the fleet root, and the host is the
        node tree the record was actually found in -- the host in
        the dedupe key is where the record landed, not where the
        shard was addressed.
        """
        run_results = self.results_dir / run_id
        candidates: list[Path] = []
        if node:
            candidates.append(
                run_results / node / job_id / "outputs"
                / GROUP_SHARD_RECORD_NAME)
        if run_results.is_dir():
            for node_dir in sorted(run_results.iterdir()):
                path = node_dir / job_id / "outputs" / GROUP_SHARD_RECORD_NAME
                if path not in candidates:
                    candidates.append(path)
        for path in candidates:
            record = _load_json(path, None)
            if isinstance(record, dict):
                return record, str(path.relative_to(self.root)),                     path.relative_to(run_results).parts[0]
        return None, None, None

    def build_group_verdict(
        self,
        run_id: str,
        states: dict[str, str],
        lost: list[str] | None = None,
    ) -> dict[str, Any]:
        """The fan-in verdict for one group, from per-job states.

        Pulls each shard's exam record out of the fleet results
        tree, dedupes by (host, task, head, run_index), and states
        the group plainly: COMPLETE only when every expected shard
        is terminal WITH a record; INCOMPLETE when any shard is
        lost, non-terminal, or missing its record -- stated, not
        softened. Aggregate completions count deduped records whose
        plan_status is "submit" (shard_completed).
        """
        group = self.load_group(run_id)
        if group is None:
            raise FleetJobsError(f"no such group: {run_id!r}")
        lost_set = set(lost or [])
        entries: list[dict[str, Any]] = []
        for shard in group.get("shards", []):
            job_id = shard["job_id"]
            record, pointer, record_node = self._shard_record(
                run_id, shard.get("node"), job_id)
            state = states.get(job_id, "missing")
            if job_id in lost_set:
                state = "lost"
            entries.append({
                "run_index": shard["run_index"], "job_id": job_id,
                "node": shard.get("node"), "state": state,
                "plan_status": record.get("plan_status")
                if isinstance(record, dict) else None,
                "score": record.get("score")
                if isinstance(record, dict) else None,
                "record": record, "record_node": record_node,
                "record_path": pointer,
                "result_path": str(
                    (self.result_dir(run_id, shard.get("node"), job_id)
                     / "result.json").relative_to(self.root))
                if shard.get("node") else None,
            })
        kept, duplicates = dedupe_shard_records(entries)
        received = [e for e in kept if isinstance(e.get("record"), dict)]
        missing = [e["run_index"] for e in entries
                   if not isinstance(e.get("record"), dict)]
        lost_indices = [e["run_index"] for e in entries
                        if e["state"] == "lost"]
        complete = (
            len(entries) == int(group.get("node_count") or len(entries))
            and not missing and not duplicates
            and all(e["state"] in TERMINAL_STATES for e in entries))
        verdict: dict[str, Any] = {
            "group_id": group.get("group_id"), "run_id": run_id,
            "state": "COMPLETE" if complete else "INCOMPLETE",
            "shards_expected": len(entries),
            "shards_received": len(received),
            "shards_lost": lost_indices,
            "shards_missing": missing,
            "duplicates": [
                {"run_index": e["run_index"], "node": e["node"],
                 "job_id": e["job_id"]} for e in duplicates],
            "completions": sum(
                1 for e in received if shard_completed(e["record"])),
            "score_total": sum(
                int((e["record"].get("score") or {}).get("total", 0))
                for e in received),
            "score_passed": sum(
                int((e["record"].get("score") or {}).get("passed", 0))
                for e in received),
            "shards": [
                {k: e[k] for k in ("run_index", "job_id", "node", "state",
                                   "plan_status", "score", "record_path",
                                   "result_path")}
                for e in entries],
            "evidence": {
                "group": str(self.group_path(run_id).relative_to(self.root)),
                "manifest": f"runs/{run_id}.json",
                "records": [e["record_path"] for e in received],
            },
            "finished_at": time.time(),
        }
        self.groups_dir.mkdir(parents=True, exist_ok=True)
        _save_json(self.group_verdict_path(run_id), verdict)
        return verdict

    def collect_group(
        self,
        run_id: str,
        *,
        timeout_s: float = 7200.0,
        poll_s: float = 5.0,
    ) -> dict[str, Any]:
        """Wait the group's run, then build + write its fan-in verdict.

        This is wait()'s successor shape for cooperative work: the
        per-job collection is exactly wait()'s, and the return is
        the ONE group verdict (build_group_verdict), with wait's
        own outcome (timed_out / infra_dead) carried on it -- a
        timed-out wait yields an INCOMPLETE verdict naming the
        non-terminal shards, never a hang or a softened state.
        """
        outcome = self.wait(run_id, timeout_s=timeout_s, poll_s=poll_s)
        verdict = self.build_group_verdict(
            run_id, outcome.get("states", {}), outcome.get("lost", []))
        verdict["wait"] = {
            "timed_out": outcome.get("timed_out", False),
            "infra_dead": outcome.get("infra_dead", False),
            "lost": outcome.get("lost", []),
        }
        if outcome.get("timed_out") or outcome.get("infra_dead"):
            verdict["state"] = "INCOMPLETE"
        _save_json(self.group_verdict_path(run_id), verdict)
        return verdict

def _validate_placement(
    placement: Any,
    census: dict[str, Any] | None = None,
) -> None:
    """Fail an unsatisfiable placement declaration by name, at submit.

    The class vocabulary, the resource vocabulary, and retryable are
    validated here; node eligibility is placement's job
    (choose_node), because eligibility depends on live telemetry the
    submitter may not be the one reading. When a census is supplied,
    a declaration no node in it could ever satisfy also fails here.
    """
    if not isinstance(placement, dict):
        raise FleetJobsError(f"placement must be a dict: {placement!r}")
    job_class = placement.get("class", "firm")
    if job_class not in JOB_CLASSES:
        raise FleetJobsError(
            f"unknown job class in placement: {job_class!r} "
            f"(known: {sorted(JOB_CLASSES)})"
        )
    queue_timeout = placement.get("queue_timeout_s")
    if "queue_timeout_s" in placement and (
            not isinstance(queue_timeout, (int, float))
            or isinstance(queue_timeout, bool) or queue_timeout <= 0):
        raise FleetJobsError(
            "placement.queue_timeout_s must be a positive number: "
            f"{queue_timeout!r}")
    # E4: a declared pool concurrency is validated by name at submit;
    # an oversubscribed or malformed declaration refuses the job.
    pool_profile_from_placement(placement)
    if census:
        # C5(c): a class no node's policy admits can never be
        # claimed -- refuse it here BY NAME instead of accepting
        # a permanently unplaceable job.
        if not any(policy_allows_class(node_policy_for(name, census),
                                       job_class)
                   for name in census):
            raise FleetJobsError(
                f"no node policy admits class {job_class!r}: every "
                "node in the census forbids it (policy/class "
                "intersection is empty)")
    if job_class == "spare":
        spare = placement.get("spare") or {}
        if not isinstance(spare, dict):
            raise FleetJobsError(f"placement.spare must be a dict: {spare!r}")
        ceiling = spare.get("max_load_per_core")
        if ceiling is not None and not (
            isinstance(ceiling, (int, float)) and ceiling > 0
        ):
            raise FleetJobsError(
                "placement.spare.max_load_per_core must be a positive "
                f"number: {ceiling!r}"
            )
        yield_mode = spare.get("yield", "kill")
        if yield_mode != "kill":
            raise FleetJobsError(
                f"placement.spare.yield: only 'kill' is supported: "
                f"{yield_mode!r}"
            )
    resources = placement.get("resources")
    if resources is not None:
        if not isinstance(resources, dict):
            raise FleetJobsError(
                f"placement.resources must be a dict: {resources!r}")
        for key in resources:
            if key not in RESOURCE_FIELDS:
                raise FleetJobsError(
                    f"unknown resource in placement.resources: {key!r} "
                    f"(known: {sorted(RESOURCE_FIELDS)})")
        cpu_slots = resources.get("cpu_slots")
        if "cpu_slots" in resources and (
            not isinstance(cpu_slots, int)
            or isinstance(cpu_slots, bool)
            or cpu_slots < 1
        ):
            raise FleetJobsError(
                "placement.resources.cpu_slots must be an integer "
                f">= 1: {cpu_slots!r}")
        mem_mib = resources.get("mem_mib")
        if "mem_mib" in resources and (
            not isinstance(mem_mib, int)
            or isinstance(mem_mib, bool)
            or mem_mib < 1
        ):
            raise FleetJobsError(
                "placement.resources.mem_mib must be a positive "
                f"integer: {mem_mib!r}")
        if census:
            max_slots, max_usable = _census_capacity_ceiling(census)
            if cpu_slots is not None and max_slots is not None \
                    and cpu_slots > max_slots:
                raise FleetJobsError(
                    f"placement.resources.cpu_slots={cpu_slots} never "
                    f"fits: no node in the census has more than "
                    f"{max_slots} slots")
            if mem_mib is not None and max_usable is not None \
                    and _quantize_mem_mib(mem_mib) > max_usable:
                raise FleetJobsError(
                    f"placement.resources.mem_mib={mem_mib} never "
                    f"fits: no node in the census has more than "
                    f"{max_usable} MiB usable memory")
    retryable = placement.get("retryable")
    if retryable is not None and not isinstance(retryable, bool):
        raise FleetJobsError(
            f"placement.retryable must be a bool: {retryable!r}")
    shed = placement.get("shed")
    if shed is not None:
        # B3: placement.shed {on: ["thermal", "pressure"]} -- absent
        # means never shed voluntarily. A shed without retryable
        # loses the run it meant to save, so it dies here BY NAME.
        if not isinstance(shed, dict):
            raise FleetJobsError(
                f"placement.shed must be a dict: {shed!r}")
        on = shed.get("on")
        if not isinstance(on, list) or not on:
            raise FleetJobsError(
                "placement.shed.on must be a non-empty list of "
                f"shed triggers: {on!r} (known: {sorted(SHED_TRIGGERS)})")
        for trigger in on:
            if trigger not in SHED_TRIGGERS:
                raise FleetJobsError(
                    f"unknown trigger in placement.shed.on: {trigger!r} "
                    f"(known: {sorted(SHED_TRIGGERS)})")
        if placement.get("retryable") is not True:
            raise FleetJobsError(
                "placement.shed requires placement.retryable: true "
                "(a shed requeues the job; a non-retryable job would "
                f"lose the run): retryable={placement.get('retryable')!r}")


def build_inputs_tar(files: dict[str, bytes]) -> bytes:
    """Pack ``{arcname: content}`` into a gzipped tar for a job spec.

    Arcnames are paths relative to the job scratch dir. Absolute
    paths and ``..`` escapes are rejected: inputs land in a scratch
    dir on an unprivileged node account and must stay there.
    """
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for arcname in sorted(files):
            _check_arcname(arcname)
            data = files[arcname]
            info = tarfile.TarInfo(name=arcname)
            info.size = len(data)
            info.mtime = 0
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _check_arcname(arcname: str) -> None:
    parts = Path(arcname).parts
    if not arcname or Path(arcname).is_absolute() or ".." in parts:
        raise FleetJobsError(f"unsafe input path: {arcname!r}")
