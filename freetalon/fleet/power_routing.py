"""Power-state-aware fleet tiering and Wake-on-LAN (WoL) routing.

Extends QUEUE V Slice C placement with two power tiers:
- ``HOT_TRIAD``: always-on baseline nodes (never auto-slept).
- ``OUTER_WOL``: on-demand outer nodes woken via IEEE 802.3 UDP magic packets
  when hot-tier + awake-outer capacity cannot cover pending demand, and
  reclaimed to sleep after an idle cooldown.

Pure Python standard library; zero third-party dependencies.
"""

from __future__ import annotations

import argparse
import json
import re
import socket
import sys
import time
from dataclasses import asdict, dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

DEFAULT_TEMP_CEILING_C = 85.0
COMFORTABLE_HEADROOM_C = 10.0
DEFAULT_WAKE_BOOT_TIMEOUT_S = 90.0
DEFAULT_IDLE_SLEEP_AFTER_S = 600.0
DEFAULT_WOL_BROADCAST = "255.255.255.255"
DEFAULT_WOL_PORT = 9

_MAC_CLEAN_RE = re.compile(r"^[0-9a-fA-F]{12}$")


class PowerTier(str, Enum):
    HOT_TRIAD = "hot_triad"
    OUTER_WOL = "outer_wol"


class PowerState(str, Enum):
    AWAKE = "awake"
    WAKING = "waking"
    SLEEPING = "sleeping"
    DRAINING = "draining"
    OFFLINE = "offline"


@dataclass(frozen=True)
class NodePowerProfile:
    """Live power and capacity snapshot for a single fleet node."""

    node_id: str
    mac_address: str
    tier: PowerTier = PowerTier.OUTER_WOL
    power_state: PowerState = PowerState.AWAKE
    slots_total: int = 4
    slots_used: int = 0
    mem_avail_pct: float = 100.0
    temp_c: float | None = None
    temp_ceiling_c: float = DEFAULT_TEMP_CEILING_C
    idle_since_s: float | None = None
    wake_requested_at_s: float | None = None
    wake_boot_timeout_s: float = DEFAULT_WAKE_BOOT_TIMEOUT_S
    wol_broadcast: str = DEFAULT_WOL_BROADCAST
    wol_port: int = DEFAULT_WOL_PORT

    @property
    def free_slots(self) -> int:
        return max(0, int(self.slots_total) - int(self.slots_used))

    @property
    def thermal_headroom_c(self) -> float | None:
        if self.temp_c is None:
            return None
        return float(self.temp_ceiling_c) - float(self.temp_c)

    def is_thermally_eligible(self) -> bool:
        if self.temp_c is None:
            return True
        return float(self.temp_c) < float(self.temp_ceiling_c)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "NodePowerProfile":
        tier_raw = data.get("tier", PowerTier.OUTER_WOL.value)
        state_raw = data.get("power_state", PowerState.AWAKE.value)
        return cls(
            node_id=str(data["node_id"]),
            mac_address=str(data["mac_address"]),
            tier=PowerTier(tier_raw),
            power_state=PowerState(state_raw),
            slots_total=int(data.get("slots_total", 4)),
            slots_used=int(data.get("slots_used", 0)),
            mem_avail_pct=float(data.get("mem_avail_pct", 100.0)),
            temp_c=(None if data.get("temp_c") is None else float(data["temp_c"])),
            temp_ceiling_c=float(data.get("temp_ceiling_c", DEFAULT_TEMP_CEILING_C)),
            idle_since_s=(
                None if data.get("idle_since_s") is None else float(data["idle_since_s"])
            ),
            wake_requested_at_s=(
                None
                if data.get("wake_requested_at_s") is None
                else float(data["wake_requested_at_s"])
            ),
            wake_boot_timeout_s=float(
                data.get("wake_boot_timeout_s", DEFAULT_WAKE_BOOT_TIMEOUT_S)
            ),
            wol_broadcast=str(data.get("wol_broadcast", DEFAULT_WOL_BROADCAST)),
            wol_port=int(data.get("wol_port", DEFAULT_WOL_PORT)),
        )


@dataclass(frozen=True)
class SlotAllocation:
    node_id: str
    tier: str
    allocated_slots: int
    remaining_free_slots: int


