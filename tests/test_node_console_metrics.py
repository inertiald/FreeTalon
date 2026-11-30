"""Node console metrics tests (console 3.4).

The console is a standalone script, not a package module: it is
loaded here by path with its sandbox env pointed at a temp tree —
the same trick the bundle publisher's --version probe uses — so the
import touches no real node state. Covered: the metrics sample's
contract shape, the network-rate state machine (first sample has no
honest rate; a counter reset has none either), and the fleet report
payload carrying the sample.
"""

from __future__ import annotations

import importlib.util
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
        self.assertEqual(self.console.CONSOLE_VERSION, "3.4")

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
        self.assertEqual(payload["console_version"], "3.4")
        self.assertEqual(set(payload["metrics"]), METRIC_KEYS)


if __name__ == "__main__":
    unittest.main()
