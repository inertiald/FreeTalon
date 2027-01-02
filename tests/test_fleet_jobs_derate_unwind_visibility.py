"""Tests for derate ratchet bounding, idle fast-unwind, telemetry visibility & timeout inversion.

INTAKE 2027-01-01 (Stewbert Response #62 — Batch 1R shards 8/9 never-claim):
  1. Faster unwind + bounded ratchet: SlotDerateTracker caps level at
     max_derate_level(slots_total) (or DEFAULT_MAX_DERATE_LEVEL) so a long
     hot run cannot accumulate unbounded unwind debt past the 1-slot floor,
     and unwinds in DERATE_IDLE_CALM_TICKS (1 tick/step) when running == 0.
  2. Derate telemetry visibility: telemetry_signal() and node_derate_summary()
     carry derate_level, temp_paused, and admission_blocked_reason cleanly.
  3. Timeout inversion: timeout_inversion_issues(), bounded_queue_timeout_s(),
     and FleetJobsDispatcher.pending_block_diagnostics() / wait() flag pending
     jobs whose queue_timeout_s exceeds the caller's wait timeout.
"""
from __future__ import annotations

import json
import sys
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from freetalon.orchestrator.fleet_jobs import (
    DEFAULT_MAX_DERATE_LEVEL,
    DEFAULT_QUEUE_TIMEOUT_S,
    DERATE_CALM_TICKS,
    DERATE_HOT_TICKS,
    DERATE_IDLE_CALM_TICKS,
    TELEMETRY_SIGNAL_FIELDS,
    FleetJobsDispatcher,
    SlotDerateTracker,
    bounded_queue_timeout_s,
    derated_budget,
    max_derate_level,
    node_derate_summary,
    telemetry_signal,
    timeout_inversion_issues,
)


class DerateRatchetAndUnwindTests(unittest.TestCase):
    def test_max_derate_level_matches_ceiling_halving_floor(self) -> None:
        self.assertEqual(max_derate_level(None), 0)
        self.assertEqual(max_derate_level(0), 0)
        self.assertEqual(max_derate_level(1), 0)
        self.assertEqual(max_derate_level(2), 1)
        self.assertEqual(max_derate_level(3), 2)
        self.assertEqual(max_derate_level(4), 2)
        self.assertEqual(max_derate_level(7), 3)
        self.assertEqual(max_derate_level(8), 3)
        self.assertEqual(max_derate_level(16), 4)
        for slots in (1, 2, 3, 4, 7, 8, 12, 16):
            cap = max_derate_level(slots)
            self.assertEqual(derated_budget(slots, cap), 1)
            if cap > 0:
                self.assertGreater(derated_budget(slots, cap - 1), 1)

    def test_batch1r_long_hot_run_never_ratchets_past_floor_and_unwinds_fast_when_idle(
        self,
    ) -> None:
        # Reproduce ccb0/cdb1: 180 consecutive hot ticks (90 min at 30s cadence)
        # on an 8-slot node. Previously level ratcheted to 60 (90m blackout).
        t = SlotDerateTracker(slots_total=8)
        for _ in range(180):
            t.update(1.5, 82.0, 85.0, running=1)
        self.assertEqual(t.level, 3)
        self.assertEqual(t.budget(8), 1)

        # Idle + calm: unwinds 1 level per tick (3 ticks = 90s at 30s cadence).
        self.assertEqual(DERATE_IDLE_CALM_TICKS, 1)
        self.assertEqual(t.update(0.1, 45.0, 85.0, running=0), 2)
        self.assertEqual(t.update(0.1, 45.0, 85.0, running=0), 1)
        self.assertEqual(t.update(0.1, 45.0, 85.0, running=0), 0)
        self.assertEqual(t.budget(8), 8)

    def test_busy_calm_keeps_three_tick_hysteresis(self) -> None:
        t = SlotDerateTracker(slots_total=8)
        for _ in range(DERATE_HOT_TICKS * 2):
            t.update(1.5, 40.0, 85.0, running=2)
        self.assertEqual(t.level, 2)
        # Still running 1 job -> needs DERATE_CALM_TICKS (3) calm ticks per step.
        self.assertEqual(t.update(0.2, 40.0, 85.0, running=1), 2)
        self.assertEqual(t.update(0.2, 40.0, 85.0, running=1), 2)
        self.assertEqual(t.update(0.2, 40.0, 85.0, running=1), 1)

    def test_default_tracker_without_slots_caps_at_default_max_level(self) -> None:
        t = SlotDerateTracker()
        for _ in range(120):
            t.update(1.5, 82.0, 85.0)
        self.assertEqual(t.level, DEFAULT_MAX_DERATE_LEVEL)

    def test_per_call_slots_total_overrides_cap(self) -> None:
        t = SlotDerateTracker()
        for _ in range(30):
            t.update(1.5, 82.0, 85.0, slots_total=4)
        self.assertEqual(t.level, 2)