@dataclass(frozen=True)
class WakeAction:
    node_id: str
    mac_address: str
    wol_broadcast: str
    wol_port: int
    expected_slots: int
    reason: str


@dataclass(frozen=True)
class SleepAction:
    node_id: str
    idle_seconds: float
    reason: str


@dataclass(frozen=True)
class WakeTimeoutNotice:
    node_id: str
    elapsed_seconds: float
    timeout_seconds: float


@dataclass(frozen=True)
class PowerRoutingPlan:
    pending_slots: int
    allocated_slots: int
    waking_in_flight_slots: int
    unmet_slots_after_wakes: int
    allocations: tuple[SlotAllocation, ...] = field(default_factory=tuple)
    wake_actions: tuple[WakeAction, ...] = field(default_factory=tuple)
    sleep_actions: tuple[SleepAction, ...] = field(default_factory=tuple)
    timed_out_wakes: tuple[WakeTimeoutNotice, ...] = field(default_factory=tuple)
    excluded_nodes: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "pending_slots": self.pending_slots,
            "allocated_slots": self.allocated_slots,
            "waking_in_flight_slots": self.waking_in_flight_slots,
            "unmet_slots_after_wakes": self.unmet_slots_after_wakes,
            "allocations": [asdict(a) for a in self.allocations],
            "wake_actions": [asdict(w) for w in self.wake_actions],
            "sleep_actions": [asdict(s) for s in self.sleep_actions],
            "timed_out_wakes": [asdict(t) for t in self.timed_out_wakes],
            "excluded_nodes": dict(self.excluded_nodes),
        }


@dataclass(frozen=True)
class WolDispatchRecord:
    mac_address: str
    broadcast: str
    port: int
    packet_bytes: int
    dry_run: bool
    sent: bool

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def parse_mac_address(mac: str) -> bytes:
    """Validate and parse a 48-bit MAC address into 6 raw bytes."""
    if not isinstance(mac, str):
        raise ValueError("MAC address must be a string")
    cleaned = mac.strip().replace(":", "").replace("-", "").replace(".", "")
    if not _MAC_CLEAN_RE.match(cleaned):
        raise ValueError(f"Invalid MAC address format: {mac!r}")
    raw = bytes.fromhex(cleaned)
    if raw == b"\x00" * 6 or raw == b"\xff" * 6:
        raise ValueError(f"Non-unicast or empty MAC address rejected: {mac!r}")
    return raw


def build_wol_magic_packet(mac: str) -> bytes:
    """Build a standard 102-byte IEEE 802.3 Wake-on-LAN magic packet."""
    mac_bytes = parse_mac_address(mac)
    return (b"\xff" * 6) + (mac_bytes * 16)


def send_wol_magic_packet(
    mac: str,
    broadcast: str = DEFAULT_WOL_BROADCAST,
    port: int = DEFAULT_WOL_PORT,
    *,
    dry_run: bool = False,
    sock_factory: Callable[[], Any] | None = None,
) -> WolDispatchRecord:
    """Dispatch a UDP Wake-on-LAN magic packet (or validate only on dry_run)."""
    packet = build_wol_magic_packet(mac)
    if port < 1 or port > 65535:
        raise ValueError(f"Invalid UDP port: {port}")
    if dry_run:
        return WolDispatchRecord(
            mac_address=mac,
            broadcast=broadcast,
            port=port,
            packet_bytes=len(packet),
            dry_run=True,
            sent=False,
        )

    factory = sock_factory or (
        lambda: socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    )
    sock = factory()
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.sendto(packet, (broadcast, port))
    finally:
        sock.close()
    return WolDispatchRecord(
        mac_address=mac,
        broadcast=broadcast,
        port=port,
        packet_bytes=len(packet),
        dry_run=False,
        sent=True,
    )


def _rank_awake_nodes(nodes: Sequence[NodePowerProfile]) -> list[NodePowerProfile]:
    """Rank awake eligible nodes matching QUEUE V Slice C thermal-hybrid policy."""
    any_temp = any(n.temp_c is not None for n in nodes)

    def _key(n: NodePowerProfile) -> tuple[Any, ...]:
        if any_temp:
            headroom = n.thermal_headroom_c
            comfortable = headroom is not None and headroom >= COMFORTABLE_HEADROOM_C
            if comfortable:
                # Comfortable nodes first, then best-fit (least free slots),
                # then more available memory, then node_id.
                return (0, n.free_slots, -n.mem_avail_pct, n.node_id)
            # Non-comfortable nodes ranked by greatest thermal headroom.
            hr_sort = -(headroom if headroom is not None else -1e9)
            return (1, hr_sort, -n.mem_avail_pct, n.node_id)
        # No temperature readings: best-fit by free_slots then mem_avail_pct.
        return (0, n.free_slots, -n.mem_avail_pct, n.node_id)

    return sorted(nodes, key=_key)


