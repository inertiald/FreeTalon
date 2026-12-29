"""QUEUE V temp-ceiling follow-on (2026-12-28 measurement).

Admission temperature is the CPU package temperature ONLY: coretemp
"Package id 0" (hwmon) or the x86_pkg_temp thermal zone. NIC (ice/
mlx5), nvme, pch, acpitz and GPU sensors never bind the ceiling; the
only fallback when no package sensor exists is the NAMED acpitz
fallback, never a blind max. A pause additionally requires a
SUSTAINED excursion: >=3 consecutive samples at/above the ceiling
spanning >=10 s, because coretemp DTS legitimately swings 40+ C in
1 s when a burn ends (measured fleet-wide 2026-12-28).
"""

import os
import tempfile
import unittest

from freetalon.orchestrator.fleet_jobs import (
    TEMP_PAUSE_MIN_SAMPLES,
    TEMP_PAUSE_MIN_SPAN_S,
    TEMP_SAMPLE_INTERVAL_S,
    TempPauseTracker,
    admission_fits,
    read_package_temp_c,
    select_package_temp,
    temp_pause_update,
)


class SelectPackageTempTests(unittest.TestCase):
    def test_package_wins_over_hotter_nic_and_core(self):
        hwmon = [("ice", "temp1", 99.0), ("coretemp", "Core 0", 88.0),
                 ("coretemp", "Package id 0", 40.0),
                 ("nvme", "Composite", 60.0)]
        zones = [("acpitz", 27.8), ("x86_pkg_temp", 40.0)]
        self.assertEqual(select_package_temp(hwmon, zones),
                         (40.0, "coretemp-package"))

    def test_x86_pkg_temp_zone_when_no_hwmon_package(self):
        hwmon = [("mlx5", "temp1", 43.0)]
        zones = [("acpitz", 27.8), ("x86_pkg_temp", 57.0)]
        self.assertEqual(select_package_temp(hwmon, zones),
                         (57.0, "x86_pkg_temp"))

    def test_named_acpitz_fallback_never_blind_max(self):
        hwmon = [("ice", "temp1", 99.0), ("nvme", "Composite", 95.0)]
        zones = [("acpitz", 27.8)]
        self.assertEqual(select_package_temp(hwmon, zones),
                         (27.8, "acpitz-fallback"))

    def test_no_package_no_acpitz_is_unknown(self):
        hwmon = [("ice", "temp1", 99.0)]
        self.assertEqual(select_package_temp(hwmon, []), (None, None))

    def test_out_of_range_package_ignored(self):
        hwmon = [("coretemp", "Package id 0", 149.0)]
        zones = [("acpitz", 27.8)]
        self.assertEqual(select_package_temp(hwmon, zones),
                         (27.8, "acpitz-fallback"))


class ReadPackageTempTests(unittest.TestCase):
    def _tree(self, root):
        hw = os.path.join(root, "class", "hwmon", "hwmon2")
        os.makedirs(hw)
        with open(os.path.join(hw, "name"), "w") as f:
            f.write("coretemp\n")
        with open(os.path.join(hw, "temp1_label"), "w") as f:
            f.write("Package id 0\n")
        with open(os.path.join(hw, "temp1_input"), "w") as f:
            f.write("46000\n")
        with open(os.path.join(hw, "temp2_label"), "w") as f:
            f.write("Core 0\n")
        with open(os.path.join(hw, "temp2_input"), "w") as f:
            f.write("99000\n")
        nic = os.path.join(root, "class", "hwmon", "hwmon5")
        os.makedirs(nic)
        with open(os.path.join(nic, "name"), "w") as f:
            f.write("ice\n")
        with open(os.path.join(nic, "temp1_input"), "w") as f:
            f.write("120000\n")
        zone = os.path.join(root, "class", "thermal", "thermal_zone1")
        os.makedirs(zone)
        with open(os.path.join(zone, "type"), "w") as f:
            f.write("x86_pkg_temp\n")
        with open(os.path.join(zone, "temp"), "w") as f:
            f.write("46000\n")

    def test_reads_package_from_sysfs_tree(self):
        with tempfile.TemporaryDirectory() as root:
            self._tree(root)
            self.assertEqual(read_package_temp_c(root),
                             (46.0, "coretemp-package"))

    def test_missing_tree_is_unknown(self):
        with tempfile.TemporaryDirectory() as root:
            self.assertEqual(read_package_temp_c(root), (None, None))


