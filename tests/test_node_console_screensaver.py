"""Node console screensaver tests (portrait + check-in degradation).

The console is a standalone script, loaded by path with its sandbox
env pointed at a temp tree — the same trick the metrics tests use.
Covered: the portrait is a pure function of measured hardware
parameters (same parameters -> identical portrait; parameter-near
machines -> measurably nearer portraits than parameter-far ones, in
both spec distance and rasterised-cell overlap); the parameter ->
feature map (arms = cores, rings = RAM doublings, twigs = NICs,
spur = link-speed tier, satellites = extra disks, crown = GPUs);
the check-in degradation stage function (missed cadences -> fresh /
stale / degraded / dark, never binary); stage rendering (the wilt
sheds structure monotonically and the dark stage is the rim husk);
the portrait build cost bound; the [4] menu entry; and the
_LAST_CHECKIN stamp on a landed fleet report.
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

# Two alike machines (a NUC-class node and its twin with double the
# RAM) and one far machine (small, GPU-less, slow-linked, more disks).
NEAR_A = {"cores": 8, "ram_gib": 16.0, "gpu_count": 1, "nic_count": 2,
          "nic_speed_mbps": 1000, "disk_count": 1, "disk_gib": 512}
NEAR_B = {"cores": 8, "ram_gib": 32.0, "gpu_count": 1, "nic_count": 2,
          "nic_speed_mbps": 1000, "disk_count": 1, "disk_gib": 512}
FAR = {"cores": 4, "ram_gib": 4.0, "gpu_count": 0, "nic_count": 1,
       "nic_speed_mbps": 100, "disk_count": 3, "disk_gib": 128}


def _load_console():
    spec = importlib.util.spec_from_file_location(
        "node_console_saver_under_test", CONSOLE_PATH
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ScreensaverPortraitTests(unittest.TestCase):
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
        self.console = _load_console()

    # -- the parameter -> feature map ---------------------------------

    def test_spec_maps_parameters_to_features(self) -> None:
        spec = self.console._shape_spec(NEAR_A)
        self.assertEqual(spec["arms"], 8)          # one arm per core
        self.assertEqual(spec["rings"], 5)         # 1 + log2(16)
        self.assertEqual(spec["branches"], 2)      # one twig per NIC
        self.assertAlmostEqual(spec["spur"], 0.8 * 3)  # 1G = tier 3
        self.assertEqual(spec["satellites"], 0)    # one disk, no extras
        self.assertEqual(spec["crown"], 1)         # one GPU
        far = self.console._shape_spec(FAR)
        self.assertEqual(far["arms"], 4)
        self.assertEqual(far["rings"], 3)          # 1 + log2(4)
        self.assertEqual(far["satellites"], 2)     # three disks
        self.assertEqual(far["crown"], 0)

    def test_spec_is_deterministic(self) -> None:
        a = self.console._shape_spec(NEAR_A)
        b = self.console._shape_spec(dict(NEAR_A))
        self.assertEqual(a, b)
        self.assertEqual(self.console._portrait_points(a),
                         self.console._portrait_points(b))
        self.assertEqual(
            self.console._portrait_cells(a, 0, 40, 120),
            self.console._portrait_cells(b, 0, 40, 120))

    def test_similar_hardware_similar_portraits(self) -> None:
        c = self.console
        near_a, near_b, far = (c._shape_spec(p)
                               for p in (NEAR_A, NEAR_B, FAR))
        # Spec distance: the RAM-doubling twin is nearer than the
        # wholly different machine.
        self.assertLess(c._shape_distance(near_a, near_b),
                        c._shape_distance(near_a, far))
        # Raster distance on a fixed canvas: the twins share more of
        # their cells (Jaccard) than either shares with the far one.
        def jaccard(s1, s2):
            a = set(c._portrait_cells(s1, 0, 40, 120))
            b = set(c._portrait_cells(s2, 0, 40, 120))
            return len(a & b) / float(len(a | b))
        self.assertGreater(jaccard(near_a, near_b),
                           jaccard(near_a, far))

    def test_portrait_build_is_cheap(self) -> None:
        big = {"cores": 64, "ram_gib": 512.0, "gpu_count": 4,
               "nic_count": 8, "nic_speed_mbps": 100000,
               "disk_count": 8, "disk_gib": 32000}
        start = time.perf_counter()
        spec = self.console._shape_spec(big)
        cells = self.console._portrait_cells(spec, 0, 50, 200)
        elapsed = time.perf_counter() - start
        self.assertTrue(cells)
        # Closed forms + one bounded rasterisation: this must cost
        # single-digit milliseconds; 100 ms is the hard bound so the
        # ~5 fps frame budget on small node CPUs is never at risk.
        self.assertLess(elapsed, 0.1)

    # -- degradation ---------------------------------------------------

    def test_checkin_stage_steps(self) -> None:
        stage = self.console._checkin_stage
        ok, interval = 1000.0, 300.0
        self.assertEqual(stage(ok + 10, ok, 0.0, interval), 0)
        self.assertEqual(stage(ok + 299, ok, 0.0, interval), 0)
        self.assertEqual(stage(ok + 300, ok, 0.0, interval), 1)
        self.assertEqual(stage(ok + 650, ok, 0.0, interval), 2)
        self.assertEqual(stage(ok + 1000, ok, 0.0, interval), 2)
        self.assertEqual(stage(ok + 1300, ok, 0.0, interval), 3)
        # Monotone: the stage never improves as the silence lengthens.
        stages = [stage(ok + dt, ok, 0.0, interval)
                  for dt in range(0, 3000, 37)]
        self.assertEqual(stages, sorted(stages))

    def test_checkin_stage_never_landed(self) -> None:
        stage = self.console._checkin_stage
        # No check-in ever: anchored at the reference (last attempt /
        # saver start), a node inside its first cadence is fresh.
        self.assertEqual(stage(1000.0, 0.0, 1000.0, 300.0), 0)
        self.assertEqual(stage(1000.0 + 1400, 0.0, 1000.0, 300.0), 3)
        # No anchor at all: fresh, not dark — nothing was expected.
        self.assertEqual(stage(1000.0, 0.0, 0.0, 300.0), 0)

    def test_stage_rendering_sheds_structure(self) -> None:
        c = self.console
        spec = c._shape_spec(NEAR_A)
        fresh = c._portrait_cells(spec, 0, 40, 120)
        degraded = c._portrait_cells(spec, 2, 40, 120)
        dark = c._portrait_cells(spec, 3, 40, 120)
        self.assertGreater(len(fresh), len(degraded))
        self.assertGreater(len(degraded), len(dark))
        # The crown and the spores are gone by the degraded stage.
        glyphs = {g for g, _layer in degraded.values()}
        self.assertNotIn("@", glyphs)
        self.assertNotIn(".", glyphs)
        # Dark is the husk: rim glyphs only.
        self.assertEqual({g for g, _layer in dark.values()}, {"o"})
        # And the husk stays inside the fresh portrait's frame: the
        # fit is a property of the machine, not of the stage, so a
        # wilting portrait sheds substance — it never rescales.
        def extent(cells):
            xs = [x for x, _y in cells]
            ys = [y for _x, y in cells]
            return (min(xs), max(xs), min(ys), max(ys))
        fx, fy = extent(fresh), extent(dark)
        self.assertGreaterEqual(fy[0], fx[0])
        self.assertLessEqual(fy[1], fx[1])
        self.assertGreaterEqual(fy[2], fx[2])
        self.assertLessEqual(fy[3], fx[3])

    def test_checkin_stamp_on_landed_report(self) -> None:
        console = self.console
        console._LAST_CHECKIN["ok_at"] = 0.0

        def ok_http(url, payload=None, timeout=5):
            return 200, {}

        def bad_http(url, payload=None, timeout=5):
            return 503, {}

        with mock.patch.object(console, "_http_json", ok_http):
            self.assertTrue(console.report_update_state())
        self.assertGreater(console._LAST_CHECKIN["ok_at"], 0.0)
        stamped = console._LAST_CHECKIN["ok_at"]
        with mock.patch.object(console, "_http_json", bad_http):
            self.assertFalse(console.report_update_state())
        # A failed report does not move the stamp.
        self.assertEqual(console._LAST_CHECKIN["ok_at"], stamped)

    # -- intentional entry ----------------------------------------------

    def test_menu_offers_screensaver_key(self) -> None:
        lines = self.console._main_lines()
        joined = "\n".join(lines)
        self.assertIn("[5] Screensaver", joined)


if __name__ == "__main__":
    unittest.main()
