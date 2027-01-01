"""Hermetic unit tests for freetalon.runtime (INTAKE #23 & #24)."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from freetalon.runtime import (
    CheckResult,
    DeclaredCheck,
    ProjectRuntime,
    ProjectSpec,
    ProjectStateStore,
    RetryPolicy,
    RunOutcome,
    RunStatus,
    compute_payload_sha256,
    run_demo,
)
from freetalon.runtime.__main__ import main as cli_main


def _make_completeness_check(min_ratio: float = 0.95) -> DeclaredCheck:
    def _eval(outcome: RunOutcome) -> CheckResult:
        ratio = (
            outcome.records_collected / outcome.records_expected
            if outcome.records_expected > 0
            else 1.0
        )
        return CheckResult(
            name="completeness",
            passed=ratio >= min_ratio,
            detail=f"{outcome.records_collected}/{outcome.records_expected}",
            retryable=True,
            metrics={"ratio": ratio},
        )

    return DeclaredCheck(name="completeness", evaluator=_eval)


class TestProjectRuntime(unittest.TestCase):
    def test_restart_surviving_schedule_and_provenance_stamp(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            calls = []

            def worker() -> RunOutcome:
                calls.append(1)
                return RunOutcome(
                    ok=True,
                    source_kind="self-collected",
                    records_collected=24,
                    records_expected=24,
                    payload={"rows": [1, 2, 3]},
                    inputs_summary={"window": "2027-01-01"},
                )

            spec = ProjectSpec(
                project_id="collector-a",
                schedule_interval_s=3600.0,
                worker=worker,
                declared_checks=(_make_completeness_check(0.95),),
            )
            rt1 = ProjectRuntime(ProjectStateStore(state_path), specs=[spec])
            recs = rt1.tick(now=1000.0)
            self.assertEqual(len(recs), 1)
            self.assertEqual(recs[0].status, RunStatus.COMPLETED.value)
            self.assertIsNotNone(recs[0].provenance)
            assert recs[0].provenance is not None
            self.assertTrue(recs[0].provenance.checks_passed)
            self.assertEqual(
                recs[0].provenance.output_sha256,
                compute_payload_sha256({"rows": [1, 2, 3]}),
            )

            # Simulate full process restart: new runtime reads durable state from disk.
            rt2 = ProjectRuntime(ProjectStateStore(state_path), specs=[spec])
            # Not due yet at t=2000 (< 4600)
            self.assertEqual(rt2.tick(now=2000.0), [])
            self.assertEqual(len(calls), 1)
            # Due again at t=4600
            recs2 = rt2.tick(now=4600.0)
            self.assertEqual(len(recs2), 1)
            self.assertEqual(recs2[0].status, RunStatus.COMPLETED.value)
            self.assertEqual(len(calls), 2)

    def test_bounded_retry_backoff_and_honest_escalation_on_stall(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"

            def stalled_worker() -> RunOutcome:
                return RunOutcome(
                    ok=False,
                    error="TimeoutError: upstream stalled",
                    retryable=True,
                )

            spec = ProjectSpec(
                project_id="collector-stall",
                schedule_interval_s=3600.0,
                worker=stalled_worker,
                retry_policy=RetryPolicy(
                    max_attempts=3, base_backoff_s=60.0, backoff_multiplier=2.0
                ),
            )
            rt = ProjectRuntime(ProjectStateStore(state_path), specs=[spec])

            r1 = rt.tick(now=100.0)[0]
            self.assertEqual(r1.status, RunStatus.FAILED_EXECUTION.value)
            self.assertEqual(rt.get_state("collector-stall").next_due_at, 160.0)

            r2 = rt.tick(now=160.0)[0]
            self.assertEqual(r2.status, RunStatus.FAILED_EXECUTION.value)
            self.assertEqual(rt.get_state("collector-stall").next_due_at, 280.0)

            r3 = rt.tick(now=280.0)[0]
            self.assertEqual(r3.status, RunStatus.ESCALATED.value)
            st = rt.get_state("collector-stall")
            self.assertEqual(st.total_escalations, 1)
            self.assertEqual(len(st.open_escalations), 1)
            self.assertEqual(st.open_escalations[0].reason, "EXECUTION_RETRIES_EXHAUSTED")
            # Next due advances by full schedule_interval_s after escalation
            self.assertEqual(st.next_due_at, 280.0 + 3600.0)

    def test_no_blending_provenance_policy_escalates_immediately(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"

            def blended_worker() -> RunOutcome:
                return RunOutcome(
                    ok=True,
                    source_kind="yahoo-gap-fill",
                    records_collected=24,
                    records_expected=24,
                    payload={"rows": 24},
                )

            spec = ProjectSpec(
                project_id="collector-pure",
                schedule_interval_s=3600.0,
                worker=blended_worker,
                retry_policy=RetryPolicy(max_attempts=3),
                allowed_source_kinds=("self-collected",),
            )
            rt = ProjectRuntime(ProjectStateStore(state_path), specs=[spec])
            rec = rt.tick(now=500.0)[0]
            # Non-retryable provenance policy violation escalates on attempt 1!
            self.assertEqual(rec.status, RunStatus.ESCALATED.value)
            assert rec.provenance is not None
            self.assertFalse(rec.provenance.checks_passed)
            st = rt.get_state("collector-pure")
            self.assertEqual(st.open_escalations[0].reason, "DECLARED_CHECK_POLICY_VIOLATION")
            self.assertIn("no blending", st.open_escalations[0].detail)

    def test_orphan_in_flight_crash_recovery_on_restart(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            store = ProjectStateStore(state_path)

            def ok_worker() -> RunOutcome:
                return RunOutcome(
                    ok=True,
                    source_kind="self-collected",
                    records_collected=10,
                    records_expected=10,
                    payload={"ok": True},
                )

            spec = ProjectSpec(
                project_id="collector-crash",
                schedule_interval_s=3600.0,
                worker=ok_worker,
                retry_policy=RetryPolicy(max_attempts=3, base_backoff_s=30.0),
            )
            rt1 = ProjectRuntime(store, specs=[spec])
            # Simulate a mid-run hard kill by persisting an orphaned in_flight_run_id
            st = rt1.get_state("collector-crash")
            st.in_flight_run_id = "orphan-run-001"
            st.in_flight_started_at = 900.0
            store.save_all({"collector-crash": st})

            # Restart runtime and tick at t=1000.0
            rt2 = ProjectRuntime(store, specs=[spec])
            recs = rt2.tick(now=1000.0)
            # First tick recovers the orphan and schedules backoff at t=1030.0 (not immediately re-run)
            self.assertEqual(len(recs), 1)
            self.assertEqual(recs[0].status, RunStatus.RECOVERED_INTERRUPTED.value)
            self.assertEqual(recs[0].run_id, "orphan-run-001")
            self.assertIsNone(rt2.get_state("collector-crash").in_flight_run_id)
            self.assertEqual(rt2.get_state("collector-crash").next_due_at, 1030.0)

            # At t=1030.0 it automatically resumes and succeeds, clearing failure streak
            recs2 = rt2.tick(now=1030.0)
            self.assertEqual(len(recs2), 1)
            self.assertEqual(recs2[0].status, RunStatus.COMPLETED.value)
            self.assertEqual(rt2.get_state("collector-crash").consecutive_failures, 0)

    def test_declared_check_completeness_failure_retries_then_recovers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            outcomes = [
                RunOutcome(
                    ok=True,
                    source_kind="self-collected",
                    records_collected=10,
                    records_expected=24,
                    payload={"rows": 10},
                ),
                RunOutcome(
                    ok=True,
                    source_kind="self-collected",
                    records_collected=24,
                    records_expected=24,
                    payload={"rows": 24},
                ),
            ]
            idx = {"i": 0}

            def worker() -> RunOutcome:
                out = outcomes[idx["i"]]
                idx["i"] += 1
                return out

            spec = ProjectSpec(
                project_id="collector-partial",
                schedule_interval_s=3600.0,
                worker=worker,
                retry_policy=RetryPolicy(max_attempts=3, base_backoff_s=15.0),
                declared_checks=(_make_completeness_check(0.95),),
            )
            rt = ProjectRuntime(ProjectStateStore(state_path), specs=[spec])
            r1 = rt.tick(now=100.0)[0]
            self.assertEqual(r1.status, RunStatus.FAILED_CHECK.value)
            self.assertEqual(rt.get_state("collector-partial").next_due_at, 115.0)

            r2 = rt.tick(now=115.0)[0]
            self.assertEqual(r2.status, RunStatus.COMPLETED.value)
            self.assertEqual(rt.get_state("collector-partial").consecutive_failures, 0)

    def test_interventions_and_escalation_acknowledgment(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"

            def bad_worker() -> RunOutcome:
                raise RuntimeError("boom")

            spec = ProjectSpec(
                project_id="tenant-ops",
                schedule_interval_s=600.0,
                worker=bad_worker,
                retry_policy=RetryPolicy(max_attempts=1),
            )
            rt = ProjectRuntime(ProjectStateStore(state_path), specs=[spec])
            r1 = rt.tick(now=10.0)[0]
            self.assertEqual(r1.status, RunStatus.ESCALATED.value)
            esc_id = rt.get_state("tenant-ops").open_escalations[0].escalation_id

            rt.record_intervention(
                "tenant-ops",
                planned=False,
                actor="operator",
                summary="restarted upstream credential",
                now=20.0,
            )
            self.assertTrue(rt.acknowledge_escalation("tenant-ops", esc_id))
            self.assertFalse(rt.acknowledge_escalation("tenant-ops", esc_id))

            snap = rt.summary()["projects"]["tenant-ops"]
            self.assertEqual(snap["open_unacknowledged_escalations"], 0)
            self.assertEqual(snap["unplanned_interventions"], 1)

    def test_cli_demo_and_status(self) -> None:
        demo_out = run_demo()
        statuses = [r["status"] for r in demo_out["runs"]]
        self.assertEqual(
            statuses,
            [
                RunStatus.FAILED_EXECUTION.value,
                RunStatus.COMPLETED.value,
                RunStatus.ESCALATED.value,
            ],
        )

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main(["demo", "--json"])
        self.assertEqual(rc, 0)
        parsed = json.loads(buf.getvalue())
        self.assertIn("collector-demo", parsed["summary"]["projects"])

        with tempfile.TemporaryDirectory() as tmp:
            st_file = Path(tmp) / "state.json"
            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = cli_main(["status", "--state", str(st_file), "--json"])
            self.assertEqual(rc2, 0)
            self.assertEqual(json.loads(buf2.getvalue()), {})


if __name__ == "__main__":
    unittest.main()
