"""Hermetic unit tests for freetalon.fleet.power_routing."""

from __future__ import annotations

import io
import json
import socket
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from freetalon.fleet.power_routing import (
    NodePowerProfile,
    PowerState,
    PowerTier,
    build_wol_magic_packet,
    main,
    parse_mac_address,
    plan_power_routing,
    send_wol_magic_packet,
)


class _FakeUdpSocket:
    def __init__(self) -> None:
        self.opts: list[tuple[int, int, int]] = []
        self.sent: list[tuple[bytes, tuple[str, int]]] = []
        self.closed = False

    def setsockopt(self, level: int, optname: int, value: int) -> None:
        self.opts.append((level, optname, value))

    def sendto(self, data: bytes, addr: tuple[str, int]) -> int:
        self.sent.append((data, addr))
        return len(data)

    def close(self) -> None:
        self.closed = True


class TestPowerRouting(unittest.TestCase):
    def test_wol_magic_packet_format_and_validation(self) -> None:
        pkt_colon = build_wol_magic_packet("aa:bb:cc:dd:ee:ff")
        pkt_dash = build_wol_magic_packet("AA-BB-CC-DD-EE-FF")
        pkt_bare = build_wol_magic_packet("aabbccddeeff")
        self.assertEqual(len(pkt_colon), 102)
        self.assertEqual(pkt_colon, pkt_dash)
        self.assertEqual(pkt_colon, pkt_bare)
        self.assertEqual(pkt_colon[:6], b"\xff" * 6)
        self.assertEqual(pkt_colon[6:], bytes.fromhex("aabbccddeeff") * 16)

        for bad in ("not-a-mac", "00:00:00:00:00:00", "ff:ff:ff:ff:ff:ff", "aa:bb:cc"):
            with self.assertRaises(ValueError):
                parse_mac_address(bad)

    def test_send_wol_dry_run_and_socket_factory(self) -> None:
        dry = send_wol_magic_packet("00:11:22:33:44:55", broadcast="10.50.0.255", dry_run=True)
        self.assertTrue(dry.dry_run)
        self.assertFalse(dry.sent)
        self.assertEqual(dry.packet_bytes, 102)

        fake = _FakeUdpSocket()
        live = send_wol_magic_packet(
            "00:11:22:33:44:55",
            broadcast="10.50.0.255",
            port=9,
            dry_run=False,
            sock_factory=lambda: fake,
        )
        self.assertTrue(live.sent)
        self.assertTrue(fake.closed)
        self.assertIn((socket.SOL_SOCKET, socket.SO_BROADCAST, 1), fake.opts)
        self.assertEqual(len(fake.sent), 1)
        payload, addr = fake.sent[0]
        self.assertEqual(len(payload), 102)
        self.assertEqual(addr, ("10.50.0.255", 9))

    def test_hot_triad_absorbs_demand_without_waking_outer(self) -> None:
        nodes = [
            NodePowerProfile("triad-1", "00:11:22:33:44:01", PowerTier.HOT_TRIAD, PowerState.AWAKE, 8, 2, temp_c=52.0),
            NodePowerProfile("triad-2", "00:11:22:33:44:02", PowerTier.HOT_TRIAD, PowerState.DRAINING, 8, 0, temp_c=45.0),
            NodePowerProfile("triad-3", "00:11:22:33:44:03", PowerTier.HOT_TRIAD, PowerState.AWAKE, 8, 0, temp_c=86.0),
            NodePowerProfile("outer-1", "00:11:22:33:44:04", PowerTier.OUTER_WOL, PowerState.SLEEPING, 8, 0),
        ]
        plan = plan_power_routing(nodes, pending_slots=5, now_s=1000.0)
        self.assertEqual(plan.allocated_slots, 5)
        self.assertEqual(len(plan.allocations), 1)
        self.assertEqual(plan.allocations[0].node_id, "triad-1")
        self.assertEqual(plan.wake_actions, ())
        self.assertEqual(plan.excluded_nodes["triad-2"], "draining")
        self.assertIn("thermal_ceiling", plan.excluded_nodes["triad-3"])

    def test_spill_uses_awake_outer_before_waking_sleeping(self) -> None:
        nodes = [
            NodePowerProfile("triad-1", "00:11:22:33:44:01", PowerTier.HOT_TRIAD, PowerState.AWAKE, 4, 2, temp_c=50.0),
            NodePowerProfile("outer-awake", "00:11:22:33:44:02", PowerTier.OUTER_WOL, PowerState.AWAKE, 6, 1, temp_c=48.0),
            NodePowerProfile("outer-sleep", "00:11:22:33:44:03", PowerTier.OUTER_WOL, PowerState.SLEEPING, 8, 0),
        ]
        plan = plan_power_routing(nodes, pending_slots=6, now_s=1000.0)
        self.assertEqual(plan.allocated_slots, 6)
        self.assertEqual([a.node_id for a in plan.allocations], ["triad-1", "outer-awake"])
        self.assertEqual(plan.wake_actions, ())
        self.assertEqual(plan.unmet_slots_after_wakes, 0)

    def test_demand_deficit_wakes_minimum_sleeping_outer_nodes(self) -> None:
        nodes = [
            NodePowerProfile("triad-1", "00:11:22:33:44:01", PowerTier.HOT_TRIAD, PowerState.AWAKE, 4, 4, temp_c=55.0),
            NodePowerProfile(
                "outer-waking",
                "00:11:22:33:44:02",
                PowerTier.OUTER_WOL,
                PowerState.WAKING,
                4,
                0,
                wake_requested_at_s=980.0,
                wake_boot_timeout_s=90.0,
            ),
            NodePowerProfile("outer-small", "00:11:22:33:44:03", PowerTier.OUTER_WOL, PowerState.SLEEPING, 4, 0),
            NodePowerProfile("outer-large", "00:11:22:33:44:04", PowerTier.OUTER_WOL, PowerState.SLEEPING, 8, 0),
        ]
        # Demand = 10; waking covers 4 -> deficit = 6 -> waking outer-large (8) alone suffices.
        plan = plan_power_routing(nodes, pending_slots=10, now_s=1000.0)
        self.assertEqual(plan.allocated_slots, 0)
        self.assertEqual(plan.waking_in_flight_slots, 4)
        self.assertEqual([w.node_id for w in plan.wake_actions], ["outer-large"])
        self.assertEqual(plan.unmet_slots_after_wakes, 0)

    def test_wake_timeout_flagged_without_infinite_wait(self) -> None:
        nodes = [
            NodePowerProfile(
                "outer-stuck",
                "00:11:22:33:44:02",
                PowerTier.OUTER_WOL,
                PowerState.WAKING,
                8,
                0,
                wake_requested_at_s=800.0,
                wake_boot_timeout_s=90.0,
            ),
            NodePowerProfile("outer-backup", "00:11:22:33:44:03", PowerTier.OUTER_WOL, PowerState.SLEEPING, 8, 0),
        ]
        plan = plan_power_routing(nodes, pending_slots=4, now_s=1000.0)
        self.assertEqual(len(plan.timed_out_wakes), 1)
        self.assertEqual(plan.timed_out_wakes[0].node_id, "outer-stuck")
        self.assertEqual(plan.excluded_nodes["outer-stuck"], "wake_timed_out")
        self.assertEqual(plan.waking_in_flight_slots, 0)
        self.assertEqual([w.node_id for w in plan.wake_actions], ["outer-backup"])

    def test_idle_sleep_reclaims_outer_only_never_hot_triad_or_busy(self) -> None:
        nodes = [
            NodePowerProfile("triad-idle", "00:11:22:33:44:01", PowerTier.HOT_TRIAD, PowerState.AWAKE, 8, 0, idle_since_s=0.0),
            NodePowerProfile("outer-busy", "00:11:22:33:44:02", PowerTier.OUTER_WOL, PowerState.AWAKE, 8, 1, idle_since_s=0.0),
            NodePowerProfile("outer-fresh", "00:11:22:33:44:03", PowerTier.OUTER_WOL, PowerState.AWAKE, 8, 0, idle_since_s=950.0),
            NodePowerProfile("outer-stale", "00:11:22:33:44:04", PowerTier.OUTER_WOL, PowerState.AWAKE, 8, 0, idle_since_s=200.0),
        ]
        plan = plan_power_routing(nodes, pending_slots=0, now_s=1000.0, idle_sleep_after_s=600.0)
        self.assertEqual([s.node_id for s in plan.sleep_actions], ["outer-stale"])
        self.assertEqual(plan.sleep_actions[0].idle_seconds, 800.0)

    def test_cli_plan_and_wol_dry_run_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            state_path.write_text(
                json.dumps(
                    {
                        "nodes": [
                            {
                                "node_id": "triad-1",
                                "mac_address": "00:11:22:33:44:01",
                                "tier": "hot_triad",
                                "power_state": "awake",
                                "slots_total": 4,
                                "slots_used": 4,
                            },
                            {
                                "node_id": "outer-1",
                                "mac_address": "00:11:22:33:44:02",
                                "tier": "outer_wol",
                                "power_state": "sleeping",
                                "slots_total": 8,
                                "slots_used": 0,
                                "wol_broadcast": "10.50.0.255",
                            },
                        ]
                    }
                ),
                encoding="utf-8",
            )
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = main(["plan", "--state", str(state_path), "--pending-slots", "6", "--now-s", "1000", "--json"])
            self.assertEqual(rc, 0)
            out = json.loads(buf.getvalue())
            self.assertEqual(len(out["wake_actions"]), 1)
            self.assertEqual(out["wake_actions"][0]["node_id"], "outer-1")

            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = main(["wol", "--mac", "00:11:22:33:44:02", "--broadcast", "10.50.0.255", "--dry-run", "--json"])
            self.assertEqual(rc2, 0)
            out2 = json.loads(buf2.getvalue())
            self.assertTrue(out2["dry_run"])
            self.assertEqual(out2["packet_bytes"], 102)


if __name__ == "__main__":
    unittest.main()
