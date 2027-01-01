"""Confirmation-lane thermal guard & roster-as-data placement (QUEUE P remainder).

Addresses the QUEUE P driver follow-on tracked in BOARD.md §6 INTAKE
(2026-12-29): during the 2h confirmation-lane pricing run, node ``8abf``
peaked at 92 °C package temperature with no pre-check or mid-run
pause/shed guard.

This module provides the pure, stdlib-only thermal guard layer for
``1-fast + N-background`` confirmation-lane drivers:

1. **Roster-as-data** (:class:`LaneNodeSpec`, :class:`LaneRoster`,
   :func:`load_lane_roster`) declaring each candidate node's role
   (``fast`` or ``background``), endpoint, enabled state, and optional
   per-node thermal ceiling overrides.
2. **Pre-check placement** (:func:`select_lane_nodes`) filtering out
   disabled, draining, stale-telemetry, or over-preflight nodes before
   a lane draw is placed, ordering feasible nodes coolest-first.
3. **In-flight pause/shed state machine** (:class:`LaneThermalGuard`)
   enforcing the standing thermal protocol per lane node:
   ``PAUSE`` at ``>= pause_c`` (default 85 °C) with hysteresis
   ``RESUME`` below ``resume_c`` (default 78 °C), voluntary ``SHED`` on
   sustained ``>= shed_c`` (default 90 °C for 3 samples), and
   ``SENSOR_LOSS`` on sustained blind/stale reads (default 3 samples).
4. **Runnable CLI** (``python3 -m freetalon.screening.lane_thermal_guard``)
   for shell drivers to run a deterministic thermal pre-check against a
   roster JSON and telemetry snapshot JSON.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Callable, Mapping, Optional, Sequence

VALID_ROLES = ("fast", "background")


class LaneThermalAction(str, Enum):
    NONE = "none"
    PAUSE = "pause"
    RESUME = "resume"
    SHED = "shed"
    SENSOR_LOSS = "sensor_loss"


@dataclass(frozen=True)
class LaneThermalPolicy:
    """Standing CPU-package thermal protocol for confirmation lanes."""

    preflight_max_c: float = 70.0
    pause_c: float = 85.0
    resume_c: float = 78.0
    shed_c: float = 90.0
    shed_samples: int = 3
    blind_samples: int = 3
    telemetry_max_age_s: float = 120.0

    def __post_init__(self) -> None:
        if self.resume_c >= self.pause_c:
            raise ValueError(
                f"resume_c ({self.resume_c}) must be < pause_c ({self.pause_c})"
            )
        if self.pause_c > self.shed_c:
            raise ValueError(
                f"pause_c ({self.pause_c}) must be <= shed_c ({self.shed_c})"
            )
        if self.shed_samples < 1 or self.blind_samples < 1:
            raise ValueError("shed_samples and blind_samples must be >= 1")
        if self.telemetry_max_age_s <= 0:
            raise ValueError("telemetry_max_age_s must be > 0")

    def to_dict(self) -> dict[str, object]:
        return {
            "preflight_max_c": self.preflight_max_c,
            "pause_c": self.pause_c,
            "resume_c": self.resume_c,
            "shed_c": self.shed_c,
            "shed_samples": self.shed_samples,
            "blind_samples": self.blind_samples,
            "telemetry_max_age_s": self.telemetry_max_age_s,
        }


@dataclass(frozen=True)
class LaneNodeSpec:
    """One node entry in a confirmation-lane roster."""

    node_id: str
    role: str = "background"
    endpoint: str = ""
    enabled: bool = True
    policy: Optional[LaneThermalPolicy] = None

    def __post_init__(self) -> None:
        if not self.node_id or not self.node_id.strip():
            raise ValueError("node_id must be non-empty")
        if self.role not in VALID_ROLES:
            raise ValueError(
                f"invalid lane role {self.role!r}; expected one of {VALID_ROLES}"
            )


@dataclass(frozen=True)
class LaneRoster:
    """Data-driven confirmation-lane roster (1-fast + N-background)."""

    nodes: tuple[LaneNodeSpec, ...]
    default_policy: LaneThermalPolicy = field(default_factory=LaneThermalPolicy)

    def policy_for(self, node: LaneNodeSpec) -> LaneThermalPolicy:
        return node.policy or self.default_policy

    def fast_nodes(self) -> list[LaneNodeSpec]:
        return [n for n in self.nodes if n.role == "fast"]

    def background_nodes(self) -> list[LaneNodeSpec]:
        return [n for n in self.nodes if n.role == "background"]


@dataclass(frozen=True)
class NodeThermalReading:
    """One package-temperature sample for a fleet node."""

    node_id: str
    temp_c: Optional[float]
    observed_at: Optional[float] = None
    draining: bool = False
    detail: str = ""

    def is_fresh(self, now: float, max_age_s: float) -> bool:
        if self.observed_at is None:
            return True
        return (now - self.observed_at) <= max_age_s


@dataclass(frozen=True)
class LanePlacementDecision:
    """Result of a pre-check thermal placement pass over a roster."""

    fast_selected: tuple[str, ...]
    background_selected: tuple[str, ...]
    refused: dict[str, str]
    temps_c: dict[str, Optional[float]]

    @property
    def selected(self) -> tuple[str, ...]:
        return self.fast_selected + self.background_selected

    def to_dict(self) -> dict[str, object]:
        return {
            "selected": list(self.selected),
            "fast_selected": list(self.fast_selected),
            "background_selected": list(self.background_selected),
            "refused": dict(self.refused),
            "temps_c": dict(self.temps_c),
        }


def _policy_from_mapping(
    raw: Optional[Mapping[str, object]],
    base: Optional[LaneThermalPolicy] = None,
) -> LaneThermalPolicy:
    ref = base or LaneThermalPolicy()
    if not raw:
        return ref
    return LaneThermalPolicy(
        preflight_max_c=float(raw.get("preflight_max_c", ref.preflight_max_c)),
        pause_c=float(raw.get("pause_c", ref.pause_c)),
        resume_c=float(raw.get("resume_c", ref.resume_c)),
        shed_c=float(raw.get("shed_c", ref.shed_c)),
        shed_samples=int(raw.get("shed_samples", ref.shed_samples)),
        blind_samples=int(raw.get("blind_samples", ref.blind_samples)),
        telemetry_max_age_s=float(
            raw.get("telemetry_max_age_s", ref.telemetry_max_age_s)
        ),
    )


def parse_lane_roster(data: Mapping[str, object]) -> LaneRoster:
    """Build a :class:`LaneRoster` from a decoded JSON/dict object."""
    default_policy = _policy_from_mapping(
        data.get("default_policy")  # type: ignore[arg-type]
    )
    raw_nodes = data.get("nodes")
    if not isinstance(raw_nodes, list):
        raise ValueError("roster must contain a 'nodes' list")
    specs: list[LaneNodeSpec] = []
    seen: set[str] = set()
    for entry in raw_nodes:
        if not isinstance(entry, Mapping):
            raise ValueError(f"invalid roster node entry: {entry!r}")
        node_id = str(entry.get("node_id") or "").strip()
        if node_id in seen:
            raise ValueError(f"duplicate node_id in roster: {node_id!r}")
        seen.add(node_id)
        node_policy = (
            _policy_from_mapping(
                entry.get("policy"),  # type: ignore[arg-type]
                base=default_policy,
            )
            if entry.get("policy")
            else None
        )
        specs.append(
            LaneNodeSpec(
                node_id=node_id,
                role=str(entry.get("role") or "background"),
                endpoint=str(entry.get("endpoint") or ""),
                enabled=bool(entry.get("enabled", True)),
                policy=node_policy,
            )
        )
    return LaneRoster(nodes=tuple(specs), default_policy=default_policy)


def load_lane_roster(path: Path | str) -> LaneRoster:
    """Load a :class:`LaneRoster` from a JSON file."""
    return parse_lane_roster(json.loads(Path(path).read_text(encoding="utf-8")))


def readings_from_telemetry(
    telemetry: Mapping[str, Mapping[str, object]],
) -> dict[str, NodeThermalReading]:
    """Convert a ``{node_id: {...}}`` fleet telemetry map into readings."""
    out: dict[str, NodeThermalReading] = {}
    for node_id, rec in telemetry.items():
        raw_temp = rec.get("temp_c")
        temp_c: Optional[float] = None
        if raw_temp is not None:
            try:
                temp_c = float(raw_temp)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                temp_c = None
        raw_ts = rec.get("observed_at", rec.get("ts"))
        observed_at: Optional[float] = None
        if raw_ts is not None:
            try:
                observed_at = float(raw_ts)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                observed_at = None
        out[node_id] = NodeThermalReading(
            node_id=node_id,
            temp_c=temp_c,
            observed_at=observed_at,
            draining=bool(rec.get("draining", False)),
            detail=str(rec.get("detail") or ""),
        )
    return out


ProbeFn = Callable[[LaneNodeSpec], Optional[NodeThermalReading]]


def select_lane_nodes(
    roster: LaneRoster,
    *,
    readings: Optional[Mapping[str, NodeThermalReading]] = None,
    probe_fn: Optional[ProbeFn] = None,
    max_fast: int = 1,
    max_background: Optional[int] = None,
    now: Optional[float] = None,
) -> LanePlacementDecision:
    """Pre-check every roster node and select feasible confirmation lanes.

    Nodes are evaluated against their resolved :class:`LaneThermalPolicy`:
    disabled, draining, missing/unparseable temperature, stale telemetry,
    or ``temp_c >= preflight_max_c`` are refused by name. Surviving nodes
    are sorted coolest-first within each role (``fast`` and ``background``).
    """
    ts_now = time.time() if now is None else float(now)
    reading_map = dict(readings or {})
    refused: dict[str, str] = {}
    temps_c: dict[str, Optional[float]] = {}
    feasible_fast: list[tuple[float, str]] = []
    feasible_bg: list[tuple[float, str]] = []

    for node in roster.nodes:
        policy = roster.policy_for(node)
        if not node.enabled:
            refused[node.node_id] = "disabled"
            temps_c[node.node_id] = None
            continue
        reading = reading_map.get(node.node_id)
        if reading is None and probe_fn is not None:
            reading = probe_fn(node)
        if reading is None:
            refused[node.node_id] = "no_telemetry"
            temps_c[node.node_id] = None
            continue
        temps_c[node.node_id] = reading.temp_c
        if reading.draining:
            refused[node.node_id] = "draining"
            continue
        if not reading.is_fresh(ts_now, policy.telemetry_max_age_s):
            age_s = round(ts_now - (reading.observed_at or 0.0), 1)
            refused[node.node_id] = (
                f"stale_telemetry ({age_s}s > {policy.telemetry_max_age_s}s)"
            )
            continue
        if reading.temp_c is None:
            refused[node.node_id] = "temp_unavailable"
            continue
        if reading.temp_c >= policy.preflight_max_c:
            refused[node.node_id] = (
                f"over_preflight ({reading.temp_c:.1f}C >= "
                f"{policy.preflight_max_c:.1f}C)"
            )
            continue
        bucket = feasible_fast if node.role == "fast" else feasible_bg
        bucket.append((reading.temp_c, node.node_id))

    feasible_fast.sort(key=lambda item: (item[0], item[1]))
    feasible_bg.sort(key=lambda item: (item[0], item[1]))

    fast_ids = tuple(nid for _, nid in feasible_fast[: max(0, max_fast)])
    if max_background is None:
        bg_ids = tuple(nid for _, nid in feasible_bg)
    else:
        bg_ids = tuple(nid for _, nid in feasible_bg[: max(0, max_background)])

    return LanePlacementDecision(
        fast_selected=fast_ids,
        background_selected=bg_ids,
        refused=refused,
        temps_c=temps_c,
    )


class LaneThermalGuard:
    """In-flight thermal state machine for one confirmation-lane node."""

    def __init__(
        self,
        node_id: str,
        policy: Optional[LaneThermalPolicy] = None,
    ) -> None:
        self.node_id = node_id
        self.policy = policy or LaneThermalPolicy()
        self.paused = False
        self.shed_triggered = False
        self.peak_c: Optional[float] = None
        self.pause_cycles = 0
        self._hot_samples = 0
        self._blind_samples = 0
        self._samples_seen = 0

    def feed(
        self,
        reading: Optional[NodeThermalReading],
        *,
        now: Optional[float] = None,
    ) -> LaneThermalAction:
        """Process one temperature reading and return the required action."""
        self._samples_seen += 1
        ts_now = time.time() if now is None else float(now)

        if (
            reading is None
            or reading.temp_c is None
            or not reading.is_fresh(ts_now, self.policy.telemetry_max_age_s)
        ):
            self._blind_samples += 1
            if self._blind_samples >= self.policy.blind_samples:
                return LaneThermalAction.SENSOR_LOSS
            return LaneThermalAction.NONE

        self._blind_samples = 0
        temp = reading.temp_c
        if self.peak_c is None or temp > self.peak_c:
            self.peak_c = temp

        if temp >= self.policy.shed_c:
            self._hot_samples += 1
        else:
            self._hot_samples = 0

        if self._hot_samples >= self.policy.shed_samples:
            self.shed_triggered = True
            return LaneThermalAction.SHED

        if temp >= self.policy.pause_c and not self.paused:
            self.paused = True
            self.pause_cycles += 1
            return LaneThermalAction.PAUSE

        if temp < self.policy.resume_c and self.paused:
            self.paused = False
            return LaneThermalAction.RESUME

        return LaneThermalAction.NONE

    def run_record_fragment(self) -> dict[str, object]:
        """Structured thermal summary for confirmation-lane run records."""
        return {
            "node_id": self.node_id,
            "peak_c": self.peak_c,
            "pause_cycles": self.pause_cycles,
            "paused": self.paused,
            "shed_triggered": self.shed_triggered,
            "samples_seen": self._samples_seen,
            "policy": self.policy.to_dict(),
        }


def format_placement_markdown(decision: LanePlacementDecision) -> str:
    """Render a compact Markdown pre-check report for driver logs."""
    lines = [
        "## Confirmation-Lane Thermal Pre-Check",
        f"- **Fast selected:** {', '.join(decision.fast_selected) or 'none'}",
        f"- **Background selected:** {', '.join(decision.background_selected) or 'none'}",
    ]
    if decision.refused:
        lines.append("- **Refused:**")
        for nid in sorted(decision.refused):
            lines.append(f"  - `{nid}`: {decision.refused[nid]}")
    return "\n".join(lines)


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        description="Pre-check confirmation-lane node roster against thermal telemetry."
    )
    ap.add_argument("--roster", required=True, help="Path to lane roster JSON.")
    ap.add_argument("--telemetry", required=True, help="Path to node telemetry JSON.")
    ap.add_argument("--max-fast", type=int, default=1)
    ap.add_argument("--max-background", type=int, default=None)
    ap.add_argument("--now", type=float, default=None)
    ap.add_argument("--format", choices=("json", "markdown"), default="json")
    args = ap.parse_args(argv)

    roster = load_lane_roster(args.roster)
    raw_tel = json.loads(Path(args.telemetry).read_text(encoding="utf-8"))
    readings = readings_from_telemetry(raw_tel)
    decision = select_lane_nodes(
        roster,
        readings=readings,
        max_fast=args.max_fast,
        max_background=args.max_background,
        now=args.now,
    )
    if args.format == "markdown":
        print(format_placement_markdown(decision))
    else:
        print(json.dumps(decision.to_dict(), indent=2, sort_keys=True))
    return 0 if decision.selected else 1


if __name__ == "__main__":
    raise SystemExit(main())