class SustainedPauseTests(unittest.TestCase):
    def test_constants(self):
        self.assertEqual(TEMP_PAUSE_MIN_SAMPLES, 3)
        self.assertEqual(TEMP_PAUSE_MIN_SPAN_S, 10.0)
        self.assertLessEqual(TEMP_SAMPLE_INTERVAL_S, 2.0)
        self.assertGreaterEqual(TEMP_SAMPLE_INTERVAL_S, 0.5)

    def test_single_hot_sample_does_not_pause(self):
        self.assertFalse(temp_pause_update(90.0, 85.0, False))

    def test_sustained_kwargs_pause(self):
        self.assertTrue(temp_pause_update(
            90.0, 85.0, False, hot_streak=3, hot_span_s=10.0))
        self.assertFalse(temp_pause_update(
            90.0, 85.0, False, hot_streak=3, hot_span_s=9.9))
        self.assertFalse(temp_pause_update(
            90.0, 85.0, False, hot_streak=2, hot_span_s=30.0))

    def test_tracker_spike_does_not_pause(self):
        tr = TempPauseTracker()
        self.assertFalse(tr.update(90.0, 85.0, 0.0))
        self.assertFalse(tr.update(90.0, 85.0, 1.0))
        self.assertFalse(tr.update(40.0, 85.0, 2.0))
        self.assertFalse(tr.paused)

    def test_tracker_sustained_pauses_then_hysteresis_resume(self):
        tr = TempPauseTracker()
        self.assertFalse(tr.update(90.0, 85.0, 0.0))
        self.assertFalse(tr.update(91.0, 85.0, 5.0))
        self.assertTrue(tr.update(90.0, 85.0, 10.0))
        # hysteresis band holds the pause
        self.assertTrue(tr.update(84.0, 85.0, 11.0))
        self.assertTrue(tr.update(80.1, 85.0, 12.0))
        # at ceiling - hysteresis it resumes
        self.assertFalse(tr.update(80.0, 85.0, 13.0))

    def test_tracker_span_must_be_sustained(self):
        tr = TempPauseTracker()
        self.assertFalse(tr.update(90.0, 85.0, 0.0))
        self.assertFalse(tr.update(90.0, 85.0, 1.0))
        self.assertFalse(tr.update(90.0, 85.0, 2.0))  # 3 samples, 2 s
        self.assertTrue(tr.update(90.0, 85.0, 10.5))

    def test_tracker_unknown_keeps_pause_resets_streak(self):
        tr = TempPauseTracker()
        tr.update(90.0, 85.0, 0.0)
        tr.update(90.0, 85.0, 5.0)
        self.assertFalse(tr.update(None, 85.0, 6.0))
        self.assertFalse(tr.update(90.0, 85.0, 20.0))

    def test_admission_sustained_gate(self):
        budget = dict(slots_total=8, ram_mib=16384,
                      reserved_mem_mib=2048, mem_available_mib=12000,
                      temp_c=90.0, temp_ceiling_c=85.0,
                      temp_paused=False)
        offer = {"job_id": "j", "cpu_slots": 1, "mem_mib": 0}
        fits, reason, paused = admission_fits([], offer, **budget)
        self.assertTrue(fits)  # a lone spike admits
        fits, reason, paused = admission_fits(
            [], offer, temp_hot_streak=3, temp_hot_span_s=10.0,
            **budget)
        self.assertFalse(fits)
        self.assertEqual(reason, "temp")
        self.assertTrue(paused)


if __name__ == "__main__":
    unittest.main()
