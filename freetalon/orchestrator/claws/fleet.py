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

from ..fleet_jobs import FleetJobsDispatcher, FleetJobsError, build_inputs_tar

CAPABILITY = "fleet"

_NAME = re.compile(r"[^A-Za-z0-9._-]+")


class FleetPlacementError(RuntimeError):
    """No census node satisfies the node's declared requirements."""


def _load_per_core(info: dict[str, Any]) -> float:
    """Live load normalised by cores; unknown load sorts last-but-finite."""
    metrics = info.get("metrics") or {}
    load = metrics.get("cpu_load")
    cores = info.get("cores") or 0
    if not isinstance(load, (int, float)) or not cores:
        return float("inf")
    return float(load) / float(cores)


def choose_node(
    census: dict[str, dict[str, Any]],
    healthy: list[str],
    *,
    min_cores: int = 0,
    min_ram_mib: int = 0,
    require_gpu: bool = False,
) -> tuple[str, dict[str, Any]]:
    """Pick the placement node from census facts, never a name.

    Eligible = healthy runner + census entry meeting the declared
    core/RAM floors (+ an advertised GPU when required). Among
    eligible nodes the lowest live load-per-core wins; ties break
    toward more cores, then name, so placement is deterministic for
    a given census snapshot.
    """
    eligible: list[tuple[float, int, str, dict[str, Any]]] = []
    rejected: list[str] = []
    for name in healthy:
        info = census.get(name)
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
        eligible.append((_load_per_core(info), -cores, name, info))
    if not eligible:
        detail = "; ".join(rejected) if rejected else "no healthy runners"
        raise FleetPlacementError(
            "fleet placement failed: no eligible node "
            f"(min_cores={min_cores}, min_ram_mib={min_ram_mib}, "
            f"require_gpu={require_gpu}): {detail}"
        )
    eligible.sort(key=lambda item: (item[0], item[1], item[2]))
    _load, _neg_cores, name, info = eligible[0]
    return name, info


def _sanitize_run_id(raw: str) -> str:
    cleaned = _NAME.sub("-", raw).strip("-._")
    return cleaned or "fleet-run"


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
                    "min_cores", "min_ram_mib", "require_gpu", "run_id"):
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
                    "min_cores", "min_ram_mib", "require_gpu"):
            if key in inputs and key not in config:
                config[key] = inputs[key]
        workdir_path = Path(workdir)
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
        timeout_s: float,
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
        try:
            node_name, info = choose_node(
                census,
                healthy,
                min_cores=min_cores,
                min_ram_mib=min_ram_mib,
                require_gpu=require_gpu,
            )
        except FleetPlacementError as exc:
            lineage["healthy_nodes"] = healthy
            return self._failure(lineage, str(exc))
        lineage["node"] = node_name
        lineage["placement"] = {
            "cores": info.get("cores"),
            "ram_mib": info.get("ram_mib"),
            "cpu_load": (info.get("metrics") or {}).get("cpu_load"),
            "healthy_nodes": healthy,
        }

        try:
            job_id = self._dispatcher.submit(
                run_id,
                node_name,
                argv,
                env={str(k): str(v) for k, v in env.items()},
                inputs_tar=build_inputs_tar(files) if files else None,
                timeout_s=timeout_s,
            )
        except FleetJobsError as exc:
            return self._failure(lineage, str(exc))
        lineage["job_id"] = job_id
        lineage["submitted_at"] = time.time()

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
