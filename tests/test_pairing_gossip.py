"""Fleet gossip tests (GOSSIP.md).

Covered: the packet round-trip and its wire bound, the tolerant
reader, refusal of foreign/tampered packets, peer aging through the
stage vocabulary, the partition-vs-silence distinction, key-epoch
overlap during rotation, table persistence, the FleetStore's key
issuance and the report response that carries it, two live services
exchanging packets on loopback, and the console's read path.
"""

from __future__ import annotations

import importlib.util
import json
import os
import socket
import stat
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

from freetalon.pairing import gossip
from freetalon.pairing.server import make_server
from freetalon.pairing.store import PairingStore
from freetalon.pairing.updates import FleetStore

NODE_A = "aa" * 16
NODE_B = "bb" * 16
NODE_C = "cc" * 16
KEY1 = bytes(range(32))
KEY2 = bytes(range(32, 64))
RING1 = {1: KEY1}

METRICS = {
    "ts": "2026-12-21T20:00:00Z",
    "cpu_load": 0.42,
    "ram_pct": 37,
    "disk_pct": 88,
    "net_bps": 1234.5,
    "temp_c": 41.0,
    "uptime_s": 3600,
}


class FakeClock:
    def __init__(self) -> None:
        self.wall = 1_700_000_000.0
        self.mono = 1000.0

    def now(self) -> float:
        return self.wall

    def tick(self) -> float:
        return self.mono

    def advance(self, seconds: float) -> None:
        self.wall += seconds
        self.mono += seconds


def make_table(clock: FakeClock, self_id: str = NODE_A) -> gossip.PeerTable:
    return gossip.PeerTable(self_id, now_fn=clock.now, mono_fn=clock.tick)


def state_packet(sender: str, clock: FakeClock, *, key: bytes = KEY1,
                 epoch: int = 1, digest=None, metrics=METRICS,
                 hostname: str = "freetalon-x", seq: int = 1,
                 extra: dict | None = None) -> dict:
    packet = gossip.build_state_packet(
        machine_id=sender, hostname=hostname, seq=seq,
        wall_ts=clock.now(), metrics=metrics, console_version="3.14",
        digest=digest or {}, key=key, epoch=epoch)
    if extra:
        packet.update(extra)
        packet["sig"] = gossip._signature(packet, key)
    return packet


