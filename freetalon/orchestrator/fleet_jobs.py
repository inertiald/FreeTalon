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
TERMINAL_STATES = frozenset({"done", "runner-failed", "lost", "done-noresult"})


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
    "temp_c", "running", "slots_used", "slots_total", "draining")


def telemetry_signal(payload: Any) -> dict[str, Any]:
    """Project a runner telemetry payload onto the signal fields.

    Each field degrades independently: an honestly typed value passes
    through, an absent or mistyped one becomes None (``draining``:
    False). A sensor that cannot be read is reported as None by the
    runner — never faked — and a malformed payload must not take the
    rest of the record down with it. The job server implements the
    same rule inline in ``_store_telemetry`` (it is a standalone
    operator tool and cannot import this package); this function is
    the contract the tests pin.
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

    return {
        "temp_c": _number(payload.get("temp_c")),
        "running": _count(payload.get("running")),
        "slots_used": _count(payload.get("slots_used")),
        "slots_total": _count(payload.get("slots_total")),
        "draining": payload.get("draining") is True,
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

    def healthy_nodes(self, max_age_s: float = 120.0) -> list[str]:
        """Nodes whose runner polled within ``max_age_s`` seconds."""
        now = time.time()
        return sorted(
            name
            for name, ts in self.load_seen().items()
            if isinstance(ts, (int, float)) and now - ts <= max_age_s
        )

    # -- submit --------------------------------------------------------
    def submit(
        self,
        run_id: str,
        node: str,
        argv: list[str],
        *,
        env: dict[str, str] | None = None,
        inputs_tar: bytes | Path | str | None = None,
        timeout_s: float = 3600.0,
        placement: dict[str, Any] | None = None,
    ) -> str:
        """Queue one job for ``node``; return its job_id.

        The job_id is ``<run_id>--<node>--<n>`` where n counts prior
        jobs for that node in the run manifest — the same derivation
        the operator CLI uses, so ids never collide across submitters
        sharing a run_id.
        """
        if not _NAME.match(run_id):
            raise FleetJobsError(f"bad run id: {run_id!r}")
        if not _NAME.match(node):
            raise FleetJobsError(f"bad node name: {node!r}")
        if not argv or not all(isinstance(a, str) and a for a in argv):
            raise FleetJobsError("argv must be a non-empty list of strings")

        if placement is not None:
            _validate_placement(placement)
        manifest_path = self.runs_dir / f"{run_id}.json"
        manifest = _load_json(
            manifest_path,
            {"run_id": run_id, "submitted_at": time.time(), "jobs": []},
        )
        idx = sum(1 for j in manifest.get("jobs", []) if j.get("node") == node)
        job_id = f"{run_id}--{node}--{idx}"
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
        if placement is not None:
            # Optional and additive: a job with no placement writes
            # exactly the slice-1 spec shape above, byte for byte.
            spec["placement"] = json.loads(json.dumps(placement))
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

    # -- state / wait --------------------------------------------------
    def run_jobs(self, run_id: str) -> list[dict[str, Any]] | None:
        manifest = _load_json(self.runs_dir / f"{run_id}.json", None)
        if manifest is None:
            return None
        return [dict(j, run_id=run_id) for j in manifest.get("jobs", [])]

    def job_state(self, job: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        """Derive one job's state from the directory layout."""
        run_id, node, job_id = job["run_id"], job["node"], job["job_id"]
        result = _load_json(
            self.result_dir(run_id, node, job_id) / "result.json", None
        )
        if result is not None:
            if result.get("state") == "runner-failed":
                return "runner-failed", result
            return "done", result
        claimed = self.claimed_dir / job_id
        if claimed.is_dir():
            info = _load_json(claimed / "claimed.json", {})
            age = time.time() - info.get("claimed_at", time.time())
            return "claimed", {"claimed_age_s": round(age)}
        if (self.pending_dir / job_id).is_dir():
            return "pending", {}
        if (self.done_dir / job_id).is_dir():
            return "done-noresult", {}
        return "missing", {}

    def wait(
        self,
        run_id: str,
        *,
        timeout_s: float = 7200.0,
        lost_after_s: float | None = None,
        dead_after_s: float = 180.0,
        poll_s: float = 5.0,
    ) -> dict[str, Any]:
        """Block until every job in the run is terminal.

        Returns ``{run_id, states: {job_id: state}, results:
        {job_id: result.json dict}, lost: [...], infra_dead: bool,
        timed_out: bool}`` and records final states + the lost list
        back into the run manifest, exactly as the operator CLI does.

        A job claimed longer than ``lost_after_s`` (default: its own
        timeout + 600s grace) with no result is declared lost — a
        dead node surfaces as a named loss, never a silent hole.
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
        while True:
            for job in jobs:
                job_id = job["job_id"]
                if job_id in lost:
                    states[job_id] = "lost"
                    continue
                state, detail = self.job_state(job)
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
                return {
                    "run_id": run_id,
                    "states": states,
                    "results": results,
                    "lost": sorted(lost),
                    "infra_dead": False,
                    "timed_out": False,
                }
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
                return {
                    "run_id": run_id,
                    "states": states,
                    "results": results,
                    "lost": sorted(lost),
                    "infra_dead": False,
                    "timed_out": True,
                }
            time.sleep(poll_s)


def _validate_placement(placement: Any) -> None:
    """Fail an unsatisfiable placement declaration by name, at submit.

    Only the class vocabulary is validated here; node eligibility is
    placement's job (choose_node), because eligibility depends on
    live telemetry the submitter may not be the one reading.
    """
    if not isinstance(placement, dict):
        raise FleetJobsError(f"placement must be a dict: {placement!r}")
    job_class = placement.get("class", "firm")
    if job_class not in JOB_CLASSES:
        raise FleetJobsError(
            f"unknown job class in placement: {job_class!r} "
            f"(known: {sorted(JOB_CLASSES)})"
        )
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
