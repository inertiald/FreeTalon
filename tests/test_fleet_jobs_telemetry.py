"""QUEUE V Slice A slice 1: temperature + occupancy telemetry contract.

The fleet job channel's standalone tools (the node runner and the
seeker7 job server in freetalon-workspace/tools/) cannot import this
package, so — exactly as with spare_yield_due — the pure rules live
here and the repo tests pin them; the tools mirror the code inline.

Pinned rules:
  * telemetry_signal: the server's stored /fleet record carries the
    runner's temp_c / running / slots_used / slots_total / draining
    verbatim when they are honestly typed, and degrades each field
    independently to None (draining: False) when absent or mistyped —
    a sensor that cannot be read is None, never faked, never fatal.
  * census_capacity_fields: the census derives slots (the measured
    knee, cores // 2, at least 1), reserved_mem_mib (max(1 GiB, 10%
    of RAM)), temp_ceiling_c (85 default) and node_policy (operator
    policy table wins over the built-in defaults, which preserve the
    pre-slice behaviour: 9c00/9c2c spare-only, 792b none, else firm).
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from freetalon.orchestrator.fleet_jobs import (
    census_capacity_fields,
    telemetry_signal,
)


class TelemetrySignalTests(unittest.TestCase):
    def test_full_payload_passes_through(self):
        sig = telemetry_signal({"temp_c": 61.5, "running": 1,
                                "slots_used": 1, "slots_total": 1,
                                "draining": False})
        self.assertEqual(sig, {"temp_c": 61.5, "running": 1,
                               "slots_used": 1, "slots_total": 1,
                               "draining": False,
                               "slots_budget_census": None,
                               "derate_level": None,
                               "temp_paused": False,
                               "admission_blocked_reason": None})

    def test_missing_fields_degrade_independently(self):
        sig = telemetry_signal({"load1": 0.5})
        self.assertIsNone(sig["temp_c"])
        self.assertIsNone(sig["running"])
        self.assertIsNone(sig["slots_used"])
        self.assertIsNone(sig["slots_total"])
        self.assertIs(sig["draining"], False)

    def test_honest_none_temp_stays_none(self):
        sig = telemetry_signal({"temp_c": None, "running": 0})
        self.assertIsNone(sig["temp_c"])
        self.assertEqual(sig["running"], 0)

    def test_mistyped_fields_are_not_faked(self):
        sig = telemetry_signal({"temp_c": "93", "running": -1,
                                "slots_used": 1.5, "slots_total": True,
                                "draining": "yes"})
        self.assertIsNone(sig["temp_c"])
        self.assertIsNone(sig["running"])
        self.assertIsNone(sig["slots_used"])
        self.assertIsNone(sig["slots_total"])
        self.assertIs(sig["draining"], False)

    def test_draining_true_passes(self):
        self.assertIs(telemetry_signal({"draining": True})["draining"],
                      True)

    def test_non_dict_payload_degrades(self):
        sig = telemetry_signal(None)
        self.assertIsNone(sig["temp_c"])
        self.assertIs(sig["draining"], False)


class CensusCapacityTests(unittest.TestCase):
    def test_slots_are_half_cores_at_least_one(self):
        self.assertEqual(
            census_capacity_fields("n", 16, 32768)["slots"], 8)
        self.assertEqual(
            census_capacity_fields("n", 12, 32768)["slots"], 6)
        self.assertEqual(
            census_capacity_fields("n", 8, 32768)["slots"], 4)
        self.assertEqual(
            census_capacity_fields("n", 1, 32768)["slots"], 1)

    def test_slots_unknown_without_cores(self):
        self.assertIsNone(
            census_capacity_fields("n", None, 32768)["slots"])

    def test_reserved_mem_floor_and_ten_percent(self):
        self.assertEqual(census_capacity_fields(
            "n", 16, 8192)["reserved_mem_mib"], 1024)
        self.assertEqual(census_capacity_fields(
            "n", 16, 32768)["reserved_mem_mib"], 3277)
        self.assertIsNone(census_capacity_fields(
            "n", 16, None)["reserved_mem_mib"])

    def test_default_policies_preserve_pre_slice_behaviour(self):
        self.assertEqual(census_capacity_fields(
            "freetalon-792b", 12, 31869)["node_policy"], "none")
        self.assertEqual(census_capacity_fields(
            "freetalon-9c2c", 12, 64003)["node_policy"], "spare-only")
        self.assertEqual(census_capacity_fields(
            "freetalon-9c00", 16, 31720)["node_policy"], "spare-only")
        self.assertEqual(census_capacity_fields(
            "freetalon-8abf", 16, 31677)["node_policy"], "firm")

    def test_default_temp_ceiling(self):
        self.assertEqual(census_capacity_fields(
            "freetalon-8abf", 16, 31677)["temp_ceiling_c"], 85)

    def test_policy_table_overrides_win(self):
        table = {"freetalon-792b": {"node_policy": "firm",
                                    "temp_ceiling_c": 70}}
        fields = census_capacity_fields("freetalon-792b", 12, 31869,
                                        table)
        self.assertEqual(fields["node_policy"], "firm")
        self.assertEqual(fields["temp_ceiling_c"], 70)

    def test_policy_table_mistyped_ceiling_falls_back(self):
        table = {"n": {"temp_ceiling_c": "hot"}}
        self.assertEqual(
            census_capacity_fields("n", 16, 32768,
                                   table)["temp_ceiling_c"], 85)


if __name__ == "__main__":
    unittest.main()