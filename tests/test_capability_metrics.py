"""Unit tests for capability-metric instrumentation."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from freetalon.orchestrator.capability_metrics import (
    compute_capability_report,
    inspect_run_directory,
    record_unplanned_intervention,
)


class CapabilityMetricsTest(unittest.TestCase):
    def test_missing_or_empty_runs_dir(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            empty = Path(td) / "runs"
            report = compute_capability_report(empty)
            self.assertEqual(report.runs_analyzed, 0)
            self.assertIsNone(report.unplanned_per_100_project_hours)

            empty.mkdir()
            report2 = compute_capability_report(empty)
            self.assertEqual(report2.runs_analyzed, 0)
            self.assertIsNone(report2.unplanned_per_100_project_hours)

    def test_clean_autonomous_run_with_planned_cliff_edge_gate_counts_zero_unplanned(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td) / "run-20270101T000000Z-aaa111"
            (rdir / "gates").mkdir(parents=True)
            (rdir / "gates" / "gate-publish.json").write_text(
                json.dumps({"action": "publish", "status": "approved"}),
                encoding="utf-8",
            )
            (rdir / "run_state.json").write_text(
                json.dumps({
                    "status": "completed",
                    "started_at": "2027-01-01T00:00:00Z",
                    "finished_at": "2027-01-01T02:00:00Z",
                }),
                encoding="utf-8",
            )
            rec = inspect_run_directory(rdir)
            self.assertAlmostEqual(rec.project_hours, 2.0, places=6)
            self.assertEqual(rec.unplanned_interventions, 0)
            self.assertEqual(rec.planned_gate_requests, 1)

    def test_unplanned_escalation_and_explicit_records_aggregate_per_100_hours(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)

            # Run 1: 4.0 hours, clean autonomous completion
            r1 = base / "run-001"
            r1.mkdir()
            (r1 / "run_state.json").write_text(
                json.dumps({"status": "completed", "duration_seconds": 4 * 3600}),
                encoding="utf-8",
            )

            # Run 2: 1.0 hour, escalated via operator_message.md + 1 explicit manual intervention
            r2 = base / "run-002"
            r2.mkdir()
            (r2 / "run_state.json").write_text(
                json.dumps({"status": "escalated", "duration_seconds": 3600}),
                encoding="utf-8",
            )
            (r2 / "operator_message.md").write_text("Needs operator help\n", encoding="utf-8")
            record_unplanned_intervention(r2, "manual restart of stalled worker", kind="ops_restart")

            report = compute_capability_report(base)
            self.assertEqual(report.runs_analyzed, 2)
            self.assertAlmostEqual(report.total_project_hours, 5.0, places=6)
            self.assertEqual(report.total_unplanned_interventions, 2)
            # 2 unplanned / 5.0 hours * 100 = 40.0 per 100 project-hours
            self.assertAlmostEqual(report.unplanned_per_100_project_hours, 40.0, places=4)
            self.assertIn("40.00", report.to_markdown())
            self.assertEqual(report.to_dict()["unplanned_per_100_project_hours"], 40.0)


if __name__ == "__main__":
    unittest.main()