class PacketCodecTests(unittest.TestCase):
    def test_round_trip_through_peer_table(self) -> None:
        clock = FakeClock()
        table = make_table(clock)
        packet = state_packet(NODE_B, clock, hostname="freetalon-9c00")
        wire = gossip.packet_to_bytes(packet)
        self.assertLessEqual(len(wire), gossip.MAX_PACKET_BYTES)
        parsed = gossip.parse_packet(wire)
        self.assertIsNotNone(parsed)
        self.assertTrue(table.record(parsed, RING1))
        view = table.view()
        self.assertEqual(len(view), 1)
        entry = view[0]
        self.assertEqual(entry["machine_id"], NODE_B)
        self.assertEqual(entry["hostname"], "freetalon-9c00")
        self.assertEqual(entry["stage"], gossip.STAGE_FRESH)
        self.assertEqual(entry["metrics"]["cpu_load"], 0.42)
        self.assertEqual(entry["metrics"]["disk_pct"], 88)
        self.assertFalse(entry["second_hand"])

    def test_size_bound_sheds_oldest_digest_first(self) -> None:
        clock = FakeClock()
        digest = {}
        # 40 digest entries with long ages: far more than fits beside
        # a state packet. Freshest (smallest age) must survive.
        for i in range(40):
            digest["%08x" % i] = float(1000 - i)
        packet = gossip.build_state_packet(
            machine_id=NODE_B, hostname="freetalon-longhostname", seq=1,
            wall_ts=clock.now(), metrics=METRICS, console_version="3.14",
            digest=digest, key=KEY1, epoch=1)
        wire = gossip.packet_to_bytes(packet)
        self.assertLessEqual(len(wire), gossip.MAX_PACKET_BYTES)
        self.assertTrue(packet["dg"])
        ages = list(packet["dg"].values())
        self.assertEqual(ages, sorted(ages))
        self.assertEqual(min(ages), 961)

    def test_tolerant_reader_unknown_fields_and_types(self) -> None:
        clock = FakeClock()
        table = make_table(clock)
        packet = state_packet(NODE_B, clock, extra={"future_field": [1, 2]})
        self.assertTrue(table.record(packet, RING1))
        other = state_packet(NODE_B, clock)
        other["t"] = "z"  # a future type: not this reader's business
        other["sig"] = gossip._signature(other, KEY1)
        self.assertFalse(table.record(other, RING1))
        bare = state_packet(NODE_C, clock, metrics=None)
        self.assertTrue(table.record(bare, RING1))
        entry = [e for e in table.view() if e["machine_id"] == NODE_C][0]
        self.assertIsNone(entry["metrics"])

    def test_foreign_and_tampered_packets_ignored(self) -> None:
        clock = FakeClock()
        table = make_table(clock)
        foreign = state_packet(NODE_B, clock, key=KEY2, epoch=9)
        self.assertFalse(table.record(foreign, RING1))
        tampered = state_packet(NODE_B, clock)
        tampered["hn"] = "freetalon-liar"  # changed after signing
        self.assertFalse(table.record(tampered, RING1))
        self.assertIsNone(gossip.parse_packet(b"\x00\xff not json"))
        self.assertIsNone(gossip.parse_packet(b"x" * 600))
        self.assertEqual(len(table), 0)

    def test_own_echo_ignored(self) -> None:
        clock = FakeClock()
        table = make_table(clock, self_id=NODE_B)
        self.assertFalse(table.record(state_packet(NODE_B, clock), RING1))


class PeerAgingTests(unittest.TestCase):
    def test_stages_age_fresh_stale_silent(self) -> None:
        clock = FakeClock()
        table = make_table(clock)
        self.assertTrue(table.record(state_packet(NODE_B, clock), RING1))
        stage = lambda: table.view()[0]["stage"]
        self.assertEqual(stage(), gossip.STAGE_FRESH)
        clock.advance(30)
        self.assertEqual(stage(), gossip.STAGE_STALE)
        clock.advance(400)
        self.assertEqual(stage(), gossip.STAGE_SILENT)

    def test_partition_is_not_silence(self) -> None:
        clock = FakeClock()
        table = make_table(clock)
        # C reports, and C's digest holds fresh word of B. A has
        # never heard B directly: B is alive, A is partitioned.
        self.assertTrue(table.record(
            state_packet(NODE_C, clock, digest={NODE_B[:8]: 5.0}), RING1))
        by_id = {e["id_prefix"]: e for e in table.view()}
        entry = by_id[NODE_B[:8]]
        self.assertEqual(entry["stage"], gossip.STAGE_PARTITIONED)
        self.assertTrue(entry["second_hand"])
        self.assertEqual(entry["via"], [NODE_C])
        # C's word ages out: now nobody in A's hearing has fresh
        # word of B — that is silence, a different fact.
        clock.advance(400)
        by_id = {e["id_prefix"]: e for e in table.view()}
        self.assertEqual(by_id[NODE_B[:8]]["stage"], gossip.STAGE_SILENT)

    def test_previous_epoch_accepted_during_rotation(self) -> None:
        clock = FakeClock()
        table = make_table(clock)
        ring = {1: KEY1, 2: KEY2}
        self.assertTrue(table.record(
            state_packet(NODE_B, clock, key=KEY1, epoch=1), ring))
        self.assertTrue(table.record(
            state_packet(NODE_C, clock, key=KEY2, epoch=2), ring))
        # Ring membership is the epoch policy: a key the ring does
        # not hold — rotated out, or never fleet — does not verify,
        # whatever epoch the packet claims.
        self.assertFalse(table.record(
            state_packet(NODE_B, clock, key=bytes(range(64, 96)),
                         epoch=7), ring))

    def test_persistence_round_trip_resumes_ages(self) -> None:
        clock = FakeClock()
        table = make_table(clock)
        self.assertTrue(table.record(state_packet(NODE_B, clock), RING1))
        clock.advance(40)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "gossip-peers.json")
            table.save(path)
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
            loaded = gossip.PeerTable.load(
                path, NODE_A, now_fn=clock.now, mono_fn=clock.tick)
        self.assertIsNotNone(loaded)
        entry = loaded.view()[0]
        self.assertEqual(entry["machine_id"], NODE_B)
        self.assertAlmostEqual(entry["direct_age_s"], 40.0, places=5)
        self.assertEqual(entry["stage"], gossip.STAGE_STALE)


