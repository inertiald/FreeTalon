"""Hermetic unit tests for freetalon.recovery.ops_watch."""

from __future__ import annotations

from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from freetalon.recovery.ops_watch import (
    CronWatchSpec,
    GateLogResolutionError,
    PushAlarmTracker,
    check_cron_freshness,
    main,
    resolve_suite_gate_log,
    run_cron_freshness_sweep,
)


class PushAlarmTrackerTest(unittest.TestCase):
    def test_triggers_at_threshold_preserves_body_and_clears_on_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "push_alarm.json"
            now = [1_700_000_000.0]
            tracker = PushAlarmTracker(
                state_file,
                stream_name="dashboard_push",
                threshold=3,
                clock=lambda: now[0],
            )

            s1 = tracker.record(
                ok=False, http_status=400, response_body="fact value too long (639 chars)"
            )
            self.assertFalse(s1.alarm_active)
            self.assertEqual(s1.consecutive_failures, 1)
            self.assertEqual(s1.alarms_triggered, 0)

            now[0] += 60.0
            s2 = tracker.record(ok=False, http_status=400, response_body="fact value too long")
            self.assertFalse(s2.alarm_active)
            self.assertEqual(s2.consecutive_failures, 2)

            now[0] += 60.0
            s3 = tracker.record(
                ok=False,
                http_status=400,
                error="HTTPError",
                response_body="reject: Ollama fact exceeds 300 chars",
            )
            self.assertTrue(s3.alarm_active)
            self.assertEqual(s3.consecutive_failures, 3)
            self.assertEqual(s3.alarms_triggered, 1)
            self.assertEqual(s3.first_failure_at_s, 1_700_000_000.0)
            self.assertIn("ALARM", s3.format_alert())
            self.assertIn("HTTP 400", s3.format_alert())
            self.assertIn("Ollama fact exceeds 300 chars", s3.format_alert())

            # Additional failure stays alarmed without double-counting the same incident
            now[0] += 60.0
            s4 = tracker.record(ok=False, http_status=400, response_body="still failing")
            self.assertTrue(s4.alarm_active)
            self.assertEqual(s4.consecutive_failures, 4)
            self.assertEqual(s4.alarms_triggered, 1)

            # Recovery clears alarm and streak, keeps totals & last_failure_at_s
            now[0] += 60.0
            s5 = tracker.record(ok=True, http_status=200)
            self.assertFalse(s5.alarm_active)
            self.assertEqual(s5.consecutive_failures, 0)
            self.assertIsNone(s5.first_failure_at_s)
            self.assertEqual(s5.total_successes, 1)
            self.assertEqual(s5.total_failures, 4)
            self.assertEqual(s5.alarms_triggered, 1)
            self.assertIn("[OK]", s5.format_alert())

            # Reload from disk confirms atomic persistence with no leftover .tmp files
            reloaded = tracker.load()
            self.assertEqual(reloaded, s5)
            tmp_files = [p for p in Path(tmp).iterdir() if p.suffix == ".tmp"]
            self.assertEqual(tmp_files, [])


class CronFreshnessSweepTest(unittest.TestCase):
    def test_mtime_json_jsonl_stale_missing_and_invalid(self) -> None:
        base_now = datetime(2027, 1, 1, 16, 0, 0, tzinfo=timezone.utc).timestamp()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # 1. Fresh mtime file
            mtime_file = root / "seeker88_status.log"
            mtime_file.write_text("ok\n", encoding="utf-8")
            os.utime(mtime_file, (base_now - 30.0, base_now - 30.0))

            # 2. Fresh JSON ISO-8601 nested field
            poller_file = root / "poller_heartbeat.json"
            poller_file.write_text(
                json.dumps({"heartbeat": {"updated_utc": "2027-01-01T15:59:00Z"}}),
                encoding="utf-8",
            )

            # 3. Stale JSONL last-line epoch timestamp
            price_file = root / "price_pull.jsonl"
            price_file.write_text(
                json.dumps({"ts": base_now - 90_000.0}) + "\n"
                + json.dumps({"ts": base_now - 10_000.0}) + "\n",
                encoding="utf-8",
            )

            # 4. Invalid JSON file
            bad_file = root / "corrupt.json"
            bad_file.write_text("{not-json", encoding="utf-8")

            specs = [
                CronWatchSpec("seeker88-status", str(mtime_file), max_age_s=120.0, mode="mtime"),
                CronWatchSpec(
                    "dashboard_intent_poller",
                    str(poller_file),
                    max_age_s=180.0,
                    mode="json_field",
                    timestamp_field="heartbeat.updated_utc",
                ),
                CronWatchSpec(
                    "price_pull",
                    str(price_file),
                    max_age_s=3600.0,
                    mode="jsonl_last_field",
                    timestamp_field="ts",
                ),
                CronWatchSpec("missing_job", str(root / "nope.json"), max_age_s=60.0),
                CronWatchSpec(
                    "corrupt_job",
                    str(bad_file),
                    max_age_s=60.0,
                    mode="json_field",
                    timestamp_field="ts",
                ),
            ]

            report = run_cron_freshness_sweep(specs, now_s=base_now)
            self.assertFalse(report.overall_ok)
            self.assertEqual(report.fresh_count, 2)
            self.assertEqual(report.stale_count, 1)
            self.assertEqual(report.missing_count, 1)
            self.assertEqual(report.invalid_count, 1)

            by_name = {r.name: r for r in report.results}
            self.assertEqual(by_name["seeker88-status"].status, "FRESH")
            self.assertEqual(by_name["dashboard_intent_poller"].status, "FRESH")
            self.assertAlmostEqual(by_name["dashboard_intent_poller"].age_s or 0.0, 60.0, places=3)
            self.assertEqual(by_name["price_pull"].status, "STALE")
            self.assertEqual(by_name["missing_job"].status, "MISSING")
            self.assertEqual(by_name["corrupt_job"].status, "INVALID")

            md = report.to_markdown()
            self.assertIn("STALE / ATTENTION REQUIRED", md)
            self.assertIn("| price_pull | STALE |", md)

    def test_all_fresh_report_is_ok(self) -> None:
        base_now = 1_700_000_500.0
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "ok.json"
            f.write_text(json.dumps({"ts": base_now - 5.0}), encoding="utf-8")
            res = check_cron_freshness(
                CronWatchSpec("ok_job", str(f), max_age_s=60.0, mode="json_field", timestamp_field="ts"),
                now_s=base_now,
            )
            self.assertEqual(res.status, "FRESH")
            report = run_cron_freshness_sweep(
                [CronWatchSpec("ok_job", str(f), max_age_s=60.0, mode="json_field", timestamp_field="ts")],
                now_s=base_now,
            )
            self.assertTrue(report.overall_ok)
            self.assertIn("ALL FRESH", report.to_markdown())


