"""QUEUE V Slice C C4: dynamic concurrency budget derating.

The runner mirrors these rules inline (standalone, cannot import);
the repo functions are the contract the tests pin. A derate needs
>=3 consecutive hot telemetry ticks (load-per-core >=1.0, or temp
within 10C of ceiling); recovery needs >=3 consecutive calm ticks
(load-per-core <0.5 AND headroom >=15C) per step up; floor 1;
derating composes with the unknown-temp cap by min.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from freetalon.orchestrator.fleet_jobs import (
    DERATE_CALM_TICKS,
    DERATE_HOT_TICKS,
    UNKNOWN_TEMP_SLOT_CAP,
    SlotDerateTracker,
    admission_fits,
    derated_budget,
    effective_slots,
    telemetry_signal,
)


def offer(cpu=None, mem=None):
    return {"job_id": "j", "node": "n", "class": "firm",
            "cpu_slots": cpu, "mem_mib": mem, "retryable": False,
            "submitted_at": 1000.0}


class DeratedBudgetTests(unittest.TestCase):
    def test_no_derate_is_census(self):
        self.assertEqual(derated_budget(8, 0), 8)

    def test_steps_halve_with_ceil(self):
        self.assertEqual(derated_budget(8, 1), 4)
        self.assertEqual(derated_budget(8, 2), 2)
        self.assertEqual(derated_budget(7, 1), 4)
        self.assertEqual(derated_budget(7, 2), 2)

    def test_floor_one(self):
        self.assertEqual(derated_budget(8, 10), 1)
        self.assertEqual(derated_budget(1, 3), 1)

    def test_invalid_level_and_slots(self):
        self.assertEqual(derated_budget(8, -1), 8)
        self.assertEqual(derated_budget(None, 1), 1)


class EffectiveSlotsDerateTests(unittest.TestCase):
    def test_derate_applies_beside_known_temp(self):
        self.assertEqual(effective_slots(8, 40.0, derate_level=1), 4)
        self.assertEqual(effective_slots(8, 40.0, derate_level=2), 2)

    def test_default_is_underated(self):
        self.assertEqual(effective_slots(8, 40.0), 8)

    def test_composes_with_unknown_temp_cap_min_wins(self):
        # derated 4 vs unknown cap 2 -> min 2; derated 1 vs cap 2 -> 1
        self.assertEqual(effective_slots(8, None, derate_level=1),
                         UNKNOWN_TEMP_SLOT_CAP)
        self.assertEqual(effective_slots(8, None, derate_level=3), 1)


class TrackerTests(unittest.TestCase):
    def test_constants_are_three_ticks(self):
        self.assertEqual(DERATE_HOT_TICKS, 3)
        self.assertEqual(DERATE_CALM_TICKS, 3)

    def test_derate_after_3_hot_ticks_not_2(self):
        t = SlotDerateTracker()
        self.assertEqual(t.update(1.2, 40.0, 85.0), 0)
        self.assertEqual(t.update(1.5, 40.0, 85.0), 0)
        self.assertEqual(t.budget(8), 8)
        self.assertEqual(t.update(1.1, 40.0, 85.0), 1)
        self.assertEqual(t.budget(8), 4)

    def test_one_spike_never_derates(self):
        t = SlotDerateTracker()
        t.update(3.0, 40.0, 85.0)
        t.update(0.2, 40.0, 85.0)
        t.update(3.0, 40.0, 85.0)
        t.update(3.0, 40.0, 85.0)
        self.assertEqual(t.level, 0)

    def test_repeated_hot_steps_down_again(self):
        t = SlotDerateTracker()
        for _ in range(6):
            t.update(1.2, 40.0, 85.0)
        self.assertEqual(t.level, 2)
        self.assertEqual(t.budget(8), 2)

    def test_temp_within_10_of_ceiling_is_hot(self):
        t = SlotDerateTracker()
        for _ in range(3):
            t.update(0.1, 76.0, 85.0)
        self.assertEqual(t.level, 1)

    def test_temp_at_ceiling_still_derates_not_pause(self):
        t = SlotDerateTracker()
        for _ in range(3):
            t.update(0.1, 85.0, 85.0)
        self.assertEqual(t.level, 1)

    def test_recovery_only_after_3_calm_ticks_per_step(self):
        t = SlotDerateTracker()
        for _ in range(6):
            t.update(1.2, 40.0, 85.0)
        self.assertEqual(t.level, 2)
        t.update(0.2, 40.0, 85.0)
        t.update(0.2, 40.0, 85.0)
        self.assertEqual(t.level, 2)
        t.update(0.2, 40.0, 85.0)
        self.assertEqual(t.level, 1)
        for _ in range(3):
            t.update(0.2, 40.0, 85.0)
        self.assertEqual(t.level, 0)
        self.assertEqual(t.budget(8), 8)

    def test_mid_load_is_not_calm_and_resets_streak(self):
        t = SlotDerateTracker()
        for _ in range(3):
            t.update(1.2, 40.0, 85.0)
        t.update(0.2, 40.0, 85.0)
        t.update(0.7, 40.0, 85.0)
        t.update(0.2, 40.0, 85.0)
        t.update(0.2, 40.0, 85.0)
        self.assertEqual(t.level, 1)

    def test_warm_temp_is_not_calm(self):
        # headroom 12C: neither hot (<10) nor calm (>=15)
        t = SlotDerateTracker()
        for _ in range(3):
            t.update(1.2, 40.0, 85.0)
        for _ in range(3):
            t.update(0.2, 73.0, 85.0)
        self.assertEqual(t.level, 1)

    def test_unknown_signals_are_neutral(self):
        t = SlotDerateTracker()
        for _ in range(3):
            t.update(None, None, 85.0)
        self.assertEqual(t.level, 0)


class AdmissionDerateTests(unittest.TestCase):
    BUDGET = dict(slots_total=8, ram_mib=16384, reserved_mem_mib=2048,
                  mem_available_mib=12000, temp_c=40.0,
                  temp_ceiling_c=85.0, temp_paused=False)

    def test_admission_spends_derated_budget(self):
        budget = dict(self.BUDGET, derate_level=1)
        fits, reason, _ = admission_fits(
            [(4, 0)], offer(1, 0), **budget)
        self.assertFalse(fits)
        self.assertEqual(reason, "slots")
        fits, _, _ = admission_fits([(3, 0)], offer(1, 0), **budget)
        self.assertTrue(fits)


class TelemetryDerateTests(unittest.TestCase):
    def test_both_slot_figures_carry(self):
        sig = telemetry_signal({"temp_c": 40.0, "running": 1,
                                "slots_used": 1, "slots_total": 4,
                                "slots_budget_census": 8,
                                "draining": False})
        self.assertEqual(sig["slots_total"], 4)
        self.assertEqual(sig["slots_budget_census"], 8)

    def test_census_figure_degrades_to_none(self):
        sig = telemetry_signal({"slots_total": 4})
        self.assertIsNone(sig["slots_budget_census"])
        sig = telemetry_signal({"slots_budget_census": "8"})
        self.assertIsNone(sig["slots_budget_census"])
        sig = telemetry_signal(None)
        self.assertIsNone(sig["slots_budget_census"])


if __name__ == "__main__":
    unittest.main()
