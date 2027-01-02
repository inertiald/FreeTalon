"""CHIRP peer-state observability tests (Finding 2C, 2026-12-31).

Covers the local queryable peer-state surface added to
freetalon-node-console:
- Receive/drop counters and last-recv ages on GossipService (distinct
  from send counters; self echoes and unknown packet types are not
  miscounted as drops; absent values stay None, never zero).
- chirp_state_snapshot(): combines ChirpCache (v2) + PeerTable (v1) +
  GossipService stats into a read-only display hearsay document with
  monotonic last-seen ages, stages, counters, and honest off/mute/
  failing/quiet/ok status.
- Local Unix domain socket (chirp.sock): mode 0600, live ages computed
  at query time, stale-socket recovery, never unlinks a regular file,
  read-only (ignores client input), clean stop/unlink.
- Live loopback mesh -> Unix socket query (server-dark proof): a
  scoped call via query_chirp_socket() and `node_console.py
  --chirp-peers` returns live peer IDs, advancing ages, and counters.
- CLI `--chirp-peers` exits non-zero when the socket is unreachable
  (never prints fake data or zeros).
"""

from __future__ import annotations

import importlib.util
import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from freetalon.pairing import chirp_derive as cd
from freetalon.pairing import gossip

CONSOLE_PATH = (
    Path(__file__).resolve().parents[1]
    / "freetalon" / "pairing" / "node_console.py"
)

NODE_A = "aa" * 16
NODE_B = "bb" * 16
NODE_C = "cc" * 16
KEY = b"\x3c" * 32
RING = {2: KEY}
WRONG_KEY = b"\x88" * 32

SAMPLE = {
    "up": 1200, "nc": 4, "ram": 8192, "ld": 0.4, "mp": 42.0,
    "cj": [100, 1000], "dsk": [500, 2000], "dio": [0, 0],
    "if": [[0, 100, 200, 1000]],
}
METRICS = {
    "cpu_load": 0.4, "ram_pct": 42.0, "disk_pct": 25.0,
    "net_bps": 100.0, "temp_c": None, "uptime_s": 1200,
}


class FakeClock:
    def __init__(self, wall: float = 1_767_216_000.0, mono: float = 500.0):
        self.wall = wall
        self.mono = mono

    def now(self) -> float:
        return self.wall

    def monotonic(self) -> float:
        return self.mono

    def advance(self, seconds: float) -> None:
        self.wall += seconds
        self.mono += seconds


def _load_console(tmp: Path, extra_env: dict[str, str] | None = None):
    env = {
        "FREETALON_ETC": str(tmp / "etc"),
        "FREETALON_VAR": str(tmp / "var"),
        "FREETALON_APPLY": "0",
        "FREETALON_MACHINE_ID": NODE_A,
    }
    if extra_env:
        env.update(extra_env)
    with mock.patch.dict(os.environ, env, clear=False):
        spec = importlib.util.spec_from_file_location(
            "node_console_obs_test_%d" % time.monotonic_ns(), CONSOLE_PATH)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


def _make_chirp(sender: str, clock: FakeClock, seq: int = 1,
                key: bytes = KEY, epoch: int = 2, cadence_ms: int = 2000):
    return gossip.build_chirp_packet(
        machine_id=sender,
        seq=seq,
        wall_ms=int(clock.wall * 1000),
        mono_ms=int(clock.mono * 1000),
        cadence_ms=cadence_ms,
        sample=dict(SAMPLE),
        console_version="3.32",
        digest={},
        key=key,
        epoch=epoch,
    )


def _make_v1(sender: str, clock: FakeClock, seq: int = 1,
             hostname: str = "freetalon-peer", key: bytes = KEY,
             epoch: int = 2, digest: dict | None = None):
    return gossip.build_state_packet(
        machine_id=sender,
        hostname=hostname,
        seq=seq,
        wall_ts=clock.wall,
        metrics=dict(METRICS),
        console_version="3.32",
        digest=digest or {},
        key=key,
        epoch=epoch,
    )


