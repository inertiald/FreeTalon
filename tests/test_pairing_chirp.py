"""Chirp v2 tests (design 2026-12-30 §3, slice 1).

Covered: the t="c" codec round-trip at the 1,024 B bound, the
worst-case synthetic node (4 ifaces, 2 GPUs, 13-digit counters)
fitting with the digest shed, over-bound shedding order (dg first,
then svc, never truncation — refusal when even the bare packet
cannot fit), the v1 512 B bound surviving beside the v2 bound, and
the sender sampler's counter parsers, iface role classification
and GPU probe against fixture trees.
"""

from __future__ import annotations

import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from freetalon.pairing import gossip

NODE_A = "aa" * 16
KEY1 = bytes(range(32))
RING1 = {1: KEY1}
BIG = 9_999_999_999_999  # 13-digit cumulative counter

CONSOLE_PATH = (
    Path(__file__).resolve().parents[1]
    / "freetalon" / "pairing" / "node_console.py"
)


def _load_console():
    spec = importlib.util.spec_from_file_location(
        "node_console_chirp_test", CONSOLE_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def worst_sample() -> dict:
    return {
        "up": 999_999, "nc": 64, "ram": 131_072, "ld": 12.34,
        "cj": [BIG, BIG], "mp": 43.2, "tmp": 71.5,
        "dsk": [BIG, BIG], "dio": [BIG, BIG],
        "if": [[0, BIG, BIG, 1000], [1, BIG, BIG, 100000],
               [1, BIG, BIG, 100000], [2, BIG, BIG, 1000]],
        "gpu": [[100, 99999, 99999, 99, 9999, 9999],
                [88, 88888, 88888, 88, 888, 888]],
    }


def build(sample, digest=None, svc=None, seq=7):
    return gossip.build_chirp_packet(
        machine_id=NODE_A, seq=seq, wall_ms=1_767_000_000_123,
        mono_ms=123_456_789, sample=sample, console_version="3.27",
        digest=digest or {}, svc=svc, key=KEY1, epoch=1)


class ChirpCodecTests(unittest.TestCase):
    def test_round_trip(self) -> None:
        packet = build(worst_sample(), svc=[123, 456])
        self.assertIsNotNone(packet)
        data = gossip.packet_to_bytes(packet)
        self.assertLessEqual(len(data), gossip.MAX_CHIRP_BYTES)
        parsed = gossip.parse_packet(data)
        self.assertEqual(parsed, packet)
        self.assertTrue(gossip.verify_packet(parsed, RING1))
        self.assertEqual(parsed["v"], 2)
        self.assertEqual(parsed["t"], "c")
        self.assertEqual(parsed["ts"], 1_767_000_000_123)
        self.assertEqual(parsed["mo"], 123_456_789)
        self.assertEqual(parsed["cad"], 2000)
        self.assertEqual(parsed["if"][0], [0, BIG, BIG, 1000])
        self.assertEqual(parsed["gpu"][1][0], 88)
        self.assertEqual(parsed["svc"], [123, 456])
        self.assertNotIn("hn", parsed)  # §3.4: no hostname in v2
        self.assertNotIn("m", parsed)   # §3.4: no sender rates

    def test_worst_case_fits_with_digest_shed(self) -> None:
        digest = {"%08x" % i: float(i) for i in range(64)}
        packet = build(worst_sample(), digest=digest)
        self.assertIsNotNone(packet)
        data = gossip.packet_to_bytes(packet)
        self.assertLessEqual(len(data), gossip.MAX_CHIRP_BYTES)
        # The digest was offered 64 entries; the bound shed it.
        self.assertLess(len(packet["dg"]), 64)
        self.assertTrue(gossip.verify_packet(packet, RING1))

    def test_over_bound_drops_dg_then_svc_never_truncates(self) -> None:
        sample = worst_sample()
        sample["if"] = [[1, BIG, BIG, 100000]] * 15  # beyond sampler cap
        sample["gpu"] = sample["gpu"] + [[77, 77777, 77777, 77, 777, 777]]
        packet = build(sample, digest={"deadbeef": 1.0}, svc=[1, 2])
        self.assertIsNotNone(packet)
        self.assertNotIn("svc", packet)       # svc dropped after dg
        self.assertEqual(packet["dg"], {})    # dg shed to zero first
        data = gossip.packet_to_bytes(packet)
        self.assertLessEqual(len(data), gossip.MAX_CHIRP_BYTES)
        self.assertEqual(json.loads(data), packet)  # whole, parseable
        self.assertTrue(gossip.verify_packet(packet, RING1))

    def test_unfittable_packet_is_refused_not_truncated(self) -> None:
        sample = worst_sample()
        sample["if"] = [[1, BIG, BIG, 100000]] * 40
        self.assertIsNone(build(sample, svc=[1, 2]))

    def test_v1_bound_kept_beside_v2(self) -> None:
        v1 = gossip.build_state_packet(
            machine_id=NODE_A, hostname="x", seq=1, wall_ts=1_700_000_000,
            metrics=None, console_version="3.27", digest={}, key=KEY1,
            epoch=1)
        data = gossip.packet_to_bytes(v1)
        self.assertLessEqual(len(data), gossip.MAX_PACKET_BYTES)
        self.assertEqual(gossip.parse_packet(data), v1)
        # A non-chirp datagram over the v1 bound is still dropped,
        # even though it is under the v2 bound.
        big = dict(v1)
        big["pad"] = "x" * 600
        big["sig"] = gossip._signature(big, KEY1)
        blob = gossip.packet_to_bytes(big)
        self.assertGreater(len(blob), gossip.MAX_PACKET_BYTES)
        self.assertLessEqual(len(blob), gossip.MAX_CHIRP_BYTES)
        self.assertIsNone(gossip.parse_packet(blob))
        # And anything over the v2 bound is dropped unread.
        self.assertIsNone(gossip.parse_packet(b"x" * 2048))

    def test_tampered_chirp_fails_verify(self) -> None:
        packet = build(worst_sample())
        packet["ld"] = 0.01
        self.assertFalse(gossip.verify_packet(packet, RING1))


class ChirpSamplerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.console = _load_console()

    def _write(self, tmp: str, name: str, text: str) -> str:
        path = os.path.join(tmp, name)
        with open(path, "w") as fh:
            fh.write(text)
        return path

    def test_net_counters_parse(self) -> None:
        text = (
            "Inter-|   Receive                                                |  Transmit\n"
            " face |bytes    packets errs drop fifo frame compressed multicast|bytes    packets errs drop fifo colls carrier compressed\n"
            "    lo: 100 1 0 0 0 0 0 0 100 1 0 0 0 0 0 0\n"
            "  eth0: 12345 10 0 0 0 0 0 0 6789 10 0 0 0 0 0 0\n"
            "  bad line without colon or numbers\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            out = self.console._chirp_net_counters(
                self._write(tmp, "dev", text))
        self.assertEqual(out, {"eth0": (12345, 6789)})

    def test_disk_counters_whole_disks_only(self) -> None:
        text = (
            "   8       0 sda 1 0 100 0 1 0 200 0 0 0 0\n"
            "   8       1 sda1 9 9 900 9 9 9 900 9 0 0 0\n"
            " 259       0 nvme0n1 1 0 300 0 1 0 400 0 0 0 0\n"
            " 259       1 nvme0n1p1 9 9 900 9 9 9 900 9 0 0 0\n"
            "   7       0 loop0 9 9 900 9 9 9 900 9 0 0 0\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            out = self.console._chirp_disk_counters(
                self._write(tmp, "diskstats", text))
        self.assertEqual(out, ((100 + 300) * 512, (200 + 400) * 512))

    def test_cpu_jiffies_and_mem(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stat = self._write(tmp, "stat",
                               "cpu  100 0 100 800 50 0 0 0 0 0\n")
            self.assertEqual(self.console._chirp_cpu_jiffies(stat),
                             (200, 1050))
            mem = self._write(tmp, "meminfo",
                              "MemTotal:       16384000 kB\n"
                              "MemAvailable:    8192000 kB\n")
            self.assertEqual(self.console._chirp_mem(mem), (16000, 50.0))

    def _iface_tree(self, tmp: str) -> str:
        root = os.path.join(tmp, "net")
        specs = {
            # name: (device?, lower?, carrier, speed, flags)
            "fleet50": (False, True, "1", "1000", "0x1003"),
            "enp4s0f0np0": (True, False, "1", "100000", "0x1013"),  # P2P
            "enp6s0": (True, False, "1", "1000", "0x1003"),
            "docker0": (False, False, "1", "10000", "0x1003"),
            "br-abc": (False, True, "1", "10000", "0x1003"),  # bridge
            "enp9s0": (True, False, "0", "1000", "0x1002"),  # no carrier
        }
        for name, (dev, lower, carrier, speed, flags) in specs.items():
            base = os.path.join(root, name)
            os.makedirs(base)
            if dev:
                os.makedirs(os.path.join(base, "device"))
            if lower:
                os.makedirs(os.path.join(base, "lower_enx0"))
            if name.startswith("br-"):
                os.makedirs(os.path.join(base, "bridge"))
            for fname, value in (("carrier", carrier), ("speed", speed),
                                 ("flags", flags)):
                with open(os.path.join(base, fname), "w") as fh:
                    fh.write(value + "\n")
        return root

    def test_iface_roles_and_cap(self) -> None:
        addrs = {"fleet50": "10.50.0.7", "enp4s0f0np0": "10.99.0.14",
                 "enp6s0": "192.168.1.20", "docker0": "172.17.0.1",
                 "br-abc": "172.18.0.1", "enp9s0": "10.50.0.9"}
        counters = {name: (1000, 2000) for name in addrs}
        with tempfile.TemporaryDirectory() as tmp:
            root = self._iface_tree(tmp)
            entries = self.console._chirp_iface_entries(
                counters, root=root, addr_fn=addrs.get,
                fleet_ip="10.50.0.1")
        # fleet (0) first, fabric (1) second, mgmt (2) third; the
        # virtual docker0 and the carrier-down enp9s0 never ride.
        self.assertEqual(entries, [[0, 1000, 2000, 1000],
                                   [1, 1000, 2000, 100000],
                                   [2, 1000, 2000, 1000]])

    def test_gpu_probe_nvidia(self) -> None:
        class Proc:
            stdout = "42, 12000, 24576, 61, 210.4, 300.00\n" \
                     "7, 100, 8192, 40, N/A, 250.00\n"
        with mock.patch.object(self.console.shutil, "which",
                               return_value="/fake/nvidia-smi"):
            entries = self.console._chirp_gpu_entries(
                runner=lambda *a, **k: Proc())
        self.assertEqual(entries[0], [42, 12000, 24576, 61, 210, 300])
        self.assertEqual(entries[1], [7, 100, 8192, 40, None, 250])

    def test_gpu_probe_absent_is_empty_not_zeroed(self) -> None:
        def boom(*a, **k):
            raise OSError("no driver")
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(self.console.shutil, "which",
                                   return_value=None):
                entries = self.console._chirp_gpu_entries(
                    runner=boom, drm_root=tmp)
        self.assertEqual(entries, [])


if __name__ == "__main__":
    unittest.main()
