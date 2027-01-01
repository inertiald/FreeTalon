"""Unit tests for the serving-pool RPC leg health watchdog."""
from __future__ import annotations

import socket
import unittest

from freetalon.recovery.pool_watchdog import (
    PoolRpcWatchdog,
    RpcLegSpec,
    SlotProgress,
    parse_leg_spec,
    probe_tcp_leg,
)


class PoolRpcWatchdogTest(unittest.TestCase):
    def test_parse_leg_spec_and_live_tcp_probe(self) -> None:
        spec = parse_leg_spec("9c2c=10.99.0.14:50052")
        self.assertEqual(spec, RpcLegSpec(name="9c2c", host="10.99.0.14", port=50052))
        with self.assertRaises(ValueError):
            parse_leg_spec("bad-spec")

        # Real ephemeral local TCP listener using localhost
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            srv.bind(("localhost", 0))
            srv.listen(1)
            port = srv.getsockname()[1]
            ok, err = probe_tcp_leg(RpcLegSpec("local", "localhost", port), timeout_s=1.0)
            self.assertTrue(ok)
            self.assertEqual(err, "")
        finally:
            srv.close()

    def test_failure_threshold_capture_before_recover_and_cooldown(self) -> None:
        now = [100.0]
        events: list[str] = []
        legs = [RpcLegSpec("9c00", "10.99.0.10", 50052), RpcLegSpec("9c2c", "10.99.0.14", 50052)]

        def fake_probe(leg: RpcLegSpec, _timeout: float) -> tuple[bool, str]:
            return (True, "") if leg.name == "9c00" else (False, "ConnectionRefusedError")

        wd = PoolRpcWatchdog(
            legs,
            failure_threshold=2,
            recovery_cooldown_s=60.0,
            tcp_probe=fake_probe,
            on_capture=lambda reason: events.append(f"capture:{reason}"),
            on_recover=lambda names, reason: events.append(f"recover:{','.join(names)}"),
            clock=lambda: now[0],
        )

        # Poll 1: degraded, below threshold -> no recovery
        r1 = wd.poll_once()
        self.assertEqual(r1.status, "degraded")
        self.assertEqual(events, [])

        # Poll 2: reaches threshold -> capture MUST precede recover
        now[0] += 10.0
        r2 = wd.poll_once()
        self.assertEqual(r2.status, "unreachable")
        self.assertEqual(events, ["capture:rpc legs unreachable: 9c2c", "recover:9c2c"])

        # Poll 3 within cooldown -> suppressed
        now[0] += 20.0
        r3 = wd.poll_once()
        self.assertEqual(r3.status, "unreachable")
        self.assertEqual(len(events), 2)

        # Poll 4 after cooldown -> fires again
        now[0] += 50.0
        wd.poll_once()
        self.assertEqual(len(events), 4)

    def test_frozen_slot_wedge_detection(self) -> None:
        now = [500.0]
        events: list[str] = []
        legs = [RpcLegSpec("9c2c", "10.99.0.14", 50052)]
        slot_state = [SlotProgress(slot_id=0, is_processing=True, n_decoded=42)]

        wd = PoolRpcWatchdog(
            legs,
            pool_base_url="http://localhost:8081",
            slot_stall_seconds=60.0,
            recovery_cooldown_s=120.0,
            tcp_probe=lambda _leg, _t: (True, ""),
            slots_probe=lambda _url, _t: (list(slot_state), ""),
            on_capture=lambda reason: events.append(f"capture:{reason}"),
            on_recover=lambda names, _r: events.append(f"recover:{','.join(names)}"),
            clock=lambda: now[0],
        )

        self.assertEqual(wd.poll_once().status, "healthy")
        now[0] += 30.0
        self.assertEqual(wd.poll_once().status, "healthy")

        # Still at n_decoded=42 after 65s -> wedged!
        now[0] += 35.0
        rw = wd.poll_once()
        self.assertEqual(rw.status, "wedged")
        self.assertEqual(rw.frozen_slots, (0,))
        self.assertEqual(len(events), 2)
        self.assertTrue(events[0].startswith("capture:"))
        self.assertEqual(events[1], "recover:9c2c")


if __name__ == "__main__":
    unittest.main()
