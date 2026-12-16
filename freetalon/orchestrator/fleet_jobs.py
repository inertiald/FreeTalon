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

A job spec is ``{job_id, run_id, node, argv, env, timeout_s,
submitted_at}`` plus an optional ``inputs.tar.gz`` beside it in the
pending directory. The node runner extracts inputs into a per-job
scratch dir, runs argv there, and posts back result.json
``{exit_code, timed_out, wall_s, stdout_tail, stderr_tail, ...}``
plus anything left under ``./outputs/``.

A spec may also carry an opaque ``meta`` object: application-defined
job metadata (a batch definition, payload/result schema references)
that the submitting application defines at runtime and the channel
stores verbatim — in the spec, in the run manifest, and (via the
spec) on the node. The channel never interprets it; when ``meta`` is
not supplied the spec and manifest shapes are byte-identical to the
original slice-1 contract.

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
        meta: dict[str, Any] | None = None,
    ) -> str:
        """Queue one job for ``node``; return its job_id.

        The job_id is ``<run_id>--<node>--<n>`` where n counts prior
        jobs for that node in the run manifest — the same derivation
        the operator CLI uses, so ids never collide across submitters
        sharing a run_id.

        ``meta`` is an opaque application-defined object stored
        verbatim in the spec and the manifest entry; the channel
        never reads it. Omit it and the stored shapes are unchanged.
        """
        if not _NAME.match(run_id):
            raise FleetJobsError(f"bad run id: {run_id!r}")
        if not _NAME.match(node):
            raise FleetJobsError(f"bad node name: {node!r}")
        if not argv or not all(isinstance(a, str) and a for a in argv):
            raise FleetJobsError("argv must be a non-empty list of strings")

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
        if meta is not None and not isinstance(meta, dict):
            raise FleetJobsError("meta must be a dict or None")
        spec = {
            "job_id": job_id,
            "run_id": run_id,
            "node": node,
            "argv": list(argv),
            "env": {str(k): str(v) for k, v in (env or {}).items()},
            "timeout_s": float(timeout_s),
            "submitted_at": time.time(),
        }
        if meta is not None:
            spec["meta"] = meta
        _save_json(job_dir / "spec.json", spec)
        if inputs_tar is not None:
            data = (
                inputs_tar
                if isinstance(inputs_tar, (bytes, bytearray))
                else Path(inputs_tar).read_bytes()
            )
            (job_dir / "inputs.tar.gz").write_bytes(bytes(data))
        entry = {"job_id": job_id, "node": node, "argv": list(argv),
                 "timeout_s": float(timeout_s)}
        if meta is not None:
            entry["meta"] = meta
        manifest.setdefault("jobs", []).append(entry)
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