class ResolveSuiteGateLogTest(unittest.TestCase):
    def test_picks_newest_matching_sha_and_skips_empty_or_other_sha(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            logs = Path(tmp)
            # Wrong SHA (newer timestamp — must be ignored)
            (logs / "suite-gate-deadbee-20270101090000.log").write_text(
                "PASS ran=4561/4561 reconciled=True\n", encoding="utf-8"
            )
            # Older matching SHA
            (logs / "suite-gate-90cc349-20270101060000.log").write_text(
                "PASS ran=4561/4561 reconciled=True\n", encoding="utf-8"
            )
            # Empty redirected stdout file with newer timestamp — must be skipped!
            (logs / "suite-gate-90cc349-20270101070000.log").write_text("", encoding="utf-8")
            # Valid newer matching SHA
            newest = logs / "suite-gate-90cc349-20270101061557.log"
            newest.write_text(
                "PASS ran=4561/4561 skipped=13 reconciled=True exit=0\n", encoding="utf-8"
            )

            resolved = resolve_suite_gate_log(
                logs,
                "90cc34959db5df75c293b354d16a8a9f2f8cbef4",
                required_markers=("PASS", "reconciled=True"),
            )
            self.assertEqual(resolved.path, newest)
            self.assertEqual(resolved.matched_sha, "90cc349")
            self.assertEqual(resolved.timestamp_token, "20270101061557")
            self.assertEqual(resolved.matched_markers, ("PASS", "reconciled=True"))

    def test_raises_on_only_empty_file_or_missing_markers_or_bad_sha(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            logs = Path(tmp)
            (logs / "suite-gate-90cc349-20270101061557.log").write_text("", encoding="utf-8")

            with self.assertRaises(GateLogResolutionError) as ctx_empty:
                resolve_suite_gate_log(logs, "90cc349")
            self.assertIn("GATE_LOG_NOT_FOUND", str(ctx_empty.exception))
            self.assertIn("skipped undersized/empty", str(ctx_empty.exception))

            (logs / "suite-gate-90cc349-20270101061557.log").write_text(
                "started suite gate but crashed before verdict\n", encoding="utf-8"
            )
            with self.assertRaises(GateLogResolutionError) as ctx_markers:
                resolve_suite_gate_log(
                    logs, "90cc349", required_markers=("PASS", "reconciled=True")
                )
            self.assertIn("GATE_LOG_EVIDENCE_INCOMPLETE", str(ctx_markers.exception))

            with self.assertRaises(GateLogResolutionError) as ctx_sha:
                resolve_suite_gate_log(logs, "not-a-sha")
            self.assertIn("GATE_LOG_INVALID_SHA", str(ctx_sha.exception))


class OpsWatchCliTest(unittest.TestCase):
    def test_cli_demo_and_subcommands(self) -> None:
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            rc = main(["demo", "--json"])
        self.assertEqual(rc, 0)
        parsed = json.loads(buf.getvalue())
        self.assertTrue(parsed["alarmed"]["alarm_active"])
        self.assertFalse(parsed["cleared"]["alarm_active"])
        self.assertTrue(parsed["cron_sweep"]["overall_ok"])
        self.assertEqual(parsed["resolved_gate_log"]["matched_sha"], "90cc349")

        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "alarm.json"
            buf2 = io.StringIO()
            with mock.patch("sys.stdout", buf2):
                rc_fail = main(
                    [
                        "push-alarm",
                        "--state-file",
                        str(state_path),
                        "--threshold",
                        "1",
                        "--http-status",
                        "400",
                        "--response-body",
                        "bad payload",
                    ]
                )
            self.assertEqual(rc_fail, 1)
            self.assertIn("[ALARM]", buf2.getvalue())


if __name__ == "__main__":
    unittest.main()
