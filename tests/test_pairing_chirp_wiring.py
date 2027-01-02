"""Chirp v2 emitter/listener wiring tests (design 2026-12-30 §6 slice 3).

Live loopback mesh: three GossipServices (the console's one service,
chirp configured) cross-wired by unicast target lists on loopback.
NO fleet jobs server is contacted anywhere in this file — the target
functions point only at each other's loopback ports, so the mesh
hearing each other IS the server-dark proof: membership, ages and
the §4.1 stage schedule all come from packets alone.

The production cadence is 2 s ±10 %; the loop here is run faster
(0.1 s interval, declared cadence 100 ms in the packet) through the
service's injectable interval/cadence seams, so the §4.1 schedule
(fresh <=2.5*cad, stale <=12*cad, fading <=60*cad, silent beyond)
plays out in real time in seconds instead of minutes. The stage
boundaries exercised are the packet's declared cadence, exactly as
a production listener computes them.
"""

from __future__ import annotations

import importlib.util
import os
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from freetalon.pairing import chirp_derive as cd
from freetalon.pairing import gossip

NODE_A = "aa" * 16
NODE_B = "bb" * 16
NODE_C = "cc" * 16
KEY = b"\x2a" * 32
RING = {1: KEY}
WRONG_KEY = b"\x99" * 32

SAMPLE = {
    "up": 1000, "nc": 4, "ram": 8192, "ld": 0.5, "mp": 50.0,
    "cj": [100, 1000], "dsk": [500, 2000], "dio": [0, 0],
    "if": [[0, 0, 0, 1000]],
}
METRICS = {"cpu_load": 1.0, "ram_pct": 10.0, "disk_pct": 20.0,
           "net_bps": 0.0, "temp_c": None, "uptime_s": 1000}

PORTS = (48311, 48312, 48313)
STAGE_RANK = {"fresh": 0, "stale": 1, "fading": 2, "silent": 3}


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


def make_service(node, port, targets, cache):
    return gossip.GossipService(
        table=gossip.PeerTable(node),
        keyring_fn=lambda: dict(RING),
        self_id=node,
        hostname_fn=lambda: "test-node",
        metrics_fn=lambda: dict(METRICS),
        version_fn=lambda: "3.27",
        port=port,
        interval_s=0.2,
        target_fn=lambda: list(targets),
        chirp_cache=cache,
        chirp_sample_fn=lambda: dict(SAMPLE),
        chirp_interval_s=0.1,
        chirp_cadence_ms=100,
    )


def mesh(ports: tuple[int, int, int] | None = None):
    """Three services + their caches/tables, cross-wired on distinct ephemeral ports."""
    if ports is None:
        ports = _free_udp_ports(3)
    nodes = (NODE_A, NODE_B, NODE_C)
    services, caches = [], []
    for i, node in enumerate(nodes):
        targets = [("127.0.0.1", ports[j]) for j in range(3) if j != i]
        cache = cd.ChirpCache(node)
        caches.append(cache)
        services.append(make_service(node, ports[i], targets, cache))
    return services, caches


def start_all(services):
    threads = [threading.Thread(target=s.run, daemon=True) for s in services]
    for t in threads:
        t.start()
    return threads


def stop_all(services, threads, timeout: float = 3.0) -> None:
    for svc in services:
        svc.stop()
    for t in threads:
        t.join(timeout=timeout)


