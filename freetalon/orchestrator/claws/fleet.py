"""FleetClaw — the executor's node-dispatch seam onto the fleet.

Slice 2 of the fleet job channel: a plan node assigned to the
``fleet`` claw is translated into a generic job spec and executed on
a fleet node through the channel slice 1 proved:

- argv/env come from the node's claw config (``inputs["argv"]`` /
  ``inputs["env"]``, or nested under ``inputs["fleet"]``);
- input files come from the node's declared inputs
  (``inputs["input_files"]``: paths relative to the node workdir /
  run dir, or ``{"src": ..., "dest": ...}`` pairs) and ship as the
  job's ``inputs.tar.gz``;
- artifacts the job leaves under ``outputs/`` on the node are mapped
  back onto the node's declared outputs in the workdir
  (``inputs["outputs"]`` for the handler form, ``node.outputs`` for
  :meth:`FleetClaw.execute_plan_node`);
- exit state and artifacts return as the handler result dict, which
  the executor merges into the plan node's record — including full
  lineage under ``result["fleet"]`` (run_id, job_id, node, placement
  inputs), so the run record names exactly which job ran where.

Placement reads the census (cores / RAM / live load) and runner
liveness, never a node name: any healthy node satisfying the node's
declared requirements (``min_cores``, ``min_ram_mib``) is eligible,
and the least-loaded eligible node wins. A ``gpu`` requirement is
honoured only when a census entry advertises one — until then such a
node fails placement by name rather than silently landing on a
CPU-only node.

A gate-parked branch is simply a job not yet submitted: this claw
runs only when the executor dispatches the node, so best-effort
completion (parked branches, SKIPPED dependents) composes with the
channel without new machinery.

Live telemetry: the dispatcher also publishes ``telemetry.json``
(server-derived from the runners' 30s counter posts). Placement
merges it over the census snapshot when it is fresh (<=90s): the
census metrics are a 2026-12-13 snapshot, so a fresh live ``load1``
is the honest load signal. Census ``node_policy`` is a donor
property: ``firm`` (default) takes any job, ``spare-only`` takes
only spare-class jobs through this claw, ``none`` takes nothing
through this claw. (The operator CLI's named-node submissions are
not policy-bound, matching how the suite gate already works.)

Spare class (QUEUE O slice 1): a node may declare
``job_class: "spare"`` (or ``placement: {"class": "spare", ...}``).
A spare job is eligible only where FRESH live telemetry shows
load-per-core below its ceiling (``spare_max_load_per_core``,
default 0.5) and policy allows it; without fresh telemetry it fails
placement by name rather than trusting the stale census. The spec
carries the placement block so the node runner can run its yield
loop (kill after 2 consecutive hot samples, result ``yielded``).

Submission goes through the dispatcher library
(:mod:`freetalon.orchestrator.fleet_jobs`, imported — never shelled),
same spec/manifest/result.json contract as the operator CLI.
"""

from __future__ import annotations

import re
import shutil
import time
from pathlib import Path
from typing import Any

from ..fleet_jobs import (
    DEFAULT_QUEUE_TIMEOUT_S,
    FleetJobsDispatcher,
    FleetJobsError,
    build_inputs_tar,
    node_policy_for,
    placement_score,
    policy_allows_class,
)

CAPABILITY = "fleet"

_NAME = re.compile(r"[^A-Za-z0-9._-]+")


class FleetPlacementError(RuntimeError):
    """No census node satisfies the node's declared requirements.

    Slice C C3: the error splits by cause. ``permanent`` is True
    when no node could ever take the job as declared (never-fits,
    policy-empty, census floors, no GPU advertised) -- failing at
    once BY NAME is correct. ``transient`` is True when at least
    one node passes every permanent check but all such nodes are
    busy/hot/draining right now -- the claw then queues the job
    as a pool job instead of failing the plan node.
    """

    def __init__(self, message: str, *, permanent: bool = False,
                 transient: bool = False) -> None:
        super().__init__(message)
        self.permanent = permanent
        self.transient = transient


def _load_per_core(info: dict[str, Any]) -> float:
    """Live load normalised by cores; unknown load sorts last-but-finite."""
    metrics = info.get("metrics") or {}
    load = metrics.get("cpu_load")
    cores = info.get("cores") or 0
    if not isinstance(load, (int, float)) or not cores:
        return float("inf")
    return float(load) / float(cores)


