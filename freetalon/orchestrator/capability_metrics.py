"""Capability-metric instrumentation for FreeTalon autonomous runs.

Measures the headline autonomy metric defined in STATUS.md / PLAN.md:
    **unplanned interventions per 100 project-hours**

Purely additive observability over existing ``RunStore`` run directories
(``freetalon-workspace/runs/<run-id>/``). Planned cliff-edge approval gates
(publish, pay, flash, send) recorded under ``gates/`` are tracked separately
and never counted as unplanned interventions.
"""
from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

INTERVENTIONS_FILENAME = "interventions.jsonl"

# Run-state terminal/park statuses that represent an unplanned operator stop
# (as opposed to planned cliff-edge approval gates).
UNPLANNED_TERMINAL_STATUSES = frozenset({
    "failed",
    "escalated",
    "blocked",
    "aborted",
    "budget",
    "stagnated",
    "input_required",
})


def _parse_iso(ts: Any) -> datetime | None:
    if not isinstance(ts, str) or not ts.strip():
        return None
    s = ts.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
    except ValueError:
        return None


def _read_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    out: list[dict[str, Any]] = []
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
                if isinstance(rec, dict):
                    out.append(rec)
            except json.JSONDecodeError:
                continue
    except OSError:
        return []
    return out


def record_unplanned_intervention(
    run_dir: Path | str,
    reason: str,
    *,
    kind: str = "operator_manual",
    actor: str = "operator",
    timestamp: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Append an explicit unplanned-intervention record to a run directory."""
    rdir = Path(run_dir)
    rdir.mkdir(parents=True, exist_ok=True)
    record: dict[str, Any] = {
        "timestamp": timestamp or datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "kind": kind,
        "actor": actor,
        "reason": reason,
        "planned": False,
    }
    if metadata:
        record["metadata"] = dict(metadata)
    with (rdir / INTERVENTIONS_FILENAME).open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, sort_keys=True) + "\n")
    return record


@dataclass(frozen=True)
class RunCapabilityRecord:
    """Capability-metric summary for a single run directory."""

    run_id: str
    project_hours: float
    unplanned_interventions: int
    planned_gate_requests: int
    status: str
    reasons: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "project_hours": round(self.project_hours, 6),
            "unplanned_interventions": self.unplanned_interventions,
            "planned_gate_requests": self.planned_gate_requests,
            "status": self.status,
            "reasons": list(self.reasons),
        }


@dataclass(frozen=True)
class CapabilityReport:
    """Aggregated capability-metric report across a run store."""

    runs_analyzed: int
    total_project_hours: float
    total_unplanned_interventions: int
    total_planned_gate_requests: int
    unplanned_per_100_project_hours: float | None
    runs: tuple[RunCapabilityRecord, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "runs_analyzed": self.runs_analyzed,
            "total_project_hours": round(self.total_project_hours, 6),
            "total_unplanned_interventions": self.total_unplanned_interventions,
            "total_planned_gate_requests": self.total_planned_gate_requests,
            "unplanned_per_100_project_hours": (
                round(self.unplanned_per_100_project_hours, 4)
                if self.unplanned_per_100_project_hours is not None
                else None
            ),
            "runs": [r.to_dict() for r in self.runs],
        }

    def to_markdown(self) -> str:
        rate = (
            f"{self.unplanned_per_100_project_hours:.2f}"
            if self.unplanned_per_100_project_hours is not None
            else "N/A (0 project-hours)"
        )
        lines = [
            "# FreeTalon Capability Metric Report",
            "",
            f"- **Runs analyzed:** {self.runs_analyzed}",
            f"- **Total project-hours:** {self.total_project_hours:.4f}",
            f"- **Unplanned interventions:** {self.total_unplanned_interventions}",
            f"- **Planned cliff-edge gate requests (excluded):** {self.total_planned_gate_requests}",
            f"- **Unplanned interventions per 100 project-hours:** {rate}",
        ]
        return "\n".join(lines) + "\n"


def _estimate_project_hours(run_dir: Path, state: dict[str, Any]) -> float:
    # 1. Explicit duration_seconds / elapsed_seconds in run_state.json
    for key in ("duration_seconds", "elapsed_seconds", "wall_seconds"):
        val = state.get(key)
        if isinstance(val, (int, float)) and val >= 0:
            return float(val) / 3600.0

    # 2. ISO timestamps in run_state.json
    start = _parse_iso(state.get("started_at") or state.get("created_at"))
    end = _parse_iso(state.get("finished_at") or state.get("updated_at"))
    if start is not None and end is not None and end >= start:
        return (end - start).total_seconds() / 3600.0

    # 3. Fallback: earliest-to-latest file mtime inside run_dir
    mtimes: list[float] = []
    for p in run_dir.iterdir():
        if p.is_file():
            try:
                mtimes.append(p.stat().st_mtime)
            except OSError:
                continue
    if len(mtimes) >= 2:
        span = max(mtimes) - min(mtimes)
        if span > 0:
            return span / 3600.0
    return 0.0


def _count_planned_gates(run_dir: Path) -> int:
    gates_dir = run_dir / "gates"
    if not gates_dir.is_dir():
        return 0
    return sum(1 for p in gates_dir.glob("*.json") if p.is_file())


def inspect_run_directory(run_dir: Path | str) -> RunCapabilityRecord:
    """Compute capability-metric fields for one run directory."""
    rdir = Path(run_dir)
    state = _read_json(rdir / "run_state.json")
    status = str(state.get("status") or state.get("plan_status") or "unknown").lower()
    project_hours = _estimate_project_hours(rdir, state)
    planned_gates = _count_planned_gates(rdir)

    reasons: list[str] = []
    explicit_records = _read_jsonl(rdir / INTERVENTIONS_FILENAME)
    explicit_unplanned = [r for r in explicit_records if not r.get("planned", False)]
    for rec in explicit_unplanned:
        reasons.append(f"explicit:{rec.get('kind', 'operator_manual')}:{rec.get('reason', '')}")

    inferred_unplanned = 0
    if (rdir / "operator_message.md").is_file():
        inferred_unplanned += 1
        reasons.append("inferred:operator_message")
    elif status in UNPLANNED_TERMINAL_STATUSES:
        inferred_unplanned += 1
        reasons.append(f"inferred:status={status}")

    return RunCapabilityRecord(
        run_id=rdir.name,
        project_hours=project_hours,
        unplanned_interventions=len(explicit_unplanned) + inferred_unplanned,
        planned_gate_requests=planned_gates,
        status=status,
        reasons=tuple(reasons),
    )


def compute_capability_report(runs_dir: Path | str) -> CapabilityReport:
    """Scan all run directories under ``runs_dir`` and aggregate the metric."""
    base = Path(runs_dir)
    if not base.is_dir():
        return CapabilityReport(
            runs_analyzed=0,
            total_project_hours=0.0,
            total_unplanned_interventions=0,
            total_planned_gate_requests=0,
            unplanned_per_100_project_hours=None,
            runs=(),
        )

    records: list[RunCapabilityRecord] = []
    for entry in sorted(base.iterdir()):
        if entry.is_dir() and not entry.name.startswith("."):
            records.append(inspect_run_directory(entry))

    total_hours = sum(r.project_hours for r in records)
    total_unplanned = sum(r.unplanned_interventions for r in records)
    total_planned = sum(r.planned_gate_requests for r in records)
    rate = (total_unplanned / total_hours) * 100.0 if total_hours > 0.0 else None

    return CapabilityReport(
        runs_analyzed=len(records),
        total_project_hours=total_hours,
        total_unplanned_interventions=total_unplanned,
        total_planned_gate_requests=total_planned,
        unplanned_per_100_project_hours=rate,
        runs=tuple(records),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Compute FreeTalon unplanned interventions per 100 project-hours."
    )
    parser.add_argument(
        "--runs-dir",
        type=Path,
        default=Path.home() / "freetalon-workspace" / "runs",
        help="Path to RunStore base directory.",
    )
    parser.add_argument(
        "--format",
        choices=("markdown", "json"),
        default="markdown",
        help="Output format.",
    )
    args = parser.parse_args(argv)
    report = compute_capability_report(args.runs_dir)
    if args.format == "json":
        print(json.dumps(report.to_dict(), indent=2))
    else:
        print(report.to_markdown(), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