def plan_power_routing(
    nodes: Iterable[NodePowerProfile],
    *,
    pending_slots: int,
    now_s: float | None = None,
    idle_sleep_after_s: float = DEFAULT_IDLE_SLEEP_AFTER_S,
) -> PowerRoutingPlan:
    """Compute deterministic tiered placement, WoL wake, and idle-sleep actions."""
    if pending_slots < 0:
        raise ValueError("pending_slots must be non-negative")
    now = time.time() if now_s is None else float(now_s)

    excluded: dict[str, str] = {}
    hot_awake: list[NodePowerProfile] = []
    outer_awake: list[NodePowerProfile] = []
    outer_sleeping: list[NodePowerProfile] = []
    timed_out_wakes: list[WakeTimeoutNotice] = []
    waking_in_flight_slots = 0

    for node in sorted(nodes, key=lambda n: n.node_id):
        if node.power_state == PowerState.DRAINING:
            excluded[node.node_id] = "draining"
            continue
        if node.power_state == PowerState.OFFLINE:
            excluded[node.node_id] = "offline"
            continue
        if node.power_state == PowerState.AWAKE:
            if not node.is_thermally_eligible():
                excluded[node.node_id] = (
                    f"thermal_ceiling({node.temp_c}>={node.temp_ceiling_c})"
                )
                continue
            if node.tier == PowerTier.HOT_TRIAD:
                hot_awake.append(node)
            else:
                outer_awake.append(node)
        elif node.power_state == PowerState.WAKING:
            if node.wake_requested_at_s is not None:
                elapsed = max(0.0, now - node.wake_requested_at_s)
                if elapsed > node.wake_boot_timeout_s:
                    timed_out_wakes.append(
                        WakeTimeoutNotice(
                            node_id=node.node_id,
                            elapsed_seconds=round(elapsed, 3),
                            timeout_seconds=node.wake_boot_timeout_s,
                        )
                    )
                    excluded[node.node_id] = "wake_timed_out"
                    continue
            waking_in_flight_slots += max(0, int(node.slots_total))
        elif node.power_state == PowerState.SLEEPING:
            if node.tier == PowerTier.OUTER_WOL:
                outer_sleeping.append(node)
            else:
                excluded[node.node_id] = "hot_triad_sleeping"

    remaining = int(pending_slots)
    allocations: list[SlotAllocation] = []

    for tier_group in (_rank_awake_nodes(hot_awake), _rank_awake_nodes(outer_awake)):
        for node in tier_group:
            if remaining <= 0:
                break
            avail = node.free_slots
            if avail <= 0:
                continue
            take = min(remaining, avail)
            remaining -= take
            allocations.append(
                SlotAllocation(
                    node_id=node.node_id,
                    tier=node.tier.value,
                    allocated_slots=take,
                    remaining_free_slots=avail - take,
                )
            )

    allocated_total = int(pending_slots) - remaining

    # Subtract expected capacity of healthy WAKING outer nodes to avoid wake-storms.
    deficit_after_waking = max(0, remaining - waking_in_flight_slots)
    wake_actions: list[WakeAction] = []
    if deficit_after_waking > 0:
        # Pick largest sleeping outer nodes first (fewest wakes), ties by node_id.
        candidates = sorted(
            outer_sleeping,
            key=lambda n: (-max(0, int(n.slots_total)), n.node_id),
        )
        for node in candidates:
            if deficit_after_waking <= 0:
                break
            cap = max(0, int(node.slots_total))
            if cap <= 0:
                continue
            # Validate MAC before emitting an actionable wake.
            parse_mac_address(node.mac_address)
            wake_actions.append(
                WakeAction(
                    node_id=node.node_id,
                    mac_address=node.mac_address,
                    wol_broadcast=node.wol_broadcast,
                    wol_port=node.wol_port,
                    expected_slots=cap,
                    reason=(
                        f"hot_and_awake_outer_saturated(deficit={deficit_after_waking})"
                    ),
                )
            )
            deficit_after_waking = max(0, deficit_after_waking - cap)

    # Idle-sleep reclamation: ONLY when pending_slots == 0, ONLY OUTER_WOL,
    # ONLY slots_used == 0, and idle >= idle_sleep_after_s.
    sleep_actions: list[SleepAction] = []
    if pending_slots == 0:
        for node in sorted(outer_awake, key=lambda n: n.node_id):
            if node.slots_used > 0:
                continue
            if node.idle_since_s is None:
                continue
            idle_s = now - node.idle_since_s
            if idle_s >= idle_sleep_after_s:
                sleep_actions.append(
                    SleepAction(
                        node_id=node.node_id,
                        idle_seconds=round(idle_s, 3),
                        reason=(
                            f"outer_idle_exceeds_cooldown({round(idle_s, 1)}s>="
                            f"{idle_sleep_after_s}s)"
                        ),
                    )
                )

    return PowerRoutingPlan(
        pending_slots=int(pending_slots),
        allocated_slots=allocated_total,
        waking_in_flight_slots=waking_in_flight_slots,
        unmet_slots_after_wakes=deficit_after_waking,
        allocations=tuple(allocations),
        wake_actions=tuple(wake_actions),
        sleep_actions=tuple(sleep_actions),
        timed_out_wakes=tuple(timed_out_wakes),
        excluded_nodes=excluded,
    )