def _free_udp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_for(predicate, timeout: float = 5.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def _wait_recv_quiescent(svc, quiet_s: float = 0.30, timeout: float = 3.0) -> bool:
    """Wait until svc receive counters stay unchanged for quiet_s seconds."""
    def _counts():
        st = svc.stats()
        return (
            st["recv_ok"],
            st["chirp_recv_ok"],
            st["recv_drop"],
            st["chirp_recv_drop"],
        )

    last = _counts()
    since = time.monotonic()
    deadline = since + timeout
    while time.monotonic() < deadline:
        time.sleep(0.02)
        cur = _counts()
        if cur != last:
            last = cur
            since = time.monotonic()
        elif time.monotonic() - since >= quiet_s:
            return True
    return False


class GossipRecvCounterTests(unittest.TestCase):
    def _service(self, clock: FakeClock):
        table = gossip.PeerTable(NODE_A, now_fn=clock.now, mono_fn=clock.monotonic)
        cache = cd.ChirpCache(NODE_A, now_fn=clock.now, mono_fn=clock.monotonic)
        svc = gossip.GossipService(
            table=table,
            keyring_fn=lambda: dict(RING),
            self_id=NODE_A,
            hostname_fn=lambda: "node-a",
            metrics_fn=lambda: dict(METRICS),
            version_fn=lambda: "3.32",
            port=0,
            target_fn=lambda: ("127.0.0.1", 9),
            now_fn=clock.now,
            mono_fn=clock.monotonic,
            chirp_cache=cache,
            chirp_sample_fn=lambda: dict(SAMPLE),
        )
        return svc, table, cache

    def test_initial_recv_counters_and_absent_ages(self):
        clock = FakeClock()
        svc, _, _ = self._service(clock)
        st = svc.stats()
        self.assertEqual(st["recv_ok"], 0)
        self.assertEqual(st["recv_drop"], 0)
        self.assertEqual(st["chirp_recv_ok"], 0)
        self.assertEqual(st["chirp_recv_drop"], 0)
        self.assertEqual(st["parse_drop"], 0)
        self.assertIsNone(st["last_recv_age_s"])
        self.assertIsNone(st["chirp_last_recv_age_s"])

    def test_accept_drop_self_echo_and_unknown_type(self):
        clock = FakeClock()
        svc, table, cache = self._service(clock)
        # Valid v1 and v2 from NODE_B.
        svc._record_datagram(_make_v1(NODE_B, clock, seq=1))
        clock.advance(1.0)
        svc._record_datagram(_make_chirp(NODE_B, clock, seq=1))
        # Bad signatures from NODE_C.
        svc._record_datagram(_make_v1(NODE_C, clock, seq=1, key=WRONG_KEY))
        svc._record_datagram(_make_chirp(NODE_C, clock, seq=1, key=WRONG_KEY))
        # Self echoes (broadcast socket hears itself) are not drops.
        svc._record_datagram(_make_v1(NODE_A, clock, seq=1))
        svc._record_datagram(_make_chirp(NODE_A, clock, seq=1))
        # Unknown packet type is tolerated, not counted as a drop.
        svc._record_datagram({"v": 9, "t": "z", "id": NODE_C})
        clock.advance(2.5)
        st = svc.stats()
        self.assertEqual(st["recv_ok"], 1)
        self.assertEqual(st["recv_drop"], 1)
        self.assertEqual(st["chirp_recv_ok"], 1)
        self.assertEqual(st["chirp_recv_drop"], 1)
        self.assertAlmostEqual(st["last_recv_age_s"], 3.5, places=3)
        self.assertAlmostEqual(st["chirp_last_recv_age_s"], 2.5, places=3)
        self.assertEqual(len(table), 1)
        self.assertEqual(cache.peers(), [NODE_B])

    def test_parse_drop_counts_malformed_datagram(self):
        # Wait until GossipService.run() has bound its UDP socket and entered
        # the receive loop before firing one-shot UDP datagrams; otherwise
        # under shard CPU contention sendto() can race ahead of bind() and
        # the kernel silently drops the datagrams. Retry on ephemeral port
        # TOCTOU collision if run() exits early on bind OSError.
        svc = None
        t = None
        for _ in range(3):
            clock = FakeClock()
            candidate, _, _ = self._service(clock)
            candidate._port = _free_udp_port()
            thread = threading.Thread(target=candidate.run, daemon=True)
            thread.start()
            _wait_for(
                lambda: candidate.stats()["sent_ok"] >= 1 or not thread.is_alive(),
                timeout=5.0,
            )
            if candidate.stats()["sent_ok"] >= 1 and thread.is_alive():
                svc = candidate
                t = thread
                break
            candidate.stop()
            thread.join(timeout=3.0)
        self.assertIsNotNone(svc, "GossipService failed to bind a free UDP port")
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
                sender.sendto(b"not-json{{{", ("127.0.0.1", svc._port))
                sender.sendto(b'{"v": 1}', ("127.0.0.1", svc._port))
            self.assertTrue(_wait_for(lambda: svc.stats()["parse_drop"] >= 2))
            self.assertEqual(svc.stats()["parse_drop"], 2)
        finally:
            svc.stop()
            t.join(timeout=3.0)


class SnapshotUnitTests(unittest.TestCase):
    def test_snapshot_off_reports_none_counters_not_zeros(self):
        with tempfile.TemporaryDirectory() as td:
            console = _load_console(Path(td))
            snap = console.chirp_state_snapshot(
                table=None, cache=None, service=None,
                self_id=NODE_A, hostname="node-a",
                now_wall_s=1000.0, now_mono_ms=10_000,
                keyring_fn=lambda: {},
            )
            self.assertEqual(snap["service"]["status"], "off")
            self.assertFalse(snap["service"]["running"])
            self.assertIsNone(snap["service"]["key_epoch"])
            for k, v in snap["service"]["counters"].items():
                self.assertIsNone(v, "off service must not fabricate 0 for %s" % k)
            self.assertEqual(snap["peer_count"], 0)
            self.assertEqual(snap["peers"], [])
            self.assertIn("boundary", snap)

    def test_snapshot_merges_chirp_and_v1_with_monotonic_ages(self):
        with tempfile.TemporaryDirectory() as td:
            console = _load_console(Path(td))
            clock = FakeClock()
            table = gossip.PeerTable(NODE_A, now_fn=clock.now, mono_fn=clock.monotonic)
            cache = cd.ChirpCache(NODE_A, now_fn=clock.now, mono_fn=clock.monotonic)
            svc = gossip.GossipService(
                table=table,
                keyring_fn=lambda: dict(RING),
                self_id=NODE_A,
                hostname_fn=lambda: "node-a",
                metrics_fn=lambda: dict(METRICS),
                version_fn=lambda: "3.32",
                port=0,
                target_fn=lambda: ("127.0.0.1", 9),
                now_fn=clock.now,
                mono_fn=clock.monotonic,
                chirp_cache=cache,
                chirp_sample_fn=lambda: dict(SAMPLE),
            )
            # NODE_B heard on both v1 and chirp v2.
            svc._record_datagram(_make_v1(NODE_B, clock, seq=7, hostname="freetalon-9c00"))
            clock.advance(1.0)
            svc._record_datagram(_make_chirp(NODE_B, clock, seq=11))
            # NODE_C heard only second-hand via NODE_B's digest (no direct packet).
            clock.advance(1.0)
            svc._record_datagram(
                _make_v1(NODE_B, clock, seq=8, hostname="freetalon-9c00",
                         digest={NODE_C[:8]: 3.0})
            )
            # Pretend we also sent recently so status is "ok".
            svc._sent_ok = 4
            svc._last_send_ok_mono = clock.monotonic() - 1.0
            svc._chirp_sent_ok = 9
            svc._chirp_last_send_ok_mono = clock.monotonic() - 0.5
            # Advance local monotonic clock (and drift wall clock wildly to prove
            # ages never consult wall clock).
            clock.mono += 2.0
            clock.wall += 600.0

            snap = console.chirp_state_snapshot(
                table=table, cache=cache, service=svc,
                self_id=NODE_A, hostname="node-a",
                now_wall_s=clock.now(), now_mono_ms=int(clock.monotonic() * 1000),
                keyring_fn=lambda: dict(RING),
            )
            self.assertEqual(snap["service"]["status"], "ok")
            self.assertEqual(snap["service"]["key_epoch"], 2)
            self.assertEqual(snap["service"]["counters"]["v1_recv_ok"], 2)
            self.assertEqual(snap["service"]["counters"]["chirp_recv_ok"], 1)
            self.assertEqual(snap["peer_count"], 2)

            by_prefix = {p["id_prefix"]: p for p in snap["peers"]}
            b = by_prefix[NODE_B[:8]]
            self.assertEqual(b["machine_id"], NODE_B)
            self.assertEqual(b["hostname"], "freetalon-9c00")
            self.assertFalse(b["second_hand"])
            self.assertAlmostEqual(b["last_seen_age_s"], 3.0, places=2)
            self.assertEqual(b["stage"], "fresh")
            self.assertEqual(b["sources"]["chirp"]["cached_packets"], 1)
            self.assertEqual(b["sources"]["chirp"]["last_seq"], 11)
            self.assertEqual(b["sources"]["v1"]["seq"], 8)

            c = by_prefix[NODE_C[:8]]
            self.assertIsNone(c["machine_id"])
            self.assertTrue(c["second_hand"])
            self.assertIsNone(c["sources"]["chirp"])
            self.assertAlmostEqual(c["last_seen_age_s"], 5.0, places=2)

            # Never lists self.
            self.assertNotIn(NODE_A[:8], by_prefix)

    def test_snapshot_distinguishes_mute_failing_quiet(self):
        with tempfile.TemporaryDirectory() as td:
            console = _load_console(Path(td))
            clock = FakeClock()
            table = gossip.PeerTable(NODE_A, now_fn=clock.now, mono_fn=clock.monotonic)
            cache = cd.ChirpCache(NODE_A, now_fn=clock.now, mono_fn=clock.monotonic)
            svc = gossip.GossipService(
                table=table,
                keyring_fn=lambda: {},
                self_id=NODE_A,
                hostname_fn=lambda: "node-a",
                metrics_fn=lambda: dict(METRICS),
                version_fn=lambda: "3.32",
                port=0,
                target_fn=lambda: ("127.0.0.1", 9),
                now_fn=clock.now,
                mono_fn=clock.monotonic,
                chirp_cache=cache,
                chirp_sample_fn=lambda: dict(SAMPLE),
            )
            # Keyless -> mute.
            svc._mute_reason = "no-key"
            snap = console.chirp_state_snapshot(
                table=table, cache=cache, service=svc,
                self_id=NODE_A, hostname="node-a",
                now_wall_s=clock.now(), now_mono_ms=int(clock.monotonic() * 1000),
                keyring_fn=lambda: {},
            )
            self.assertEqual(snap["service"]["status"], "mute")
            self.assertEqual(snap["service"]["mute"], "no-key")
            # Cleared mute, no error, no send yet -> quiet.
            svc._mute_reason = None
            snap = console.chirp_state_snapshot(
                table=table, cache=cache, service=svc,
                self_id=NODE_A, hostname="node-a",
                now_wall_s=clock.now(), now_mono_ms=int(clock.monotonic() * 1000),
                keyring_fn=lambda: dict(RING),
            )
            self.assertEqual(snap["service"]["status"], "quiet")
            # Send error -> failing.
            svc._chirp_last_error = "chirp send: Network is unreachable"
            snap = console.chirp_state_snapshot(
                table=table, cache=cache, service=svc,
                self_id=NODE_A, hostname="node-a",
                now_wall_s=clock.now(), now_mono_ms=int(clock.monotonic() * 1000),
                keyring_fn=lambda: dict(RING),
            )
            self.assertEqual(snap["service"]["status"], "failing")


class SocketAndCliTests(unittest.TestCase):
    def test_socket_serves_live_peer_table_0600_and_cleans_up(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            console = _load_console(tmp)
            sock_path = str(tmp / "var" / "chirp.sock")
            port_a = _free_udp_port()
            port_b = _free_udp_port()
            while port_b == port_a:
                port_b = _free_udp_port()

            table_a = gossip.PeerTable(NODE_A)
            cache_a = cd.ChirpCache(NODE_A)
            svc_a = gossip.GossipService(
                table=table_a,
                keyring_fn=lambda: dict(RING),
                self_id=NODE_A,
                hostname_fn=lambda: "node-a",
                metrics_fn=lambda: dict(METRICS),
                version_fn=lambda: "3.32",
                port=port_a,
                interval_s=0.2,
                target_fn=lambda: [("127.0.0.1", port_b)],
                chirp_cache=cache_a,
                chirp_sample_fn=lambda: dict(SAMPLE),
                chirp_interval_s=0.1,
                chirp_cadence_ms=100,
            )
            table_b = gossip.PeerTable(NODE_B)
            cache_b = cd.ChirpCache(NODE_B)
            svc_b = gossip.GossipService(
                table=table_b,
                keyring_fn=lambda: dict(RING),
                self_id=NODE_B,
                hostname_fn=lambda: "freetalon-9c2c",
                metrics_fn=lambda: dict(METRICS),
                version_fn=lambda: "3.32",
                port=port_b,
                interval_s=0.2,
                target_fn=lambda: [("127.0.0.1", port_a)],
                chirp_cache=cache_b,
                chirp_sample_fn=lambda: dict(SAMPLE),
                chirp_interval_s=0.1,
                chirp_cadence_ms=100,
            )

            stop = threading.Event()
            snap_fn = lambda: console.chirp_state_snapshot(
                table=table_a, cache=cache_a, service=svc_a,
                self_id=NODE_A, hostname="node-a",
                keyring_fn=lambda: dict(RING),
            )
            t_a = threading.Thread(target=svc_a.run, daemon=True)
            t_b = threading.Thread(target=svc_b.run, daemon=True)
            t_s = threading.Thread(
                target=console.serve_chirp_socket,
                kwargs={"path": sock_path, "stop_event": stop, "snapshot_fn": snap_fn},
                daemon=True,
            )
            t_a.start()
            t_b.start()
            t_s.start()
            try:
                self.assertTrue(_wait_for(lambda: os.path.exists(sock_path)))
                mode = stat.S_IMODE(os.lstat(sock_path).st_mode)
                self.assertEqual(mode, 0o600)

                def _has_live_chirp_peer() -> bool:
                    s = console.query_chirp_socket(sock_path)
                    return (
                        s.get("peer_count", 0) >= 1
                        and (s.get("service", {}).get("counters", {}).get("chirp_recv_ok") or 0) > 0
                    )

                self.assertTrue(_wait_for(_has_live_chirp_peer))
                snap = console.query_chirp_socket(sock_path)
                self.assertEqual(snap["service"]["status"], "ok")
                self.assertGreater(snap["service"]["counters"]["chirp_recv_ok"], 0)
                peer = snap["peers"][0]
                self.assertEqual(peer["machine_id"], NODE_B)
                self.assertIsNotNone(peer["last_seen_age_s"])
                self.assertEqual(peer["stage"], "fresh")

                # CLI --chirp-peers reads the same live socket.
                env = dict(os.environ)
                env.update({
                    "FREETALON_ETC": str(tmp / "etc"),
                    "FREETALON_VAR": str(tmp / "var"),
                    "FREETALON_CHIRP_SOCKET": sock_path,
                })
                proc = subprocess.run(
                    [sys.executable, str(CONSOLE_PATH), "--chirp-peers"],
                    capture_output=True, text=True, env=env, timeout=5,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                cli_snap = json.loads(proc.stdout)
                self.assertEqual(cli_snap["peers"][0]["machine_id"], NODE_B)

                # Stop B -> drain any in-flight UDP packets already queued in
                # A's kernel receive buffer before taking age1 so a late
                # recvfrom() cannot reset last_seen_age_s during the sleep.
                svc_b.stop()
                t_b.join(timeout=3.0)
                self.assertFalse(t_b.is_alive())
                self.assertTrue(_wait_recv_quiescent(svc_a, quiet_s=0.30, timeout=3.0))
                age1 = console.query_chirp_socket(sock_path)["peers"][0]["last_seen_age_s"]
                time.sleep(0.35)
                age2 = console.query_chirp_socket(sock_path)["peers"][0]["last_seen_age_s"]
                self.assertGreater(age2, age1 + 0.15)
            finally:
                stop.set()
                svc_a.stop()
                svc_b.stop()
                t_s.join(timeout=3.0)
                t_a.join(timeout=3.0)
                t_b.join(timeout=3.0)
            self.assertFalse(os.path.exists(sock_path))

    def test_socket_refuses_to_unlink_regular_file(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            console = _load_console(tmp)
            target = tmp / "var" / "not-a-socket"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("keep me", encoding="utf-8")
            stop = threading.Event()
            # Must return safely without removing the regular file.
            console.serve_chirp_socket(
                path=str(target), stop_event=stop, snapshot_fn=lambda: {})
            self.assertTrue(target.exists())
            self.assertEqual(target.read_text(encoding="utf-8"), "keep me")

    def test_cli_chirp_peers_fails_nonzero_when_socket_missing(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            env = dict(os.environ)
            env.update({
                "FREETALON_ETC": str(tmp / "etc"),
                "FREETALON_VAR": str(tmp / "var"),
                "FREETALON_CHIRP_SOCKET": str(tmp / "var" / "absent.sock"),
            })
            proc = subprocess.run(
                [sys.executable, str(CONSOLE_PATH), "--chirp-peers"],
                capture_output=True, text=True, env=env, timeout=5,
            )
            self.assertEqual(proc.returncode, 1)
            self.assertEqual(proc.stdout.strip(), "")
            self.assertNotIn("unrecognized arguments", proc.stderr)
            self.assertIn("chirp", proc.stderr.lower())

    def test_console_process_starts_socket_and_reports_mute_without_key(self):
        import signal
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            (tmp / "etc").mkdir(parents=True, exist_ok=True)
            (tmp / "var").mkdir(parents=True, exist_ok=True)
            sock_path = str(tmp / "var" / "chirp.sock")
            env = dict(os.environ)
            env.update({
                "TERM": "linux",
                "FREETALON_ETC": str(tmp / "etc"),
                "FREETALON_VAR": str(tmp / "var"),
                "FREETALON_UPDATER": "0",
                "FREETALON_BEACON": "0",
                "FREETALON_GOSSIP": "1",
                "FREETALON_GOSSIP_PORT": str(_free_udp_port()),
                "FREETALON_CHIRP_SOCKET": sock_path,
            })
            proc = subprocess.Popen(
                [sys.executable, str(CONSOLE_PATH)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, env=env,
            )
            try:
                self.assertTrue(_wait_for(lambda: os.path.exists(sock_path), timeout=5.0))
                cli_env = dict(env)
                def _got_mute():
                    res = subprocess.run(
                        [sys.executable, str(CONSOLE_PATH), "--chirp-peers"],
                        capture_output=True, text=True, env=cli_env, timeout=5,
                    )
                    if res.returncode != 0:
                        return False
                    data = json.loads(res.stdout)
                    return data.get("service", {}).get("status") == "mute"
                self.assertTrue(_wait_for(_got_mute, timeout=5.0))
                res = subprocess.run(
                    [sys.executable, str(CONSOLE_PATH), "--chirp-peers"],
                    capture_output=True, text=True, env=cli_env, timeout=5,
                )
                self.assertEqual(res.returncode, 0, res.stderr)
                snap = json.loads(res.stdout)
                self.assertEqual(snap["service"]["status"], "mute")
                self.assertEqual(snap["service"]["mute"], "no-key")
                self.assertEqual(snap["peer_count"], 0)
                self.assertEqual(snap["peers"], [])
                proc.send_signal(signal.SIGTERM)
                self.assertEqual(proc.wait(timeout=10), 0)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
                if proc.stdin is not None:
                    proc.stdin.close()
                if proc.stdout is not None:
                    proc.stdout.close()


if __name__ == "__main__":
    unittest.main()