#: Telemetry fresher than this (seconds) overrides census metrics.
TELEMETRY_MAX_AGE_S = 90.0

#: Default spare ceiling: load-per-core a donor must sit below.
DEFAULT_SPARE_MAX_LOAD_PER_CORE = 0.5


def merge_live_telemetry(
    census: dict[str, dict[str, Any]],
    telemetry: dict[str, dict[str, Any]] | None,
    *,
    now: float | None = None,
    max_age_s: float = TELEMETRY_MAX_AGE_S,
) -> dict[str, dict[str, Any]]:
    """Census with fresh live telemetry merged over its metrics.

    Returns a new dict; the input census is not mutated. A node's
    entry gains a ``live`` sub-dict (the telemetry record plus its
    age) and its ``metrics.cpu_load`` becomes the live ``load1``
    when the telemetry record is fresh (age <= ``max_age_s``) and
    carries one. Stale or missing telemetry leaves the census entry
    exactly as it was \u2014 placement then behaves as it did before
    live telemetry existed.
    """
    if not telemetry:
        return {name: dict(info) for name, info in census.items()}
    now = time.time() if now is None else now
    merged: dict[str, dict[str, Any]] = {}
    for name, info in census.items():
        entry = dict(info)
        record = telemetry.get(name)
        if isinstance(record, dict):
            ts = record.get("ts")
            if isinstance(ts, (int, float)) and now - float(ts) <= max_age_s:
                live = dict(record)
                live["age_s"] = round(now - float(ts), 1)
                entry["live"] = live
                load1 = record.get("load1")
                metrics = dict(entry.get("metrics") or {})
                if isinstance(load1, (int, float)):
                    metrics["cpu_load"] = float(load1)
                # Slice C C1 (gap C3): live free RAM and CPU busy
                # merge alongside load1 under the same freshness
                # rule, so placement can see them.
                for field in ("mem_avail_pct", "cpu_busy_pct"):
                    value = record.get(field)
                    if isinstance(value, (int, float)) \
                            and not isinstance(value, bool):
                        metrics[field] = float(value)
                if metrics != (entry.get("metrics") or {}):
                    entry["metrics"] = metrics
        merged[name] = entry
    return merged