class KeyIssuanceTests(unittest.TestCase):
    def test_fleet_store_material_stable_and_private(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            first = FleetStore(tmp).gossip_material()
            second = FleetStore(tmp).gossip_material()
            self.assertEqual(first, second)
            self.assertEqual(first["epoch"], 1)
            self.assertEqual(len(bytes.fromhex(first["key"])), 32)
            mode = stat.S_IMODE(os.stat(os.path.join(tmp, "gossip-key.json")).st_mode)
            self.assertEqual(mode, 0o600)

    def test_report_response_carries_gossip_material(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = PairingStore(os.path.join(tmp, "pairing.json"))
            httpd = make_server(store, None, host="127.0.0.1", port=0,
                                fleet_dir=os.path.join(tmp, "fleet"))
            thread = threading.Thread(
                target=httpd.serve_forever,
                kwargs={"poll_interval": 0.01},
                daemon=True,
            )
            thread.start()
            try:
                port = httpd.server_address[1]
                body = json.dumps({
                    "machine_id": NODE_B, "hostname": "freetalon-9c00",
                    "console_version": "3.14",
                }).encode()
                req = urllib.request.Request(
                    "http://127.0.0.1:%d/fleet/report" % port, data=body,
                    headers={"Content-Type": "application/json"},
                    method="POST")
                with urllib.request.urlopen(req, timeout=5) as resp:
                    payload = json.loads(resp.read().decode())
                self.assertTrue(payload["ok"])
                self.assertEqual(payload["gossip"]["epoch"], 1)
                self.assertEqual(len(bytes.fromhex(payload["gossip"]["key"])), 32)
            finally:
                httpd.shutdown()
                thread.join(timeout=3.0)
                httpd.server_close()
            self.assertFalse(
                thread.is_alive(),
                "HTTP server thread did not stop cleanly",
            )


def _free_udp_ports(count: int) -> tuple[int, ...]:
    """Allocate ``count`` distinct OS-assigned ephemeral UDP ports."""
    socks = []
    try:
        ports = []
        for _ in range(count):
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.bind(("127.0.0.1", 0))
            socks.append(s)
            ports.append(s.getsockname()[1])
        return tuple(ports)
    finally:
        for s in socks:
            s.close()


class LiveExchangeTests(unittest.TestCase):
    def test_two_services_hear_each_other(self) -> None:
        clock = time.time
        ring = {1: KEY1}
        port_a, port_b = _free_udp_ports(2)
        table_a = gossip.PeerTable(NODE_A)
        table_b = gossip.PeerTable(NODE_B)
        common = dict(
            keyring_fn=lambda: ring, metrics_fn=lambda: METRICS,
            version_fn=lambda: "3.14", interval_s=0.2)
        svc_a = gossip.GossipService(
            table=table_a, self_id=NODE_A,
            hostname_fn=lambda: "freetalon-a",
            target_fn=lambda: ("127.0.0.1", port_b), port=port_a, **common)
        svc_b = gossip.GossipService(
            table=table_b, self_id=NODE_B,
            hostname_fn=lambda: "freetalon-b",
            target_fn=lambda: ("127.0.0.1", port_a), port=port_b, **common)
        threads = [threading.Thread(target=s.run, daemon=True)
                   for s in (svc_a, svc_b)]
        for t in threads:
            t.start()
        try:
            deadline = clock() + 5.0
            while clock() < deadline:
                if len(table_a) == 1 and len(table_b) == 1:
                    break
                time.sleep(0.05)
            self.assertEqual(table_a.view()[0]["machine_id"], NODE_B)
            self.assertEqual(table_a.view()[0]["stage"], gossip.STAGE_FRESH)
            self.assertEqual(table_b.view()[0]["machine_id"], NODE_A)
        finally:
            svc_a.stop()
            svc_b.stop()
            for t in threads:
                t.join(timeout=3.0)
        self.assertTrue(all(not t.is_alive() for t in threads))


CONSOLE_PATH = (
    Path(__file__).resolve().parents[1]
    / "freetalon" / "pairing" / "node_console.py"
)


class ConsoleReadPathTests(unittest.TestCase):
    """The console is a standalone script; load it by path with its
    sandbox env in a temp tree, as the other console tests do."""

    def _load_console(self, tmp: Path):
        env = {
            "FREETALON_ETC": str(tmp / "etc"),
            "FREETALON_VAR": str(tmp / "var"),
            "FREETALON_APPLY": "0",
            "FREETALON_MACHINE_ID": NODE_A,
        }
        with mock.patch.dict(os.environ, env, clear=False):
            spec = importlib.util.spec_from_file_location(
                "node_console_gossip_test", CONSOLE_PATH)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
        return module

    def test_key_material_round_trip_and_peer_lines(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            console = self._load_console(Path(tmp))
            console._note_gossip_material({"epoch": 1, "key": KEY1.hex()})
            self.assertEqual(console._gossip_keyring(), {1: KEY1})
            console._note_gossip_material({"epoch": 2, "key": KEY2.hex()})
            self.assertEqual(console._gossip_keyring(), {1: KEY1, 2: KEY2})
            clock = FakeClock()
            table = gossip.PeerTable(
                NODE_A, now_fn=clock.now, mono_fn=clock.tick)
            self.assertTrue(table.record(
                state_packet(NODE_B, clock, hostname="freetalon-9c2c"),
                {1: KEY1}))
            console._GOSSIP_TABLE = table
            lines = console._peer_lines()
            text = "\n".join(lines)
            self.assertIn("freetalon-9c2c", text)
            self.assertIn("FRESH", text)


class PhantomSelfTests(unittest.TestCase):
    """2026-12-22 (QUEUE N, D1): the view must never mint a
    digest-only doppelganger of the VIEWER. record() refuses self
    packets, so self is never a direct peer — but every peer's
    digest names self, and the digest-only branch used to add it
    back as a phantom "?<prefix>" entry, usually PARTITIONED.
    Proven live: 9c2c's own screen drew "?69c7c - PARTITIONED,
    heard via cdb1" beside the real "9c2c *" self entry, and the
    footer counted 11 nodes for a 10-node fleet."""

    def test_view_never_emits_self_from_a_peers_digest(self) -> None:
        clock = FakeClock()
        table = make_table(clock)  # self is NODE_A
        pkt = state_packet(NODE_B, clock, digest={NODE_A[:8]: 5})
        self.assertTrue(table.record(pkt, RING1))
        entries = table.view()
        self.assertNotIn(NODE_A, [e["machine_id"] for e in entries])
        self.assertNotIn(NODE_A[:8], [e["id_prefix"] for e in entries])
        self.assertIn(NODE_B, [e["machine_id"] for e in entries])

    def test_digest_only_stranger_still_appears(self) -> None:
        # The guard is for SELF only: a digest-only stranger is
        # legitimate hearsay and keeps its entry.
        clock = FakeClock()
        table = make_table(clock)
        pkt = state_packet(NODE_B, clock, digest={NODE_C[:8]: 30})
        self.assertTrue(table.record(pkt, RING1))
        prefixes = [e["id_prefix"] for e in table.view()]
        self.assertIn(NODE_C[:8], prefixes)


class _FakeProbe:
    def __init__(self, src: str) -> None:
        self._src = src

    def connect(self, _addr) -> None:
        pass

    def getsockname(self):
        return (self._src, 0)

    def close(self) -> None:
        pass


def _service(clock, keyring_fn):
    return gossip.GossipService(
        table=make_table(clock), keyring_fn=keyring_fn,
        self_id=NODE_A, hostname_fn=lambda: "freetalon-x",
        metrics_fn=lambda: None, version_fn=lambda: "t",
        now_fn=clock.now, mono_fn=clock.tick)


class ServiceHealthTests(unittest.TestCase):
    """2026-12-22 (QUEUE N, D2): a gossip service must not be able
    to fail invisibly. 77fa sat bound-but-silent for hours after a
    power cycle — no packet, no error, no surface. The service now
    keeps health counters and a mute reason, and its broadcast
    target is re-derived instead of cached for the process
    lifetime (a boot-time probe can bind the wrong subnet's .255
    before DHCP lands, and the old code kept it forever)."""

    def test_mute_without_key_material_is_named(self) -> None:
        clock = FakeClock()
        svc = _service(clock, lambda: {})

        class Sock:
            def sendto(self, _data, _addr):
                raise AssertionError("must not send without a key")

        self.assertFalse(svc._send_once(Sock()))
        stats = svc.stats()
        self.assertEqual(stats["mute"], "no-key")
        self.assertEqual(stats["sent_ok"], 0)
        self.assertEqual(stats["sent_fail"], 1)

    def test_send_failure_is_recorded_and_target_invalidated(self) -> None:
        clock = FakeClock()
        svc = _service(clock, lambda: dict(RING1))
        svc._target = ("10.50.0.255", gossip.DEFAULT_PORT)

        class Sock:
            def sendto(self, _data, _addr):
                raise OSError("network unreachable")

        self.assertFalse(svc._send_once(Sock()))
        stats = svc.stats()
        self.assertEqual(stats["sent_ok"], 0)
        self.assertEqual(stats["sent_fail"], 1)
        self.assertIn("unreachable", stats["last_error"])
        self.assertIsNone(svc._target)

    def test_successful_send_clears_health(self) -> None:
        clock = FakeClock()
        svc = _service(clock, lambda: dict(RING1))
        sent = []

        class Sock:
            def sendto(self, data, addr):
                sent.append((data, addr))

        self.assertTrue(svc._send_once(Sock()))
        stats = svc.stats()
        self.assertEqual(stats["sent_ok"], 1)
        self.assertIsNone(stats["mute"])
        self.assertIsNone(stats["last_error"])
        self.assertEqual(stats["last_send_age_s"], 0.0)
        self.assertEqual(len(sent), 1)

    def test_broadcast_target_is_rederived_not_cached_forever(self) -> None:
        clock = FakeClock()
        svc = _service(clock, lambda: dict(RING1))
        src = ["10.50.0.99"]
        with mock.patch.object(
                gossip.socket, "socket",
                lambda *a, **k: _FakeProbe(src[0])):
            self.assertEqual(svc._broadcast_target(),
                             ("10.50.0.255", gossip.DEFAULT_PORT))
            src[0] = "10.99.0.7"  # the box moved: new source subnet
            clock.advance(61.0)
            self.assertEqual(svc._broadcast_target(),
                             ("10.99.0.255", gossip.DEFAULT_PORT))



if __name__ == "__main__":
    unittest.main()
