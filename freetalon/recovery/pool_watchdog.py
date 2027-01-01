"""Serving-pool RPC leg health watchdog.

Addresses the open serving-pool stability gap in STATUS.md (blocking E5 live
proof): stale/wedged RPC legs (e.g. 9c00, 9c2c) with no automated health
watchdog.

Design:
- Probes each configured RPC leg over TCP connect.
- Optionally polls the pool ``/slots`` JSON endpoint to detect active slots
  making zero ``n_decoded`` progress past ``slot_stall_seconds`` (the E5
  pool-wedge signature).
- Tracks consecutive failures per leg and enforces a per-leg recovery cooldown
  so a flapping leg can never enter an unbounded restart loop.
- Always invokes ``on_capture`` (evidence capture hook, e.g.
  ``scripts/rpc_wedge_capture.py``) *before* ``on_recover`` so forensic
  evidence is preserved prior to leg restart.
"""
from __future__ import annotations

import argparse
import json
import socket
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable


@dataclass(frozen=True)
class RpcLegSpec:
    """One RPC worker leg endpoint (e.g. name='9c2c', host='10.99.0.14', port=50052)."""

    name: str
    host: str
    port: int


@dataclass
class LegHealthState:
    """Mutable per-leg health & cooldown state maintained across polls."""

    consecutive_failures: int = 0
    last_ok_monotonic: float | None = None
    last_recovery_monotonic: float | None = None
    recovery_count: int = 0
    last_error: str = ""


@dataclass(frozen=True)
class SlotProgress:
    """Snapshot of one active pool slot from ``/slots``."""

    slot_id: int
    is_processing: bool
    n_decoded: int


@dataclass(frozen=True)
class WatchdogTickResult:
    """Outcome of one watchdog poll cycle."""

    timestamp: str
    status: str  # "healthy" | "degraded" | "wedged" | "unreachable"
    unhealthy_legs: tuple[str, ...]
    frozen_slots: tuple[int, ...]
    actions_taken: tuple[str, ...]
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "timestamp": self.timestamp,
            "status": self.status,
            "unhealthy_legs": list(self.unhealthy_legs),
            "frozen_slots": list(self.frozen_slots),
            "actions_taken": list(self.actions_taken),
            "details": self.details,
        }


def probe_tcp_leg(leg: RpcLegSpec, timeout_s: float = 3.0) -> tuple[bool, str]:
    """Return ``(ok, error_message)`` for a TCP connect probe to ``leg``."""
    try:
        with socket.create_connection((leg.host, leg.port), timeout=timeout_s):
            return True, ""
    except OSError as exc:
        return False, f"{type(exc).__name__}: {exc}"


def fetch_pool_slots(pool_base_url: str, timeout_s: float = 5.0) -> tuple[list[SlotProgress] | None, str]:
    """Fetch ``/slots`` from a llama-server / pool proxy base URL."""
    url = pool_base_url.rstrip("/") + "/slots"
    try:
        with urllib.request.urlopen(url, timeout=timeout_s) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
    except (OSError, urllib.error.URLError, json.JSONDecodeError) as exc:
        return None, f"{type(exc).__name__}: {exc}"

    if not isinstance(raw, list):
        return None, "unexpected /slots payload (expected JSON list)"

    out: list[SlotProgress] = []
    for idx, item in enumerate(raw):
        if not isinstance(item, dict):
            continue
        slot_id = int(item.get("id", idx))
        is_proc = bool(item.get("is_processing", item.get("state", 0) != 0))
        n_dec = int(item.get("n_decoded", item.get("tokens_decoded", 0)) or 0)
        out.append(SlotProgress(slot_id=slot_id, is_processing=is_proc, n_decoded=n_dec))
    return out, ""