def _cmd_plan(args: argparse.Namespace) -> int:
    raw = json.loads(Path(args.state).read_text(encoding="utf-8"))
    items = raw["nodes"] if isinstance(raw, dict) and "nodes" in raw else raw
    profiles = [NodePowerProfile.from_dict(item) for item in items]
    plan = plan_power_routing(
        profiles,
        pending_slots=args.pending_slots,
        now_s=args.now_s,
        idle_sleep_after_s=args.idle_sleep_s,
    )
    if args.json:
        print(json.dumps(plan.to_dict(), indent=2, sort_keys=True))
    else:
        print(
            f"pending={plan.pending_slots} allocated={plan.allocated_slots} "
            f"waking={plan.waking_in_flight_slots} wakes={len(plan.wake_actions)} "
            f"sleeps={len(plan.sleep_actions)} unmet={plan.unmet_slots_after_wakes}"
        )
    return 0


def _cmd_wol(args: argparse.Namespace) -> int:
    rec = send_wol_magic_packet(
        args.mac,
        broadcast=args.broadcast,
        port=args.port,
        dry_run=args.dry_run,
    )
    if args.json:
        print(json.dumps(rec.to_dict(), indent=2, sort_keys=True))
    else:
        mode = "DRY-RUN" if rec.dry_run else "SENT"
        print(
            f"WOL {mode}: mac={rec.mac_address} broadcast={rec.broadcast}:{rec.port} "
            f"bytes={rec.packet_bytes}"
        )
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="freetalon.fleet.power_routing",
        description="Power-state-aware fleet tiering and Wake-on-LAN routing.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_plan = sub.add_parser("plan", help="Plan tiered slot allocation, wakes, and sleeps.")
    p_plan.add_argument("--state", required=True, help="JSON file of node power profiles.")
    p_plan.add_argument("--pending-slots", type=int, required=True, help="Pending job slots.")
    p_plan.add_argument("--now-s", type=float, default=None, help="Override epoch seconds.")
    p_plan.add_argument(
        "--idle-sleep-s",
        type=float,
        default=DEFAULT_IDLE_SLEEP_AFTER_S,
        help="Idle cooldown before sleeping outer nodes.",
    )
    p_plan.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_plan.set_defaults(func=_cmd_plan)

    p_wol = sub.add_parser("wol", help="Build/send a 102-byte Wake-on-LAN magic packet.")
    p_wol.add_argument("--mac", required=True, help="Target NIC MAC address.")
    p_wol.add_argument("--broadcast", default=DEFAULT_WOL_BROADCAST, help="Broadcast IP.")
    p_wol.add_argument("--port", type=int, default=DEFAULT_WOL_PORT, help="UDP port.")
    p_wol.add_argument("--dry-run", action="store_true", help="Validate without sending.")
    p_wol.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_wol.set_defaults(func=_cmd_wol)

    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
