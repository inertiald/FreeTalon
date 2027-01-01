#!/usr/bin/env python3
"""Clean-room runner provenance & SHA-256 hash recorder / variance comparator.

Closes BOARD.md INTAKE (2026-12-23):
  Runner-hash recording gap — clean-room run directories did not record the
  ``cleanroom-node-run.sh`` SHA-256 hash in ``driver.log`` and ``result.json``
  at launch, forcing node-side archaeology during the ``c369901`` variance
  diagnosis (runner v3 geometry vs v4 fix).

Pure-stdlib, INTAKE #21-compliant (lives in ``scripts/``, zero ``freetalon/``
core modifications).

CLI usage:
    python3 scripts/cleanroom_provenance.py stamp \\
        --run-dir /path/to/run_dir \\
        --runner /path/to/cleanroom-node-run.sh \\
        --commit <sha> [--node <node_id>] [--driver /path/to/cleanroom-gate.sh] \\
        [--work-dir <dir>] [--tmpdir <dir>] [--sys-path-0 <dir>] [--json]

    python3 scripts/cleanroom_provenance.py compare \\
        --run-a /path/to/run_dir_a \\
        --run-b /path/to/run_dir_b [--json]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import sys
import tempfile
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


PROVENANCE_SCHEMA_VERSION = 1
DRIVER_LOG_PREFIX = "CLEANROOM_PROVENANCE"
CHUNK_SIZE = 65536


def sha256_file(path: Path) -> Tuple[str, int]:
    """Return ``(hex_sha256, size_bytes)`` for ``path`` using streaming reads."""
    resolved = Path(path)
    if not resolved.is_file():
        raise FileNotFoundError(f"Runner/driver file not found: {resolved}")
    digest = hashlib.sha256()
    total = 0
    with resolved.open("rb") as fh:
        while True:
            chunk = fh.read(CHUNK_SIZE)
            if not chunk:
                break
            digest.update(chunk)
            total += len(chunk)
    return digest.hexdigest(), total


def _is_subpath(child: str, parent: str) -> bool:
    """Return True if ``child`` equals or is inside ``parent`` (normalized)."""
    if not child or not parent:
        return False
    c_norm = os.path.normpath(os.path.abspath(child))
    p_norm = os.path.normpath(os.path.abspath(parent))
    if c_norm == p_norm:
        return True
    return c_norm.startswith(p_norm + os.sep)


def evaluate_geometry(
    *,
    work_dir: str = "",
    tmpdir: str = "",
    sys_path_0: str = "",
) -> Dict[str, Any]:
    """Check clean-room execution geometry for the v3 variance hazards.

    Runner v3 placed ``TMPDIR`` inside the test work directory and left
    ``sys.path[0]`` pointing at the work directory, causing 23–24 spurious
    scaffolder/blocked-branch/campaign failures fixed in v4.
    """
    hazards: List[str] = []
    tmpdir_outside_workdir: Optional[bool] = None
    sys_path_isolated: Optional[bool] = None

    if work_dir and tmpdir:
        inside = _is_subpath(tmpdir, work_dir)
        tmpdir_outside_workdir = not inside
        if inside:
            hazards.append("tmpdir_inside_workdir")

    if work_dir and sys_path_0:
        same_or_inside = _is_subpath(sys_path_0, work_dir)
        sys_path_isolated = not same_or_inside
        if same_or_inside:
            hazards.append("sys_path_0_in_workdir")

    return {
        "work_dir": work_dir,
        "tmpdir": tmpdir,
        "sys_path_0": sys_path_0,
        "tmpdir_outside_workdir": tmpdir_outside_workdir,
        "sys_path_isolated": sys_path_isolated,
        "geometry_ok": len(hazards) == 0,
        "hazards": hazards,
        "python_version": platform.python_version(),
    }


@dataclass(frozen=True)
class RunnerProvenance:
    """Immutable provenance record stamped into ``driver.log`` and ``result.json``."""

    schema_version: int
    runner_name: str
    runner_path: str
    runner_sha256: str
    runner_bytes: int
    commit_sha: str
    node_id: str
    recorded_at_utc: str
    driver_name: Optional[str]
    driver_sha256: Optional[str]
    geometry: Dict[str, Any]

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "RunnerProvenance":
        return cls(
            schema_version=int(data.get("schema_version", PROVENANCE_SCHEMA_VERSION)),
            runner_name=str(data["runner_name"]),
            runner_path=str(data.get("runner_path", "")),
            runner_sha256=str(data["runner_sha256"]),
            runner_bytes=int(data.get("runner_bytes", 0)),
            commit_sha=str(data.get("commit_sha", "")),
            node_id=str(data.get("node_id", "")),
            recorded_at_utc=str(data.get("recorded_at_utc", "")),
            driver_name=data.get("driver_name"),
            driver_sha256=data.get("driver_sha256"),
            geometry=dict(data.get("geometry", {})),
        )


def format_driver_log_line(prov: RunnerProvenance) -> str:
    """Render a single grep-friendly provenance line for ``driver.log``."""
    geom_ok = bool(prov.geometry.get("geometry_ok", True))
    parts = [
        DRIVER_LOG_PREFIX,
        f"runner={prov.runner_name}",
        f"runner_sha256={prov.runner_sha256}",
        f"runner_bytes={prov.runner_bytes}",
        f"commit={prov.commit_sha}",
        f"node={prov.node_id or 'unknown'}",
        f"geometry_ok={'true' if geom_ok else 'false'}",
    ]
    if prov.driver_sha256:
        parts.append(f"driver={prov.driver_name}")
        parts.append(f"driver_sha256={prov.driver_sha256}")
    hazards = prov.geometry.get("hazards") or []
    if hazards:
        parts.append(f"hazards={','.join(hazards)}")
    parts.append(f"recorded_at={prov.recorded_at_utc}")
    return " ".join(parts)


def _atomic_write_json(target: Path, payload: Dict[str, Any]) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=str(target.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def stamp_run_dir(
    run_dir: Path,
    runner_path: Path,
    *,
    commit_sha: str,
    node_id: str = "",
    driver_path: Optional[Path] = None,
    work_dir: str = "",
    tmpdir: str = "",
    sys_path_0: str = "",
    recorded_at_utc: Optional[str] = None,
) -> RunnerProvenance:
    """Compute runner SHA-256 and stamp ``driver.log`` + ``result.json`` in ``run_dir``.

    Appends a single ``CLEANROOM_PROVENANCE ...`` line to ``driver.log`` and
    atomically merges ``runner_provenance`` (plus top-level ``runner_sha256``)
    into ``result.json`` without clobbering any existing test-result fields.
    """
    run_dir = Path(run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)

    runner_resolved = Path(runner_path).resolve()
    r_sha, r_bytes = sha256_file(runner_resolved)

    d_name: Optional[str] = None
    d_sha: Optional[str] = None
    if driver_path is not None:
        driver_resolved = Path(driver_path).resolve()
        d_sha, _ = sha256_file(driver_resolved)
        d_name = driver_resolved.name

    ts = recorded_at_utc or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    geom = evaluate_geometry(
        work_dir=work_dir,
        tmpdir=tmpdir,
        sys_path_0=sys_path_0,
    )

    prov = RunnerProvenance(
        schema_version=PROVENANCE_SCHEMA_VERSION,
        runner_name=runner_resolved.name,
        runner_path=str(runner_resolved),
        runner_sha256=r_sha,
        runner_bytes=r_bytes,
        commit_sha=commit_sha,
        node_id=node_id,
        recorded_at_utc=ts,
        driver_name=d_name,
        driver_sha256=d_sha,
        geometry=geom,
    )

    # 1. Append to driver.log (never truncate existing driver logs)
    driver_log = run_dir / "driver.log"
    line = format_driver_log_line(prov)
    with driver_log.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")

    # 2. Atomically merge into result.json (preserving any existing fields)
    result_path = run_dir / "result.json"
    existing: Dict[str, Any] = {}
    if result_path.is_file():
        with result_path.open("r", encoding="utf-8") as fh:
            loaded = json.load(fh)
            if not isinstance(loaded, dict):
                raise ValueError(f"{result_path} must contain a JSON object")
            existing = loaded

    existing["runner_sha256"] = prov.runner_sha256
    existing["runner_provenance"] = prov.to_dict()
    if commit_sha and "commit" not in existing:
        existing["commit"] = commit_sha
    _atomic_write_json(result_path, existing)

    return prov


def parse_driver_log_provenance(driver_log: Path) -> Optional[Dict[str, str]]:
    """Return key=value pairs from the latest ``CLEANROOM_PROVENANCE`` line."""
    if not driver_log.is_file():
        return None
    latest: Optional[Dict[str, str]] = None
    with driver_log.open("r", encoding="utf-8", errors="replace") as fh:
        for raw in fh:
            line = raw.strip()
            if not line.startswith(DRIVER_LOG_PREFIX + " "):
                continue
            parsed: Dict[str, str] = {}
            for token in line.split()[1:]:
                if "=" in token:
                    k, v = token.split("=", 1)
                    parsed[k] = v
            latest = parsed
    return latest


def load_run_provenance(run_dir: Path) -> Dict[str, Any]:
    """Load provenance and consistency checks from a clean-room run directory."""
    run_dir = Path(run_dir)
    result_path = run_dir / "result.json"
    driver_log = run_dir / "driver.log"

    result_data: Dict[str, Any] = {}
    if result_path.is_file():
        with result_path.open("r", encoding="utf-8") as fh:
            loaded = json.load(fh)
            if isinstance(loaded, dict):
                result_data = loaded

    prov_dict = result_data.get("runner_provenance")
    prov = (
        RunnerProvenance.from_dict(prov_dict)
        if isinstance(prov_dict, dict) and "runner_sha256" in prov_dict
        else None
    )
    log_kv = parse_driver_log_provenance(driver_log)

    log_sha = log_kv.get("runner_sha256") if log_kv else None
    json_sha = prov.runner_sha256 if prov else result_data.get("runner_sha256")
    consistent = bool(log_sha and json_sha and log_sha == json_sha)

    return {
        "run_dir": str(run_dir),
        "has_result_json": result_path.is_file(),
        "has_driver_log": driver_log.is_file(),
        "runner_sha256": json_sha or log_sha,
        "driver_log_sha256": log_sha,
        "result_json_sha256": json_sha,
        "log_json_consistent": consistent,
        "provenance": prov.to_dict() if prov else None,
        "commit": (prov.commit_sha if prov else result_data.get("commit", "")),
        "geometry_ok": (
            bool(prov.geometry.get("geometry_ok", True)) if prov else None
        ),
        "hazards": (list(prov.geometry.get("hazards", [])) if prov else []),
    }


def compare_runs(run_a: Path, run_b: Path) -> Dict[str, Any]:
    """Compare provenance of two clean-room run directories to classify variance.

    Verdicts:
      - ``PROVENANCE_MISSING``: one or both runs lack a recorded ``runner_sha256``.
      - ``LOG_JSON_MISMATCH``: a run's ``driver.log`` and ``result.json`` disagree.
      - ``RUNNER_DRIFT``: the two runs executed different ``runner_sha256`` scripts.
      - ``GEOMETRY_DEFECT``: same runner hash, but at least one run recorded a
        v3-class geometry hazard (``tmpdir_inside_workdir`` / ``sys_path_0_in_workdir``).
      - ``SAME_RUNNER_CLEAN``: identical runner hash and clean geometry; any
        test outcome difference is genuine code/environment variance, not runner drift.
    """
    a = load_run_provenance(run_a)
    b = load_run_provenance(run_b)

    sha_a = a["runner_sha256"]
    sha_b = b["runner_sha256"]

    if not sha_a or not sha_b:
        verdict = "PROVENANCE_MISSING"
        summary = "One or both run directories lack runner_sha256 provenance."
    elif (a["driver_log_sha256"] and a["result_json_sha256"] and not a["log_json_consistent"]) or (
        b["driver_log_sha256"] and b["result_json_sha256"] and not b["log_json_consistent"]
    ):
        verdict = "LOG_JSON_MISMATCH"
        summary = "driver.log and result.json record different runner_sha256 values."
    elif sha_a != sha_b:
        verdict = "RUNNER_DRIFT"
        summary = (
            f"Runner script drifted between runs: "
            f"{sha_a[:12]} vs {sha_b[:12]} (no node-side archaeology required)."
        )
    elif a["geometry_ok"] is False or b["geometry_ok"] is False:
        verdict = "GEOMETRY_DEFECT"
        summary = (
            f"Same runner ({sha_a[:12]}), but execution geometry hazard recorded: "
            f"run_a={a['hazards']} run_b={b['hazards']}."
        )
    else:
        verdict = "SAME_RUNNER_CLEAN"
        summary = (
            f"Identical runner ({sha_a[:12]}) and clean geometry; "
            f"any test delta reflects code/flake variance, not runner drift."
        )

    return {
        "verdict": verdict,
        "summary": summary,
        "same_commit": bool(a["commit"] and b["commit"] and a["commit"] == b["commit"]),
        "run_a": a,
        "run_b": b,
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Record and compare clean-room runner SHA-256 provenance."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_stamp = sub.add_parser(
        "stamp",
        help="Record runner SHA-256 into driver.log and result.json at launch.",
    )
    p_stamp.add_argument("--run-dir", required=True, type=Path)
    p_stamp.add_argument("--runner", required=True, type=Path)
    p_stamp.add_argument("--commit", required=True)
    p_stamp.add_argument("--node", default="")
    p_stamp.add_argument("--driver", type=Path, default=None)
    p_stamp.add_argument("--work-dir", default="")
    p_stamp.add_argument("--tmpdir", default="")
    p_stamp.add_argument("--sys-path-0", default="")
    p_stamp.add_argument("--json", action="store_true", dest="as_json")

    p_cmp = sub.add_parser(
        "compare",
        help="Compare runner provenance between two clean-room run directories.",
    )
    p_cmp.add_argument("--run-a", required=True, type=Path)
    p_cmp.add_argument("--run-b", required=True, type=Path)
    p_cmp.add_argument("--json", action="store_true", dest="as_json")

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.command == "stamp":
        prov = stamp_run_dir(
            args.run_dir,
            args.runner,
            commit_sha=args.commit,
            node_id=args.node,
            driver_path=args.driver,
            work_dir=args.work_dir,
            tmpdir=args.tmpdir,
            sys_path_0=args.sys_path_0,
        )
        if args.as_json:
            print(json.dumps(prov.to_dict(), indent=2, sort_keys=True))
        else:
            print(format_driver_log_line(prov))
        return 0 if prov.geometry.get("geometry_ok", True) else 2

    if args.command == "compare":
        report = compare_runs(args.run_a, args.run_b)
        if args.as_json:
            print(json.dumps(report, indent=2, sort_keys=True))
        else:
            print(f"VERDICT={report['verdict']} {report['summary']}")
        return 0 if report["verdict"] == "SAME_RUNNER_CLEAN" else 2

    parser.error(f"Unknown command: {args.command}")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