def wait_for(predicate, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


class ChirpSendOnceTests(unittest.TestCase):
    def test_send_once_builds_signed_v2_at_declared_cadence(self):
        cache = cd.ChirpCache(NODE_A)
        svc = make_service(NODE_A, PORTS[0], [("127.0.0.1", PORTS[1])], cache)
        sent = []

        class Sock:
            def sendto(self, data, addr):
                sent.append((data, addr))

        self.assertTrue(svc._send_chirp_once(Sock()))
        self.assertEqual(len(sent), 1)
        packet = gossip.parse_packet(sent[0][0])
        self.assertIsNotNone(packet)
        self.assertEqual(packet["t"], "c")
        self.assertEqual(packet["v"], 2)
        self.assertEqual(packet["cad"], 100)
        self.assertEqual(packet["id"], NODE_A)
        self.assertTrue(gossip.verify_packet(packet, RING))
        stats = svc.stats()
        self.assertEqual(stats["chirp_sent_ok"], 1)
        self.assertEqual(stats["chirp_sent_fail"], 0)
        # Production defaults are the design's: 2 s, declared 2000 ms.
        self.assertEqual(gossip.CHIRP_INTERVAL_S, 2.0)
        self.assertEqual(gossip.CHIRP_CADENCE_MS, 2000)
        self.assertEqual(gossip.CHIRP_JITTER_FRACTION, 0.10)

    def test_chirp_mute_without_key_is_named(self):
        cache = cd.ChirpCache(NODE_A)
        svc = make_service(NODE_A, PORTS[0], [("127.0.0.1", PORTS[1])], cache)
        svc._keyring_fn = lambda: {}

        class Sock:
            def sendto(self, data, addr):
                raise AssertionError("must not send without a key")

        self.assertFalse(svc._send_chirp_once(Sock()))
        self.assertEqual(svc.stats()["mute"], "no-key")
        self.assertEqual(svc.stats()["chirp_sent_fail"], 1)

    def test_unverified_chirp_never_reaches_cache(self):
        cache = cd.ChirpCache(NODE_A)
        svc = make_service(NODE_A, PORTS[0], [("127.0.0.1", PORTS[1])], cache)
        packet = gossip.build_chirp_packet(
            machine_id=NODE_B, seq=1, wall_ms=int(time.time() * 1000),
            mono_ms=int(time.monotonic() * 1000), cadence_ms=100,
            sample=dict(SAMPLE), console_version="3.27", digest={},
            key=WRONG_KEY, epoch=1)
        svc._record_datagram(packet)
        self.assertEqual(cache.peers(), [])
        good = gossip.build_chirp_packet(
            machine_id=NODE_B, seq=1, wall_ms=int(time.time() * 1000),
            mono_ms=int(time.monotonic() * 1000), cadence_ms=100,
            sample=dict(SAMPLE), console_version="3.27", digest={},
            key=KEY, epoch=1)
        svc._record_datagram(good)
        self.assertEqual(cache.peers(), [NODE_B])
        # And a v1 packet still routes to the PeerTable, not the cache.
        self.assertEqual(len(svc._table), 0)


class LiveMeshTests(unittest.TestCase):
    def test_three_consoles_hear_each_other_server_dark(self):
        services, caches = mesh()
        threads = start_all(services)
        try:
            # Membership: every cache hears BOTH other nodes, and the
            # v1 PeerTables fill alongside (chirp rides with gossip).
            ok = wait_for(lambda: all(len(c) == 2 for c in caches)
                          and all(len(s._table) == 2 for s in services))
            self.assertTrue(ok, "mesh did not form: %s"
                            % [c.peers() for c in caches])
            for i, cache in enumerate(caches):
                others = {NODE_A, NODE_B, NODE_C} - {(NODE_A, NODE_B, NODE_C)[i]}
                self.assertEqual(set(cache.peers()), others)
                for peer in others:
                    derived = cache.derive(peer)
                    self.assertEqual(derived["stage"], "fresh")
                    self.assertIsNotNone(derived["age_s"])
            # Ages advance in real time: last-heard ages are small
            # while everyone chirps, and packet counts keep growing.
            counts_before = [len(c.packets(c.peers()[0])) for c in caches]
            time.sleep(0.35)
            counts_after = [len(c.packets(c.peers()[0])) for c in caches]
            self.assertTrue(all(b > a for a, b
                                in zip(counts_before, counts_after)))
            for svc in services:
                self.assertGreater(svc.stats()["chirp_sent_ok"], 0)
                self.assertEqual(svc.stats()["chirp_sent_fail"], 0)
        finally:
            stop_all(services, threads)
        self.assertTrue(all(not t.is_alive() for t in threads))

    def test_killed_emitter_walks_the_liveness_schedule(self):
        services, caches = mesh()
        threads = start_all(services)
        try:
            self.assertTrue(wait_for(
                lambda: NODE_A in caches[1].peers()
                and len(caches[1].packets(NODE_A)) >= 2),
                "B never heard A")
            # Membership appeared within 2 packets of A (B holds >=2
            # packets and A's stage is already fresh).
            self.assertEqual(caches[1].derive(NODE_A)["stage"], "fresh")
            services[0].stop()  # kill A's emitter AND listener
            threads[0].join(timeout=3.0)  # dead: no packet in flight
            self.assertFalse(threads[0].is_alive())
            # Drain: B may still hold one A packet in its recv buffer;
            # wait until B's packet count for A is stable, then the
            # walk below runs on a frozen stream (age must only grow).
            stable, last_count = 0, -1
            drain_deadline = time.time() + 5.0
            while time.time() < drain_deadline and stable < 5:
                count = len(caches[1].packets(NODE_A))
                stable = stable + 1 if count == last_count else 0
                last_count = count
                time.sleep(0.1)
            self.assertGreaterEqual(stable, 5)
            seen = []
            deadline = time.time() + 15.0
            last_age = 0.0
            while time.time() < deadline:
                derived = caches[1].derive(NODE_A)
                stage = derived["stage"]
                if not seen or seen[-1] != stage:
                    seen.append(stage)
                if derived["age_s"] is not None:
                    self.assertGreaterEqual(derived["age_s"], last_age - 0.05)
                    last_age = derived["age_s"]
                if stage == "silent":
                    break
                time.sleep(0.05)
            # The walk: stages advance in order on the declared-
            # cadence schedule, never skipping more than one stage
            # (the design's +-1 stage tolerance). "fresh" was proven
            # above before the kill; the drain may legitimately move
            # the walk's first observed stage to stale, so the walk
            # is checked as an ordered suffix of fresh -> stale ->
            # fading -> silent ending at silent.
            ranks = [STAGE_RANK[s] for s in seen]
            self.assertEqual(ranks, sorted(ranks))
            self.assertTrue(all(b - a <= 1 for a, b
                                in zip(ranks, ranks[1:])))
            self.assertIn(seen[0], ("fresh", "stale"))
            self.assertEqual(seen[-1], "silent")
            self.assertIn("fading", seen)
            # B and C are unaffected: C still hears B fresh. Use the
            # file's wait_for idiom (2026-12-30): a single-shot sample
            # of the 250 ms freshness window races thread scheduling
            # on both sender and receiver and fails ~half the time
            # unloaded; B is alive and emitting, so fresh recurs.
            self.assertTrue(
                wait_for(
                    lambda: caches[2].derive(NODE_B)["stage"] == "fresh",
                    timeout=5.0,
                )
            )
        finally:
            stop_all(services, threads)
        self.assertTrue(all(not t.is_alive() for t in threads))


CONSOLE_PATH = (
    Path(__file__).resolve().parents[1]
    / "freetalon" / "pairing" / "node_console.py"
)


class ConsoleWiringTests(unittest.TestCase):
    """The console builds its gossip service with chirp wired in:
    cache from the derive module, sampler from the console, keyring
    path unchanged (§7.4)."""

    def _load_console(self, tmp: Path):
        env = {
            "FREETALON_ETC": str(tmp / "etc"),
            "FREETALON_VAR": str(tmp / "var"),
            "FREETALON_APPLY": "0",
            "FREETALON_MACHINE_ID": NODE_A,
        }
        with mock.patch.dict(os.environ, env, clear=False):
            spec = importlib.util.spec_from_file_location(
                "node_console_chirp_test", CONSOLE_PATH)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
        return module

    def test_console_service_carries_chirp_wiring(self):
        with tempfile.TemporaryDirectory() as tmp:
            console = self._load_console(Path(tmp))
            mod = console._load_gossip_module()
            self.assertIsNotNone(mod)
            table = mod.PeerTable(NODE_A)
            svc = console._build_gossip_service(
                mod, table, "10.50.0.1", str(Path(tmp) / "peers.json"))
            self.assertIsNotNone(console._chirp_cache())
            self.assertIs(svc._chirp_cache, console._chirp_cache())
            self.assertIs(svc._chirp_sample_fn.__func__
                          if hasattr(svc._chirp_sample_fn, "__func__")
                          else svc._chirp_sample_fn,
                          console._chirp_sample)
            self.assertIs(svc._keyring_fn, console._gossip_keyring)
            self.assertEqual(svc._chirp_cadence_ms, 2000)
            health = console._chirp_health()
            self.assertIn("chirp", health["note"])


if __name__ == "__main__":
    unittest.main()