class PoolRpcWatchdog:
    """Monitors serving-pool RPC legs and active slot progress."""

    def __init__(
        self,
        legs: list[RpcLegSpec],
        *,
        pool_base_url: str | None = None,
        tcp_timeout_s: float = 3.0,
        failure_threshold: int = 3,
        slot_stall_seconds: float = 90.0,
        recovery_cooldown_s: float = 180.0,
        tcp_probe: Callable[[RpcLegSpec, float], tuple[bool, str]] = probe_tcp_leg,
        slots_probe: Callable[[str, float], tuple[list[SlotProgress] | None, str]] = fetch_pool_slots,
        on_capture: Callable[[str], None] | None = None,
        on_recover: Callable[[tuple[str, ...], str], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.legs = list(legs)
        self.pool_base_url = pool_base_url
        self.tcp_timeout_s = tcp_timeout_s
        self.failure_threshold = max(1, failure_threshold)
        self.slot_stall_seconds = max(1.0, slot_stall_seconds)
        self.recovery_cooldown_s = max(0.0, recovery_cooldown_s)
        self._tcp_probe = tcp_probe
        self._slots_probe = slots_probe
        self._on_capture = on_capture
        self._on_recover = on_recover
        self._clock = clock
        self.leg_states: dict[str, LegHealthState] = {leg.name: LegHealthState() for leg in self.legs}
        # slot_id -> (last_n_decoded, first_seen_at_monotonic)
        self._slot_tracker: dict[int, tuple[int, float]] = {}
        self._last_pool_recovery: float | None = None

    def _cooldown_allows(self, last_ts: float | None, now: float) -> bool:
        return last_ts is None or (now - last_ts) >= self.recovery_cooldown_s

    def poll_once(self) -> WatchdogTickResult:
        """Execute one health-check cycle and trigger bounded recovery if needed."""
        now = self._clock()
        ts = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        unhealthy: list[str] = []
        tripped_legs: list[str] = []
        actions: list[str] = []
        leg_details: dict[str, Any] = {}

        for leg in self.legs:
            st = self.leg_states[leg.name]
            ok, err = self._tcp_probe(leg, self.tcp_timeout_s)
            if ok:
                st.consecutive_failures = 0
                st.last_ok_monotonic = now
                st.last_error = ""
            else:
                st.consecutive_failures += 1
                st.last_error = err
                unhealthy.append(leg.name)
                if st.consecutive_failures >= self.failure_threshold:
                    tripped_legs.append(leg.name)
            leg_details[leg.name] = {
                "ok": ok,
                "consecutive_failures": st.consecutive_failures,
                "error": st.last_error,
            }

        frozen_slots: list[int] = []
        slots_err = ""
        if self.pool_base_url:
            slots, slots_err = self._slots_probe(self.pool_base_url, self.tcp_timeout_s)
            if slots is not None:
                active_ids: set[int] = set()
                for sl in slots:
                    if not sl.is_processing:
                        self._slot_tracker.pop(sl.slot_id, None)
                        continue
                    active_ids.add(sl.slot_id)
                    prev = self._slot_tracker.get(sl.slot_id)
                    if prev is None or prev[0] != sl.n_decoded:
                        self._slot_tracker[sl.slot_id] = (sl.n_decoded, now)
                    elif (now - prev[1]) >= self.slot_stall_seconds:
                        frozen_slots.append(sl.slot_id)
                for sid in list(self._slot_tracker):
                    if sid not in active_ids:
                        del self._slot_tracker[sid]

        if tripped_legs:
            status = "unreachable"
        elif frozen_slots:
            status = "wedged"
        elif unhealthy or slots_err:
            status = "degraded"
        else:
            status = "healthy"

        # Trigger evidence capture BEFORE recovery, bounded by cooldown.
        if tripped_legs:
            eligible = [
                name for name in tripped_legs
                if self._cooldown_allows(self.leg_states[name].last_recovery_monotonic, now)
            ]
            if eligible:
                reason = f"rpc legs unreachable: {','.join(eligible)}"
                if self._on_capture is not None:
                    self._on_capture(reason)
                    actions.append(f"capture:{reason}")
                if self._on_recover is not None:
                    self._on_recover(tuple(eligible), reason)
                    actions.append(f"recover:{','.join(eligible)}")
                for name in eligible:
                    self.leg_states[name].last_recovery_monotonic = now
                    self.leg_states[name].recovery_count += 1
        elif frozen_slots and self._cooldown_allows(self._last_pool_recovery, now):
            reason = f"pool slots frozen >= {self.slot_stall_seconds:.0f}s: {frozen_slots}"
            if self._on_capture is not None:
                self._on_capture(reason)
                actions.append(f"capture:{reason}")
            if self._on_recover is not None:
                self._on_recover(tuple(leg.name for leg in self.legs), reason)
                actions.append("recover:pool_wedge")
            self._last_pool_recovery = now

        return WatchdogTickResult(
            timestamp=ts,
            status=status,
            unhealthy_legs=tuple(unhealthy),
            frozen_slots=tuple(frozen_slots),
            actions_taken=tuple(actions),
            details={"legs": leg_details, "slots_error": slots_err},
        )


def parse_leg_spec(raw: str) -> RpcLegSpec:
    """Parse ``name=host:port`` into an ``RpcLegSpec``."""
    if "=" not in raw or ":" not in raw.split("=", 1)[1]:
        raise ValueError(f"Invalid leg spec {raw!r}; expected name=host:port")
    name, addr = raw.split("=", 1)
    host, port_s = addr.rsplit(":", 1)
    return RpcLegSpec(name=name.strip(), host=host.strip(), port=int(port_s))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="FreeTalon serving-pool RPC leg health watchdog.")
    parser.add_argument("--leg", action="append", default=[], help="RPC leg as name=host:port (repeatable)")
    parser.add_argument("--pool-base", default=None, help="Optional pool HTTP base URL for /slots checks")
    parser.add_argument("--failure-threshold", type=int, default=3)
    parser.add_argument("--slot-stall-seconds", type=float, default=90.0)
    parser.add_argument("--cooldown-seconds", type=float, default=180.0)
    parser.add_argument("--log-jsonl", type=Path, default=None, help="Optional JSONL log path")
    parser.add_argument("--once", action="store_true", help="Run a single poll cycle and exit")
    parser.add_argument("--interval-seconds", type=float, default=15.0)
    args = parser.parse_args(argv)

    legs = [parse_leg_spec(item) for item in args.leg]
    wd = PoolRpcWatchdog(
        legs,
        pool_base_url=args.pool_base,
        failure_threshold=args.failure_threshold,
        slot_stall_seconds=args.slot_stall_seconds,
        recovery_cooldown_s=args.cooldown_seconds,
    )

    while True:
        res = wd.poll_once()
        line = json.dumps(res.to_dict(), sort_keys=True)
        print(line, flush=True)
        if args.log_jsonl is not None:
            args.log_jsonl.parent.mkdir(parents=True, exist_ok=True)
            with args.log_jsonl.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        if args.once:
            return 0 if res.status == "healthy" else 2
        time.sleep(args.interval_seconds)


if __name__ == "__main__":
    raise SystemExit(main())