def _rank_nodes(
    census: dict[str, dict[str, Any]],
    healthy: list[str],
    *,
    min_cores: int = 0,
    min_ram_mib: int = 0,
    require_gpu: bool = False,
    telemetry: dict[str, dict[str, Any]] | None = None,
    job_class: str = "firm",
    spare_max_load_per_core: float | None = None,
    now: float | None = None,
    cpu_slots: int | None = None,
    mem_mib: int | None = None,
) -> tuple[str, dict[str, Any], list[tuple[str, tuple]]]:
    """Rank eligible nodes; return (winner, info, ranked scores).

    Feasibility and scoring are the shared Slice C contract
    (:func:`freetalon.orchestrator.fleet_jobs.placement_score`);
    this function adds only the claw's census floors (cores / RAM /
    GPU advertisement, checked first, in their historical order and
    wording) and the final ranking rule:

    - when any eligible node carries a fresh temperature, the
      contract tuple decides (temp band, best fit, load-per-core,
      live free RAM, name);
    - when NO eligible node carries one, the historical ranking
      stands unchanged: lowest live load-per-core, ties toward
      more cores, then name.
    """
    if job_class not in ("firm", "spare"):
        raise FleetPlacementError(
            f"fleet placement failed: unknown job class {job_class!r} "
            "(known: 'firm', 'spare')",
            permanent=True,
        )
    now = time.time() if now is None else now
    merged = merge_live_telemetry(census, telemetry, now=now)
    offer: dict[str, Any] = {"class": job_class}
    if cpu_slots is not None:
        offer["cpu_slots"] = cpu_slots
    if mem_mib is not None:
        offer["mem_mib"] = mem_mib
    if spare_max_load_per_core is not None:
        offer["spare_max_load_per_core"] = spare_max_load_per_core
    eligible: list[tuple[tuple, str, dict[str, Any]]] = []
    rejected: list[str] = []
    potential = 0  # nodes passing every PERMANENT check (C3 split)
    for name in healthy:
        info = merged.get(name)
        if info is None:
            rejected.append(f"{name}: healthy but absent from census")
            continue
        cores = info.get("cores") or 0
        ram = info.get("ram_mib") or 0
        if cores < min_cores:
            rejected.append(f"{name}: cores {cores} < {min_cores}")
            continue
        if ram < min_ram_mib:
            rejected.append(f"{name}: ram_mib {ram} < {min_ram_mib}")
            continue
        if require_gpu and not info.get("gpu"):
            rejected.append(f"{name}: no GPU advertised in census")
            continue
        # C3 permanent checks for this node: policy admits the
        # class, declared cpu_slots fit the node's TOTAL budget
        # (not its free slots), declared mem fits usable memory.
        entry = census.get(name) or {}
        permanent_ok = policy_allows_class(
            node_policy_for(name, census), job_class)
        if permanent_ok and cpu_slots is not None:
            total = entry.get("slots")
            if not isinstance(total, int) or isinstance(total, bool) \
                    or total < 1:
                total = max(1, cores // 2) if cores else 1
            if cpu_slots > total:
                permanent_ok = False
        if permanent_ok and mem_mib is not None:
            reserved = entry.get("reserved_mem_mib")
            if not isinstance(reserved, (int, float)) \
                    or isinstance(reserved, bool) or reserved < 0:
                import math as _math
                reserved = max(1024, _math.ceil(ram * 0.10)) if ram else 0
            if mem_mib > int(ram) - int(reserved):
                permanent_ok = False
        if permanent_ok:
            potential += 1
        feasible, rejection, score = placement_score(
            offer, name, census.get(name) or {},
            (telemetry or {}).get(name), now)
        if not feasible:
            rejected.append(str(rejection))
            continue
        assert score is not None
        eligible.append((score, name, info))
    if not eligible:
        detail = "; ".join(rejected) if rejected else "no healthy runners"
        raise FleetPlacementError(
            "fleet placement failed: no eligible node "
            f"(min_cores={min_cores}, min_ram_mib={min_ram_mib}, "
            f"require_gpu={require_gpu}, class={job_class}): {detail}",
            permanent=potential == 0, transient=potential > 0,
        )
    if any(score[0] < 2 for score, _n, _i in eligible):
        eligible.sort(key=lambda item: item[0])
    else:
        eligible.sort(key=lambda item: (
            _load_per_core(item[2]), -(item[2].get("cores") or 0),
            item[1]))
    ranked = [(name, score) for score, name, _i in eligible]
    _score, name, info = eligible[0]
    return name, info, ranked


def choose_node(
    census: dict[str, dict[str, Any]],
    healthy: list[str],
    *,
    min_cores: int = 0,
    min_ram_mib: int = 0,
    require_gpu: bool = False,
    telemetry: dict[str, dict[str, Any]] | None = None,
    job_class: str = "firm",
    spare_max_load_per_core: float | None = None,
    now: float | None = None,
    cpu_slots: int | None = None,
    mem_mib: int | None = None,
) -> tuple[str, dict[str, Any]]:
    """Pick the placement node from census facts, never a name.

    Eligible = healthy runner + census entry meeting the declared
    core/RAM floors (+ an advertised GPU when required) + census
    ``node_policy`` allowing the job's class + declared fit when
    the caller declares resources (slice 4): ``cpu_slots`` must fit
    the node's free slots (census slots minus fresh live
    ``slots_used``) and ``mem_mib`` its usable memory (RAM minus
    reserve), each rejection named. A node whose FRESH live
    temperature is at/above its census ceiling is ineligible while
    hot — pool spill and addressed placement share that rule.

    Ranking is the shared Slice C scoring contract
    (:func:`placement_score`): temp band, best fit, load-per-core,
    live free RAM, name — except when NO eligible node carries a
    fresh temperature, where the historical ranking stands
    (lowest live load-per-core, ties toward more cores, then
    name). Load-per-core is also the spare-class gate below.

    A ``spare`` job additionally requires fresh live telemetry on
    the node showing load-per-core strictly below
    ``spare_max_load_per_core`` (default
    :data:`DEFAULT_SPARE_MAX_LOAD_PER_CORE`): donated capacity is
    only claimed on evidence, never on a stale census.
    """
    name, info, _ranked = _rank_nodes(
        census, healthy, min_cores=min_cores, min_ram_mib=min_ram_mib,
        require_gpu=require_gpu, telemetry=telemetry,
        job_class=job_class,
        spare_max_load_per_core=spare_max_load_per_core, now=now,
        cpu_slots=cpu_slots, mem_mib=mem_mib)
    return name, info


def _sanitize_run_id(raw: str) -> str:
    cleaned = _NAME.sub("-", raw).strip("-._")
    return cleaned or "fleet-run"



def _placement_config(config: dict[str, Any]) -> tuple[str, float | None]:
    """Normalise the spare-class declaration from a node's config.

    Accepts ``job_class`` / ``class`` keys, a nested ``placement``
    dict (the spec shape), and ``spare_max_load_per_core`` /
    ``spare: {"max_load_per_core": ...}``. Returns (job_class,
    ceiling-or-None); None ceiling means the placement default.
    """
    placement = config.get("placement") or {}
    if not isinstance(placement, dict):
        placement = {}
    job_class = str(
        config.get("job_class") or config.get("class")
        or placement.get("class") or "firm"
    )
    spare = config.get("spare") or placement.get("spare") or {}
    if not isinstance(spare, dict):
        spare = {}
    ceiling = config.get("spare_max_load_per_core")
    if ceiling is None:
        ceiling = spare.get("max_load_per_core")
    return job_class, (float(ceiling) if ceiling is not None else None)


def _queue_timeout_config(config: dict[str, Any]) -> float | None:
    """Declared queue_timeout_s from a node's claw config (C3).

    Accepts a top-level ``queue_timeout_s`` key or the spec-shaped
    ``placement: {"queue_timeout_s": ...}``. Invalid values are
    ignored here -- submit-side validation names them when a spec
    is built from them; None means the channel default applies.
    """
    placement = config.get("placement") or {}
    if not isinstance(placement, dict):
        placement = {}
    value = config.get("queue_timeout_s",
                       placement.get("queue_timeout_s"))
    if isinstance(value, (int, float)) and not isinstance(value, bool) \
            and value > 0:
        return float(value)
    return None


def _declared_resources(
    config: dict[str, Any],
) -> tuple[int | None, int | None]:
    """Declared (cpu_slots, mem_mib) from a node's claw config.

    Accepts top-level ``cpu_slots`` / ``mem_mib`` keys, a
    ``resources`` dict, or the spec-shaped
    ``placement: {"resources": {...}}`` (gap C2: these declarations
    exist in plan configs but, before Slice C C1, never reached
    placement). Invalid values are ignored here -- submit-side
    validation names them when a spec is built from them.
    """
    placement = config.get("placement") or {}
    if not isinstance(placement, dict):
        placement = {}
    resources = config.get("resources") or placement.get("resources") or {}
    if not isinstance(resources, dict):
        resources = {}

    def _value(key: str) -> int | None:
        value = config.get(key, resources.get(key))
        if isinstance(value, int) and not isinstance(value, bool) \
                and value >= 1:
            return value
        return None

    return _value("cpu_slots"), _value("mem_mib")


def _score_for_lineage(score: tuple) -> list:
    """A score tuple as JSON-safe lineage (inf load -> None)."""
    return [None if isinstance(v, float) and v == float("inf") else v
            for v in score]


class FleetClaw:
    """Executes plan nodes on fleet nodes through the job channel."""

    def __init__(
        self,
        dispatcher: FleetJobsDispatcher | None = None,
        *,
        healthy_max_age_s: float = 120.0,
        wait_poll_s: float = 5.0,
    ) -> None:
        self._dispatcher = dispatcher or FleetJobsDispatcher()
        self._healthy_max_age_s = healthy_max_age_s
        self._wait_poll_s = wait_poll_s

    # -- executor handler form: dict -> dict --------------------------
    def handler(self, inputs: dict[str, Any]) -> dict[str, Any]:
        """ToolRegistry handler. Never raises for job-level failure:
        a failed/lost/unplaceable job returns a named ``status`` so
        measurement — not an exception path — decides the node."""
        config = dict(inputs.get("fleet") or {})
        for key in ("argv", "env", "input_files", "outputs",
                    "min_cores", "min_ram_mib", "require_gpu", "run_id",
                    "job_class", "class", "placement", "spare",
                    "spare_max_load_per_core", "cpu_slots", "mem_mib",
                    "resources", "queue_timeout_s"):
            if key in inputs and key not in config:
                config[key] = inputs[key]
        workdir = Path(str(inputs.get("workdir") or "."))
        run_dir = inputs.get("run_dir")
        timeout_s = float(inputs.get("timeout_s") or config.get("timeout_s") or 3600)
        node_id = str(config.get("node_id") or inputs.get("node_id") or "node")
        run_id = _sanitize_run_id(
            str(config.get("run_id") or inputs.get("run_id")
                or f"fleet-{node_id}-{int(time.time())}")
        )
        job_class, spare_ceiling = _placement_config(config)
        decl_cpu, decl_mem = _declared_resources(config)
        return self._execute(
            run_id=run_id,
            node_id=node_id,
            argv=config.get("argv"),
            env=config.get("env") or {},
            input_files=config.get("input_files") or [],
            declared_outputs=list(config.get("outputs") or []),
            min_cores=int(config.get("min_cores") or 0),
            min_ram_mib=int(config.get("min_ram_mib") or 0),
            require_gpu=bool(config.get("require_gpu")),
            job_class=job_class,
            spare_max_load_per_core=spare_ceiling,
            cpu_slots=decl_cpu,
            mem_mib=decl_mem,
            queue_timeout_s=_queue_timeout_config(config),
            timeout_s=timeout_s,
            workdir=workdir,
            search_dirs=[workdir] + ([Path(str(run_dir))] if run_dir else []),
        )

    # -- plan-node form -------------------------------------------------
    def execute_plan_node(
        self,
        node: Any,
        *,
        run_id: str,
        workdir: Path | str,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        """Execute one plan node (duck-typed: id/inputs/outputs/timeout_s).

        Returns the same record dict the handler returns; the caller
        merges it into the plan node's record, which is where the
        run_id/job_id lineage lands.
        """
        inputs = dict(getattr(node, "inputs", None) or {})
        config = dict(inputs.get("fleet") or {})
        for key in ("argv", "env", "input_files",
                    "min_cores", "min_ram_mib", "require_gpu",
                    "job_class", "class", "placement", "spare",
                    "spare_max_load_per_core", "cpu_slots", "mem_mib",
                    "resources", "queue_timeout_s"):
            if key in inputs and key not in config:
                config[key] = inputs[key]
        workdir_path = Path(workdir)
        job_class, spare_ceiling = _placement_config(config)
        decl_cpu, decl_mem = _declared_resources(config)
        return self._execute(
            run_id=_sanitize_run_id(run_id),
            node_id=str(getattr(node, "id", "node")),
            argv=config.get("argv"),
            env=config.get("env") or {},
            input_files=config.get("input_files") or [],
            declared_outputs=list(getattr(node, "outputs", None) or []),
            min_cores=int(config.get("min_cores") or 0),
            min_ram_mib=int(config.get("min_ram_mib") or 0),
            require_gpu=bool(config.get("require_gpu")),
            job_class=job_class,
            spare_max_load_per_core=spare_ceiling,
            cpu_slots=decl_cpu,
            mem_mib=decl_mem,
            queue_timeout_s=_queue_timeout_config(config),
            timeout_s=float(
                timeout_s
                or getattr(node, "timeout_s", None)
                or config.get("timeout_s")
                or 3600
            ),
            workdir=workdir_path,
            search_dirs=[workdir_path],
        )

    # -- core -----------------------------------------------------------
    def _execute(
        self,
        *,
        run_id: str,
        node_id: str,
        argv: Any,
        env: dict[str, Any],
        input_files: list[Any],
        declared_outputs: list[str],
        min_cores: int,
        min_ram_mib: int,
        require_gpu: bool,
        job_class: str = "firm",
        spare_max_load_per_core: float | None = None,
        cpu_slots: int | None = None,
        mem_mib: int | None = None,
        queue_timeout_s: float | None = None,
        timeout_s: float = 3600.0,
        workdir: Path,
        search_dirs: list[Path],
    ) -> dict[str, Any]:
        lineage: dict[str, Any] = {"run_id": run_id, "plan_node": node_id}
        if not argv or not isinstance(argv, (list, tuple)):
            return self._failure(
                lineage,
                "fleet claw requires 'argv' (list of strings) in the "
                "node's claw config",
            )
        argv = [str(a) for a in argv]

        try:
            files = self._collect_inputs(input_files, search_dirs)
        except FleetJobsError as exc:
            return self._failure(lineage, str(exc))

        census = self._dispatcher.load_census()
        healthy = self._dispatcher.healthy_nodes(self._healthy_max_age_s)
        telemetry = self._dispatcher.load_telemetry()
        # Gap C2 + C3: the placement spec (declared resources, and
        # the declared queue bound when one is given) is built
        # BEFORE placement, because the transient-queue path below
        # submits this same spec as a pool job.
        resources_spec: dict[str, Any] = {}
        if cpu_slots is not None:
            resources_spec["cpu_slots"] = cpu_slots
        if mem_mib is not None:
            resources_spec["mem_mib"] = mem_mib
        placement_spec = None
        if job_class == "spare":
            placement_spec = {
                "kind": "single",
                "class": "spare",
                "spare": {
                    "max_load_per_core": (
                        spare_max_load_per_core
                        if spare_max_load_per_core is not None
                        else DEFAULT_SPARE_MAX_LOAD_PER_CORE
                    ),
                    "yield": "kill",
                },
            }
            if resources_spec:
                placement_spec["resources"] = resources_spec
        elif resources_spec:
            placement_spec = {
                "kind": "single",
                "class": "firm",
                "resources": resources_spec,
            }
        if queue_timeout_s is not None:
            if placement_spec is None:
                placement_spec = {"kind": "single", "class": job_class}
            placement_spec["queue_timeout_s"] = queue_timeout_s
        job_id: str | None = None
        try:
            node_name, info, ranked = _rank_nodes(
                census,
                healthy,
                min_cores=min_cores,
                min_ram_mib=min_ram_mib,
                require_gpu=require_gpu,
                telemetry=telemetry,
                job_class=job_class,
                spare_max_load_per_core=spare_max_load_per_core,
                cpu_slots=cpu_slots,
                mem_mib=mem_mib,
            )
        except FleetPlacementError as exc:
            lineage["healthy_nodes"] = healthy
            if not exc.transient:
                # Never-fits / policy-empty: fail at once BY NAME.
                return self._failure(lineage, str(exc))
            # C3 transient: the feasible set is non-empty but every
            # feasible node is busy/hot right now. Submit as a POOL
            # job and wait out the queue bound; if it is claimed in
            # that window, fall through to the normal wait with the
            # claiming node as node_name.
            bound = queue_timeout_s if queue_timeout_s is not None \
                else float(DEFAULT_QUEUE_TIMEOUT_S)
            pool_placement = dict(placement_spec) if placement_spec \
                else {"class": job_class}
            pool_placement["queue_timeout_s"] = bound
            try:
                job_id = self._dispatcher.submit(
                    run_id, None, argv,
                    env={str(k): str(v) for k, v in env.items()},
                    inputs_tar=build_inputs_tar(files) if files else None,
                    timeout_s=timeout_s, placement=pool_placement)
            except FleetJobsError as submit_exc:
                return self._failure(lineage, str(submit_exc))
            submitted_at = time.time()
            lineage.update({
                "job_id": job_id, "submitted_at": submitted_at,
                "queued": True, "queue_timeout_s": bound,
                "placement_error": str(exc)})
            job_ref = {"run_id": run_id, "node": None,
                       "job_id": job_id}
            while True:
                state, detail = self._dispatcher.job_state(job_ref)
                age = time.time() - submitted_at
                if state == "claimed":
                    import json as _json
                    try:
                        claimed = _json.loads((
                            self._dispatcher.claimed_dir / job_id
                            / "claimed.json").read_text())
                    except (OSError, ValueError):
                        claimed = {}
                    node_name = claimed.get("node") or ""
                    info = census.get(node_name) or {}
                    ranked = []
                    lineage["node"] = node_name
                    lineage["queue_age_s"] = round(age, 3)
                    break
                if state in ("done", "runner-failed"):
                    node_name = str(detail.get("node") or "")
                    info = census.get(node_name) or {}
                    ranked = []
                    lineage["node"] = node_name
                    lineage["queue_age_s"] = round(age, 3)
                    break
                if state == "queue-expired" or age >= bound:
                    lineage["queue_age_s"] = round(age, 3)
                    return self._failure(
                        lineage,
                        f"fleet job {job_id} queued for "
                        f"{age:.1f}s without a claim (queue bound "
                        f"{bound}s): {exc}",
                        status="queued")
                time.sleep(self._wait_poll_s)
        lineage["node"] = node_name
        live = info.get("live") or {}
        lineage["placement"] = {
            "cores": info.get("cores"),
            "ram_mib": info.get("ram_mib"),
            "cpu_load": (info.get("metrics") or {}).get("cpu_load"),
            "healthy_nodes": healthy,
            "class": job_class,
            "node_policy": info.get("node_policy") or "firm",
            "live_load1": live.get("load1"),
            "live_cpu_busy_pct": live.get("cpu_busy_pct"),
            "telemetry_age_s": live.get("age_s"),
            # Slice C C1: the placement is auditable -- the winner's
            # score tuple and the runner-up's ride in lineage.
            "score": _score_for_lineage(ranked[0][1]) if ranked else None,
            "runner_up": (
                {"node": ranked[1][0],
                 "score": _score_for_lineage(ranked[1][1])}
                if len(ranked) > 1 else None
            ),
            "declared_cpu_slots": cpu_slots,
            "declared_mem_mib": mem_mib,
        }
        if job_id is None:
            try:
                job_id = self._dispatcher.submit(
                    run_id,
                    node_name,
                    argv,
                    env={str(k): str(v) for k, v in env.items()},
                    inputs_tar=build_inputs_tar(files) if files else None,
                    timeout_s=timeout_s,
                    placement=placement_spec,
                )
            except FleetJobsError as exc:
                return self._failure(lineage, str(exc))
            lineage["submitted_at"] = time.time()
        lineage["job_id"] = job_id

        # The node's timeout governs the whole dispatch (queue + run):
        # the executor's hard timeout is effective_timeout + 15s grace,
        # and only a handler-returned status "timeout" is exempt from
        # it. So wait at most timeout_s + 10s and report timeout
        # ourselves; the job may still finish on the node afterwards,
        # with artifacts recoverable from the results dir via the
        # job_id recorded in lineage.
        outcome = self._dispatcher.wait(
            run_id,
            timeout_s=timeout_s + 10,
            poll_s=self._wait_poll_s,
        )
        state = outcome["states"].get(job_id, "missing")
        result = outcome["results"].get(job_id) or {}
        lineage["job_state"] = state
        if outcome["infra_dead"]:
            return self._failure(
                lineage,
                "fleet job channel dead: job server down and zero "
                f"results (job {job_id} left queued for store-and-forward)",
                status="failed",
            )
        if state == "lost":
            return self._failure(
                lineage,
                f"fleet job {job_id} lost: claimed on {node_name} past "
                "its lost-after grace with no result",
            )
        if outcome["timed_out"] or state not in ("done", "runner-failed"):
            return self._failure(
                lineage,
                f"fleet job {job_id} did not finish (state={state})",
                status="timeout",
            )
        if state == "runner-failed":
            detail = result.get("detail") or "runner failed without detail"
            return self._failure(
                lineage, f"fleet runner on {node_name} failed: {detail}"
            )

        if result.get("yielded"):
            lineage["yielded"] = True
            return self._failure(
                lineage,
                f"fleet spare job {job_id} yielded on {node_name}: "
                "donor load reached the declared ceiling and the "
                "runner killed it (result carries yielded=true)",
            )
        exit_code = result.get("exit_code")
        record: dict[str, Any] = {
            "exit_code": exit_code,
            "stdout": result.get("stdout_tail") or "",
            "stderr": result.get("stderr_tail") or "",
            "fleet": lineage,
        }
        if result.get("timed_out"):
            record["status"] = "timeout"
            record["error"] = (
                f"fleet job {job_id} timed out on {node_name} "
                f"after {timeout_s}s (runner killed the process group)"
            )
            return record

        artifacts, missing = self._map_artifacts(
            run_id, node_name, job_id, declared_outputs, workdir
        )
        record["artifacts"] = artifacts
        if missing:
            record["missing_outputs"] = missing
        if exit_code != 0:
            record["status"] = "failed"
            record["error"] = (
                f"fleet job {job_id} on {node_name} exited {exit_code}"
            )
        elif missing:
            record["status"] = "failed"
            record["error"] = (
                f"fleet job {job_id} on {node_name} exited 0 but "
                f"declared outputs are missing: {', '.join(missing)}"
            )
        else:
            record["status"] = "completed"
        return record

    # -- pieces ---------------------------------------------------------
    @staticmethod
    def _failure(
        lineage: dict[str, Any], message: str, *, status: str = "failed"
    ) -> dict[str, Any]:
        return {
            "status": status,
            "exit_code": None,
            "stdout": "",
            "stderr": message,
            "error": message,
            "fleet": lineage,
        }

    @staticmethod
    def _collect_inputs(
        input_files: list[Any], search_dirs: list[Path]
    ) -> dict[str, bytes]:
        """Declared input files -> {arcname: bytes} for inputs.tar.gz."""
        files: dict[str, bytes] = {}
        for entry in input_files:
            if isinstance(entry, dict):
                src = str(entry.get("src") or "")
                dest = str(entry.get("dest") or src)
            else:
                src = dest = str(entry)
            if not src:
                raise FleetJobsError(f"bad input_files entry: {entry!r}")
            path = Path(src)
            if not path.is_absolute():
                for base in search_dirs:
                    candidate = base / src
                    if candidate.is_file():
                        path = candidate
                        break
            if not path.is_file():
                raise FleetJobsError(
                    f"declared input file not found: {src!r} "
                    f"(searched {[str(d) for d in search_dirs]})"
                )
            files[dest] = path.read_bytes()
        return files

    def _map_artifacts(
        self,
        run_id: str,
        node_name: str,
        job_id: str,
        declared_outputs: list[str],
        workdir: Path,
    ) -> tuple[dict[str, str], list[str]]:
        """Copy returned outputs/** onto the declared output paths.

        A declared output ``x`` (or ``outputs/x``) is satisfied by
        ``outputs/x`` in the job result; it lands at ``workdir/x``
        (resp. ``workdir/outputs/x``) so downstream nodes and
        criteria read it where the plan declared it. Undeclared
        artifacts still land under ``workdir/outputs/`` and are
        recorded — nothing the job produced is silently dropped.
        """
        result_outputs = (
            self._dispatcher.result_dir(run_id, node_name, job_id) / "outputs"
        )
        returned: dict[str, Path] = {}
        if result_outputs.is_dir():
            for path in sorted(result_outputs.rglob("*")):
                if path.is_file():
                    returned[path.relative_to(result_outputs).as_posix()] = path
        artifacts: dict[str, str] = {}
        missing: list[str] = []
        consumed: set[str] = set()
        for declared in declared_outputs:
            rel = declared[len("outputs/"):] if declared.startswith("outputs/") else declared
            source = returned.get(rel)
            if source is None:
                missing.append(declared)
                continue
            dest = workdir / declared
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, dest)
            artifacts[declared] = str(dest)
            consumed.add(rel)
        for rel, source in returned.items():
            if rel in consumed:
                continue
            dest = workdir / "outputs" / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, dest)
            artifacts[f"outputs/{rel}"] = str(dest)
        return artifacts, missing


def register_fleet_claw(
    registry: Any,
    dispatcher: FleetJobsDispatcher | None = None,
) -> FleetClaw:
    """Register the ``fleet`` capability on a ToolRegistry.

    Registration is unconditional: on a machine with no fleet census
    the handler returns a named placement failure (measurement
    decides the node) instead of an unknown-capability scaffold
    detour. The dispatcher root resolves lazily from the environment
    at construction (see fleet_jobs.default_fleet_root).
    """
    claw = FleetClaw(dispatcher)
    registry.register(CAPABILITY, claw.handler)
    return claw