class DerateTelemetryVisibilityTests(unittest.TestCase):
    def test_signal_fields_carry_derate_pause_and_reason(self) -> None:
        for field in ("derate_level", "temp_paused", "admission_blocked_reason"):
            self.assertIn(field, TELEMETRY_SIGNAL_FIELDS)
        sig = telemetry_signal(
            {
                "temp_c": 61.5,
                "running": 0,
                "slots_used": 0,
                "slots_total": 1,
                "slots_budget_census": 8,
                "draining": False,
                "derate_level": 3,
                "temp_paused": True,
                "admission_blocked_reason": " slots ",
            }
        )
        self.assertEqual(sig["derate_level"], 3)
        self.assertTrue(sig["temp_paused"])
        self.assertEqual(sig["admission_blocked_reason"], "slots")

    def test_signal_fields_degrade_safely_on_bad_types(self) -> None:
        sig = telemetry_signal(
            {
                "derate_level": -1,
                "temp_paused": "yes",
                "admission_blocked_reason": "   ",
            }
        )
        self.assertIsNone(sig["derate_level"])
        self.assertFalse(sig["temp_paused"])
        self.assertIsNone(sig["admission_blocked_reason"])

        sig_bool = telemetry_signal({"derate_level": True})
        self.assertIsNone(sig_bool["derate_level"])

    def test_node_derate_summary_supports_explicit_and_legacy_slot_ratio(self) -> None:
        explicit = node_derate_summary(
            {"derate_level": 2, "slots_total": 2, "slots_budget_census": 8}
        )
        self.assertTrue(explicit["derated"])
        self.assertEqual(explicit["derate_level"], 2)

        legacy = node_derate_summary(
            {"slots_total": 1, "slots_budget_census": 8, "running": 0}
        )
        self.assertTrue(legacy["derated"])
        self.assertIsNone(legacy["derate_level"])

        healthy = node_derate_summary(
            {"derate_level": 0, "slots_total": 8, "slots_budget_census": 8}
        )
        self.assertFalse(healthy["derated"])


class TimeoutInversionAndDiagnosticsTests(unittest.TestCase):
    def test_detects_batch1r_2400s_vs_3600s_timeout_inversion(self) -> None:
        spec = {
            "job_id": "shard-8",
            "node": "freetalon-ccb0",
            "placement": {"class": "firm"},
        }
        issues = timeout_inversion_issues(2400, [spec])
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0]["job_id"], "shard-8")
        self.assertEqual(issues[0]["queue_timeout_s"], float(DEFAULT_QUEUE_TIMEOUT_S))
        self.assertEqual(issues[0]["wait_timeout_s"], 2400.0)
        self.assertEqual(issues[0]["inversion_s"], 1200.0)

        # Non-inverted spec produces zero issues.
        ok_spec = {
            "job_id": "shard-8",
            "node": "freetalon-ccb0",
            "placement": {"class": "firm", "queue_timeout_s": 1800},
        }
        self.assertEqual(timeout_inversion_issues(2400, [ok_spec]), [])

    def test_bounded_queue_timeout_caps_to_wait_minus_margin(self) -> None:
        self.assertEqual(bounded_queue_timeout_s(2400, margin_s=60), 2340.0)
        self.assertEqual(
            bounded_queue_timeout_s(2400, requested_queue_timeout_s=3600, margin_s=60),
            2340.0,
        )
        self.assertEqual(
            bounded_queue_timeout_s(2400, requested_queue_timeout_s=900, margin_s=60),
            900.0,
        )
        self.assertEqual(bounded_queue_timeout_s(10, margin_s=50), 1.0)
        with self.assertRaises(ValueError):
            bounded_queue_timeout_s(0)

    def test_wait_timeout_surfaces_derate_and_inversion_diagnostics(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            census = {
                "freetalon-ccb0": {
                    "cores": 16,
                    "ram_mib": 16384,
                    "slots": 8,
                    "reserved_mem_mib": 1639,
                    "temp_ceiling_c": 85,
                    "node_policy": "firm",
                }
            }
            (root / "nodes.json").write_text(json.dumps(census), encoding="utf-8")
            (root / "telemetry.json").write_text(
                json.dumps(
                    {
                        "freetalon-ccb0": {
                            "ts": time.time(),
                            "temp_c": 52.0,
                            "running": 0,
                            "slots_used": 0,
                            "slots_total": 1,
                            "slots_budget_census": 8,
                            "derate_level": 3,
                            "temp_paused": False,
                            "admission_blocked_reason": "slots",
                        }
                    }
                ),
                encoding="utf-8",
            )
            d = FleetJobsDispatcher(root)
            job_id = d.submit(
                "run-b1r",
                "freetalon-ccb0",
                ["/bin/true"],
                placement={"class": "firm"},
            )
            outcome = d.wait("run-b1r", timeout_s=0.05, poll_s=0.02)
            self.assertTrue(outcome["timed_out"])
            self.assertEqual(len(outcome["pending_diagnostics"]), 1)
            diag = outcome["pending_diagnostics"][0]
            self.assertEqual(diag["job_id"], job_id)
            self.assertEqual(diag["node"], "freetalon-ccb0")
            self.assertTrue(diag["derated"])
            self.assertEqual(diag["derate_level"], 3)
            self.assertEqual(diag["admission_blocked_reason"], "slots")
            self.assertTrue(diag["timeout_inverted"])
            self.assertEqual(len(outcome["timeout_inversions"]), 1)


if __name__ == "__main__":
    unittest.main()
