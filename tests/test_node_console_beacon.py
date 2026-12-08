"""Node console identity-beacon tests (console 3.13, slice 2).

The console is loaded by path with its sandbox env pointed at a temp
tree, like the other console test modules. Covered: the pure schedule
math (own slot blinks the index, the marker slot is common to every
node, other slots are dark, a slot fires once per cycle), the config
gate (missing/disabled/invalid config keeps the beacon dark), the
interface override, and one full tick firing through a fake ethtool
that records its argv -- the actuator's firing record.
"""

from __future__ import annotations

import importlib.util
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path

CONSOLE_PATH = (
    Path(__file__).resolve().parents[1]
    / "freetalon" / "pairing" / "node_console.py"
)

BASE_CFG = {
    "enabled": True, "index": 4, "fleet_size": 8, "interface": "eth9",
    "cycle_s": 200.0, "slot_s": 20.0, "on_s": 1.0, "gap_s": 1.0,
    "marker_blinks": 3,
}


def _load_console(tmp: Path):
    os.environ["FREETALON_ETC"] = str(tmp / "etc")
    os.environ["FREETALON_VAR"] = str(tmp / "var")
    os.environ["FREETALON_APPLY"] = "0"
    os.environ["FREETALON_MACHINE_ID"] = "f" * 32
    spec = importlib.util.spec_from_file_location(
        "node_console_beacon_test", CONSOLE_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class BeaconCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.mod = _load_console(self.tmp)
        (self.tmp / "etc").mkdir(parents=True, exist_ok=True)
        (self.tmp / "var").mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        self._tmp.cleanup()

    def _write_cfg(self, cfg):
        (self.tmp / "etc" / "beacon.json").write_text(json.dumps(cfg))


class PhaseMathTests(BeaconCase):
    def test_own_slot_blinks_index(self):
        # index 4 -> slot 3 -> [60, 80) of every 200 s cycle
        phase = self.mod.beacon_phase(BASE_CFG, 200 * 10 + 70.0)
        self.assertEqual(phase["kind"], "own")
        self.assertEqual(phase["blinks"], 4)
        self.assertEqual(phase["cycle_id"], 10)

    def test_marker_slot_common_to_all_nodes(self):
        # marker slot = fleet_size (8) -> [160, 180)
        for index in (1, 4, 8):
            cfg = dict(BASE_CFG, index=index)
            phase = self.mod.beacon_phase(cfg, 200 * 3 + 170.0)
            self.assertEqual(phase["kind"], "marker", index)
            self.assertEqual(phase["blinks"], 3, index)

    def test_other_slots_dark_and_sequence_order(self):
        # node 4 is dark in node 1's and node 8's slots
        for t in (0.0, 5.0, 150.0, 199.0):
            phase = self.mod.beacon_phase(BASE_CFG, 200 * 7 + t)
            self.assertIsNone(phase["kind"], t)
        # node 1 fires before node 4 fires before the marker
        n1 = dict(BASE_CFG, index=1)
        self.assertEqual(
            self.mod.beacon_phase(n1, 1.0)["kind"], "own")
        self.assertIsNone(self.mod.beacon_phase(BASE_CFG, 1.0)["kind"])

    def test_tick_fires_once_per_cycle(self):
        calls = []
        orig = self.mod._beacon_blink_once
        self.mod._beacon_blink_once = (
            lambda iface, on_s: calls.append((iface, on_s)) or 0)
        try:
            fired = set()
            cfg = dict(BASE_CFG, on_s=0.01, gap_s=0.01)
            first = self.mod._beacon_tick(cfg, 200 * 5 + 70.0, fired, "eth9")
            again = self.mod._beacon_tick(cfg, 200 * 5 + 71.0, fired, "eth9")
            nxt = self.mod._beacon_tick(cfg, 200 * 6 + 70.0, fired, "eth9")
        finally:
            self.mod._beacon_blink_once = orig
        self.assertEqual(first[0]["kind"], "own")
        self.assertIsNone(again)
        self.assertEqual(nxt[0]["kind"], "own")
        self.assertEqual(len(calls), 8)  # 4 blinks x 2 cycles


class ConfigGateTests(BeaconCase):
    def test_missing_config_is_dark(self):
        self.assertIsNone(self.mod._load_beacon_config())

    def test_disabled_config_is_dark(self):
        self._write_cfg(dict(BASE_CFG, enabled=False))
        self.assertIsNone(self.mod._load_beacon_config())

    def test_valid_config_loads(self):
        self._write_cfg(BASE_CFG)
        cfg = self.mod._load_beacon_config()
        self.assertEqual(cfg["index"], 4)
        self.assertEqual(cfg["fleet_size"], 8)

    def test_invalid_configs_are_dark(self):
        for bad in (dict(BASE_CFG, index=0),
                    dict(BASE_CFG, index=9),
                    dict(BASE_CFG, fleet_size=0),
                    dict(BASE_CFG, slot_s=30.0),   # slots overflow cycle
                    dict(BASE_CFG, on_s=9.0)):     # blinks overflow slot
            self._write_cfg(bad)
            self.assertIsNone(self.mod._load_beacon_config(), bad)

    def test_garbage_config_is_dark(self):
        (self.tmp / "etc" / "beacon.json").write_text("{not json")
        self.assertIsNone(self.mod._load_beacon_config())


class ActuatorTests(BeaconCase):
    def test_iface_override_wins(self):
        self.assertEqual(self.mod._beacon_iface(BASE_CFG), "eth9")

    def test_blink_once_invokes_ethtool_and_logs(self):
        fake = self.tmp / "fake-ethtool"
        record = self.tmp / "calls.txt"
        fake.write_text(
            "#!/bin/sh\necho \"$@\" >> %s\nexit 0\n" % record)
        fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
        os.environ["FREETALON_ETHTOOL"] = str(fake)
        try:
            rc = self.mod._beacon_blink_once("eth9", 1.0)
        finally:
            del os.environ["FREETALON_ETHTOOL"]
        self.assertEqual(rc, 0)
        self.assertEqual(record.read_text().strip(), "-p eth9 1")
        log = (self.tmp / "var" / "beacon.log").read_text()
        self.assertIn("blink iface=eth9 seconds=1 exit=0", log)

    def test_blink_once_failure_is_reported_not_raised(self):
        os.environ["FREETALON_ETHTOOL"] = "/nonexistent/ethtool"
        try:
            rc = self.mod._beacon_blink_once("eth9", 1.0)
        finally:
            del os.environ["FREETALON_ETHTOOL"]
        self.assertIsNone(rc)
        log = (self.tmp / "var" / "beacon.log").read_text()
        self.assertIn("exit=None", log)


if __name__ == "__main__":
    unittest.main()
