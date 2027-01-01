"""Hermetic unit tests for freetalon.recovery.cpu_thermal_envelope."""

from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stdout

from freetalon.recovery.cpu_thermal_envelope import (
    ACTION_ABORT_INCAPABLE,
    ACTION_ABORT_SENSOR_BLIND,
    ACTION_COOLDOWN,
    ACTION_PROCEED,
    ACTION_THROTTLE_CHUNK,
    CpuThermalEnvelope,
    CpuThermalProfile,
    main,
    parse_temp_reading,
)


class CpuThermalEnvelopeTest(unittest.TestCase):
    def test_parse_temp_reading_handles_celsius_hwmon_and_errors(self) -> None:
        self.assertAlmostEqual(parse_temp_reading(62.5), 62.5)
        self.assertAlmostEqual(parse_temp_reading("71.2 C"), 71.2)
        self.assertAlmostEqual(parse_temp_reading("68500"), 68.5)
        self.assertAlmostEqual(parse_temp_reading(74250), 74.25)
        # NVML / sensor failure strings must NEVER coerce to a number
        self.assertIsNone(
            parse_temp_reading(
                "Failed to initialize NVML: Driver/library version mismatch"
            )
        )
        self.assertIsNone(parse_temp_reading("N/A"))
        self.assertIsNone(parse_temp_reading(""))
        self.assertIsNone(parse_temp_reading(None))
        self.assertIsNone(parse_temp_reading(True))
        self.assertIsNone(parse_temp_reading(float("nan")))
        self.assertIsNone(parse_temp_reading(999_999))

    def test_profile_validation_rejects_inverted_thresholds(self) -> None:
        with self.assertRaises(ValueError):
            CpuThermalProfile(node_id="", max_temp_c=85.0)
        with self.assertRaises(ValueError):
            CpuThermalProfile(
                node_id="n1", resume_temp_c=85.0, max_temp_c=85.0, hard_ceiling_c=90.0
            )
        with self.assertRaises(ValueError):
            CpuThermalProfile(
                node_id="n1", prefill_chunk_tokens=32, min_chunk_tokens=64
            )

    def test_8abf_throttles_and_recovers_to_complete_prefill(self) -> None:
        profile = CpuThermalProfile(
            node_id="freetalon-8abf",
            max_temp_c=85.0,
            hard_ceiling_c=90.0,
            resume_temp_c=75.0,
            prefill_chunk_tokens=256,
            min_chunk_tokens=64,
            cool_pause_s=2.0,
            max_cooldown_s=30.0,
        )
        env = CpuThermalEnvelope(profile)
        # 64 -> proceed(256), 86 -> throttle(128, pause 2s), 80 -> cooldown(pause 2s),
        # 74 -> resume & grow(192) -> finishes remaining 128 tokens
        readings = iter([64.0, 86.0, 80.0, 74.0])
        seen_sizes: list[int] = []
        sleeps: list[float] = []

        summary = env.run_chunked_prefill(
            list(range(512)),
            process_chunk=lambda batch: seen_sizes.append(len(batch)),
            read_temp=lambda: next(readings, 70.0),
            sleep_fn=sleeps.append,
        )
        self.assertTrue(summary.completed)
        self.assertEqual(summary.tokens_processed, 512)
        self.assertEqual(seen_sizes, [256, 128, 128])
        self.assertEqual(sleeps, [2.0, 2.0])
        self.assertEqual(summary.cooldown_pauses, 2)
        self.assertAlmostEqual(summary.peak_temp_c, 86.0)
        self.assertFalse(summary.node_incapable)
        self.assertIn("COMPLETED", summary.to_markdown())

    def test_77fa_repeated_hard_breaches_marked_thermally_incapable(self) -> None:
        profile = CpuThermalProfile(
            node_id="freetalon-77fa",
            hard_ceiling_c=90.0,
            cool_pause_s=1.0,
            max_breaches_before_incapable=3,
        )
        env = CpuThermalEnvelope(profile)
        readings = iter([91.0, 92.0, 93.0])
        sleeps: list[float] = []
        summary = env.run_chunked_prefill(
            list(range(256)),
            process_chunk=lambda _b: self.fail("should never run chunk above 90 C"),
            read_temp=lambda: next(readings, 95.0),
            sleep_fn=sleeps.append,
        )
        self.assertFalse(summary.completed)
        self.assertTrue(summary.node_incapable)
        self.assertEqual(summary.breach_count, 3)
        self.assertEqual(summary.tokens_processed, 0)
        self.assertEqual(sleeps, [2.0, 2.0])
        self.assertIn("thermally incapable", summary.aborted_reason or "")
        # Subsequent call stays aborted immediately
        self.assertEqual(env.evaluate(50.0).action, ACTION_ABORT_INCAPABLE)

    def test_sensor_error_strings_trigger_bounded_wait_then_blind_abort(self) -> None:
        env = CpuThermalEnvelope(
            CpuThermalProfile(
                node_id="seeker7",
                cool_pause_s=1.5,
                max_unknown_reads=3,
            )
        )
        d1 = env.evaluate("Failed to initialize NVML: Driver/library version mismatch")
        d2 = env.evaluate("N/A")
        d3 = env.evaluate(None)
        self.assertEqual(d1.action, ACTION_COOLDOWN)
        self.assertEqual(d1.pause_s, 1.5)
        self.assertEqual(d2.action, ACTION_COOLDOWN)
        self.assertEqual(d3.action, ACTION_ABORT_SENSOR_BLIND)
        self.assertEqual(d3.consecutive_unknown, 3)

    def test_cooldown_budget_exceeded_aborts_cleanly(self) -> None:
        env = CpuThermalEnvelope(
            CpuThermalProfile(
                node_id="freetalon-9e06",
                cool_pause_s=5.0,
                max_cooldown_s=8.0,
                max_breaches_before_incapable=5,
            )
        )
        # 86 C throttle (5s ok) -> 80 C hysteresis cooldown (5+5=10 > 8s -> abort)
        readings = iter([86.0, 80.0])
        summary = env.run_chunked_prefill(
            list(range(512)),
            process_chunk=lambda _b: None,
            read_temp=lambda: next(readings, 80.0),
            sleep_fn=lambda _s: None,
        )
        self.assertFalse(summary.completed)
        self.assertIn("cooldown budget exceeded", summary.aborted_reason or "")

    def test_cli_demo_json_and_markdown(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = main(["--demo", "--json"])
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(len(payload), 2)
        self.assertTrue(payload[0]["completed"])
        self.assertFalse(payload[1]["completed"])
        self.assertTrue(payload[1]["node_incapable"])


if __name__ == "__main__":
    unittest.main()
