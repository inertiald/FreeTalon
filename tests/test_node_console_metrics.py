"""Node console metrics tests (console 3.7).

The console is a standalone script, not a package module: it is
loaded here by path with its sandbox env pointed at a temp tree —
the same trick the bundle publisher's --version probe uses — so the
import touches no real node state. Covered: the metrics sample's
contract shape, the network-rate state machine (first sample has no
honest rate; a counter reset has none either), and the fleet report
payload carrying the sample.
"""

from __future__ import annotations

import collections
import importlib.util
import io
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

CONSOLE_PATH = (
    Path(__file__).resolve().parents[1]
    / "freetalon" / "pairing" / "node_console.py"
)
MACHINE = "380ba450743e4e1eab75b10c222f892d"
METRIC_KEYS = {
    "ts", "cpu_load", "ram_pct", "disk_pct", "net_bps", "temp_c", "uptime_s",
}


def _load_console(tmp: Path):
    spec = importlib.util.spec_from_file_location(
        "node_console_under_test", CONSOLE_PATH
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class NodeConsoleMetricsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        tmp = Path(self._tmp.name)
        # The env must stay patched for the whole test, not just the
        # import: the console reads FREETALON_MACHINE_ID at call time.
        env = {
            "FREETALON_VAR": str(tmp / "var"),
            "FREETALON_ETC": str(tmp / "etc"),
            "FREETALON_APPLY": "0",
            "FREETALON_MACHINE_ID": MACHINE,
        }
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.console = _load_console(tmp)

    def test_console_version_is_3_4(self) -> None:
        self.assertEqual(self.console.CONSOLE_VERSION, "3.21")

    def test_metrics_sample_shape(self) -> None:
        sample = self.console._metrics_sample()
        self.assertEqual(set(sample), METRIC_KEYS)
        self.assertIsInstance(sample["ts"], str)
        # Any Linux host can answer these four.
        for key in ("cpu_load", "ram_pct", "disk_pct", "uptime_s"):
            self.assertIsInstance(sample[key], (int, float), key)
        self.assertGreaterEqual(sample["ram_pct"], 0)
        self.assertLessEqual(sample["ram_pct"], 100)
        self.assertGreaterEqual(sample["disk_pct"], 0)
        self.assertLessEqual(sample["disk_pct"], 100)
        self.assertGreater(sample["uptime_s"], 0)
        # Nullable fields are numbers or None, never strings.
        for key in ("net_bps", "temp_c"):
            self.assertTrue(
                sample[key] is None or isinstance(sample[key], (int, float)),
                key,
            )

    def test_net_bps_first_sample_then_rate_then_reset(self) -> None:
        console = self.console
        console._LAST_NET_SAMPLE.update({"at": None, "rx": 0, "tx": 0})
        self.assertIsNone(console._net_bps())
        rx, tx = console._net_bytes()
        console._LAST_NET_SAMPLE.update(
            {"at": time.monotonic() - 10.0, "rx": rx - 1000, "tx": tx - 500}
        )
        rate = console._net_bps()
        self.assertIsInstance(rate, float)
        self.assertGreaterEqual(rate, 100.0)  # ~150 B/s from the seeded delta
        # A counter reset (seeded predecessor above the live counters)
        # has no honest rate.
        console._LAST_NET_SAMPLE.update(
            {"at": time.monotonic() - 10.0, "rx": rx + 10 ** 12, "tx": tx}
        )
        self.assertIsNone(console._net_bps())

    def test_report_payload_carries_metrics(self) -> None:
        captured = {}

        def fake_http_json(url, payload=None, timeout=5):
            captured["url"] = url
            captured["payload"] = payload
            return 200, {}

        with mock.patch.object(self.console, "_http_json", fake_http_json):
            self.assertTrue(self.console.report_update_state())
        self.assertTrue(captured["url"].endswith("/fleet/report"))
        payload = captured["payload"]
        self.assertEqual(payload["machine_id"], MACHINE)
        self.assertEqual(payload["console_version"], "3.21")
        self.assertEqual(set(payload["metrics"]), METRIC_KEYS)
        # Every report also carries the hardware inventory (BACKLOG
        # #120); on any Linux host the shape holds even when the
        # enumeration itself is empty.
        self.assertEqual(set(payload["hardware"]), {"pci", "gpus"})
        for gpu in payload["hardware"]["gpus"]:
            self.assertIn(gpu, payload["hardware"]["pci"])
            self.assertTrue(gpu["class"].startswith("0x03"))

    # -- sampler truth (2026-12-21): the dashboard fields must be
    # measurements, not artifacts of the parser. --

    NET_DEV_FIXTURE = (
        "Inter-|   Receive                                                |  Transmit\n"
        " face |bytes    packets errs drop fifo frame compressed multicast|bytes    packets errs drop fifo colls carrier compressed\n"
        "    lo: 1000    10    0    0    0     0          0         0     1000      10    0    0    0     0       0          0\n"
        "  eth0: 5000    50    0    0    0     0          0         0     3000      30    0    0    0     0       0          0\n"
        "  eth1: 2000    20    0    0    0     0          0         0      500       5    0    0    0     0       0          0\n"
    )

    @staticmethod
    def _fake_open(mapping):
        real_open = open

        def fake(path, *args, **kwargs):
            if path in mapping:
                return io.StringIO(mapping[path])
            return real_open(path, *args, **kwargs)

        return fake

    def test_net_bytes_skips_headers_and_loopback(self) -> None:
        # Regression: the header lines carry no colon; the old parse
        # raised IndexError on the first one and returned (0, 0).
        with mock.patch(
            "builtins.open",
            self._fake_open({"/proc/net/dev": self.NET_DEV_FIXTURE}),
        ):
            self.assertEqual(self.console._net_bytes(), (7000, 3500))

    def test_net_bps_rate_from_fixture_counters(self) -> None:
        console = self.console
        with mock.patch(
            "builtins.open",
            self._fake_open({"/proc/net/dev": self.NET_DEV_FIXTURE}),
        ):
            console._LAST_NET_SAMPLE.update(
                {"at": time.monotonic() - 10.0, "rx": 6000, "tx": 3000}
            )
            rate = console._net_bps()
        self.assertIsInstance(rate, float)
        self.assertAlmostEqual(rate, 150.0, places=5)  # (1000+500)/10s

    def _thermal_fixture(self, zones):
        paths, mapping = [], {}
        for name, (ztype, milli) in zones.items():
            base = "/sys/class/thermal/%s" % name
            paths.append(base + "/temp")
            mapping[base + "/temp"] = milli
            mapping[base + "/type"] = ztype
        return paths, mapping

    def test_temp_prefers_cpu_package_over_acpitz(self) -> None:
        paths, mapping = self._thermal_fixture({
            "thermal_zone0": ("acpitz", "27800"),
            "thermal_zone1": ("x86_pkg_temp", "41000"),
        })
        with mock.patch.object(self.console.glob, "glob", lambda pat: paths), \
                mock.patch("builtins.open", self._fake_open(mapping)):
            self.assertEqual(self.console._temp_c(), 41.0)
            self.assertEqual(self.console._temp(), "41 C")

    def test_temp_acpitz_only_is_no_sensor(self) -> None:
        # acpitz sits at 27.8 C regardless of load on the fleet
        # hardware; alone it is not a measurement. None -> gap.
        paths, mapping = self._thermal_fixture({
            "thermal_zone0": ("acpitz", "27800"),
        })
        with mock.patch.object(self.console.glob, "glob", lambda pat: paths), \
                mock.patch("builtins.open", self._fake_open(mapping)):
            self.assertIsNone(self.console._temp_c())
            self.assertEqual(self.console._temp(), "no sensor")

    def test_temp_uses_other_real_zone_when_no_preferred(self) -> None:
        paths, mapping = self._thermal_fixture({
            "thermal_zone0": ("acpitz", "27800"),
            "thermal_zone1": ("pch_cannonlake", "43000"),
        })
        with mock.patch.object(self.console.glob, "glob", lambda pat: paths), \
                mock.patch("builtins.open", self._fake_open(mapping)):
            self.assertEqual(self.console._temp_c(), 43.0)

    def test_disk_pct_df_semantics(self) -> None:
        fake = collections.namedtuple(
            "statvfs_result", "f_blocks f_bfree f_bavail f_frsize"
        )(1000, 100, 800, 4096)
        with mock.patch.object(self.console.os, "statvfs", lambda path: fake):
            # used = 1000-100 = 900; 900/(900+800) = 52.9 (df-style),
            # where shutil's used/total would have said 90.0.
            self.assertEqual(self.console._disk_pct(), 52.9)


def _write_pci_device(root: Path, address: str, vendor: str,
                      device: str, klass: str) -> None:
    dev = root / address
    dev.mkdir(parents=True)
    (dev / "vendor").write_text(vendor + "\n")
    (dev / "device").write_text(device + "\n")
    (dev / "class").write_text(klass + "\n")


class NodeConsoleHardwareTests(unittest.TestCase):
    """PCI enumeration + GPU classification against a fixture sysfs
    tree (BACKLOG #120): the two-GPU node from the field -- an NVIDIA
    card and an AMD card in one box -- is the canonical case."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        tmp = Path(self._tmp.name)
        env = {
            "FREETALON_VAR": str(tmp / "var"),
            "FREETALON_ETC": str(tmp / "etc"),
            "FREETALON_APPLY": "0",
            "FREETALON_MACHINE_ID": MACHINE,
        }
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.console = _load_console(tmp)
        self.pci_root = tmp / "pci"
        self.pci_root.mkdir()
        _write_pci_device(self.pci_root, "0000:00:00.0",
                          "0x8086", "0x9a14", "0x060000")   # host bridge
        _write_pci_device(self.pci_root, "0000:01:00.0",
                          "0x10de", "0x1b38", "0x030000")   # NVIDIA GPU
        _write_pci_device(self.pci_root, "0000:02:00.0",
                          "0x1002", "0x6939", "0x030200")   # AMD GPU (3D class)

    def test_enumeration_reads_every_device_sorted(self) -> None:
        devices = self.console._pci_devices(str(self.pci_root))
        self.assertEqual(
            [d["address"] for d in devices],
            ["0000:00:00.0", "0000:01:00.0", "0000:02:00.0"],
        )
        self.assertEqual(
            devices[1],
            {"address": "0000:01:00.0", "vendor": "0x10de",
             "device": "0x1b38", "class": "0x030000"},
        )

    def test_inventory_breaks_out_both_gpus(self) -> None:
        inventory = self.console._hardware_inventory(str(self.pci_root))
        self.assertEqual(len(inventory["pci"]), 3)
        self.assertEqual(
            [g["vendor"] for g in inventory["gpus"]], ["0x10de", "0x1002"]
        )

    def test_unreadable_and_malformed_devices_are_skipped(self) -> None:
        broken = self.pci_root / "0000:03:00.0"
        broken.mkdir()
        (broken / "vendor").write_text("0x8086\n")  # no device/class files
        bogus = self.pci_root / "0000:04:00.0"
        bogus.mkdir()
        (bogus / "vendor").write_text("banana\n")
        (bogus / "device").write_text("0x1234\n")
        (bogus / "class").write_text("0x060000\n")
        devices = self.console._pci_devices(str(self.pci_root))
        self.assertEqual(len(devices), 3)

    def test_missing_sysfs_root_is_an_empty_inventory(self) -> None:
        missing = str(Path(self._tmp.name) / "no-such-dir")
        self.assertEqual(self.console._pci_devices(missing), [])
        self.assertEqual(
            self.console._hardware_inventory(missing), {"pci": [], "gpus": []}
        )

    def test_report_payload_carries_fixture_inventory(self) -> None:
        captured = {}

        def fake_http_json(url, payload=None, timeout=5):
            captured["payload"] = payload
            return 200, {}

        with mock.patch.object(
            self.console, "_PCI_SYSFS_ROOT", str(self.pci_root)
        ), mock.patch.object(self.console, "_http_json", fake_http_json):
            self.assertTrue(self.console.report_update_state())
        hardware = captured["payload"]["hardware"]
        self.assertEqual(
            [g["vendor"] for g in hardware["gpus"]], ["0x10de", "0x1002"]
        )


if __name__ == "__main__":
    unittest.main()
