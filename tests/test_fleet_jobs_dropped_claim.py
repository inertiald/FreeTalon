"""Hermetic end-to-end tests for dropped-response fleet-jobs claim recovery.

Pins the 2026-12-28 ``BOARD.md`` §6 INTAKE verification remainder:
reproducing a processed-but-unacknowledged ``/claim`` (real TCP socket
close -> ``http.client.RemoteDisconnected``) against the landed slice-6
lease + fencing machinery in ``freetalon.orchestrator.fleet_jobs``.
"""
from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from scripts.verify_dropped_claim_recovery import (
    DroppedClaimHarnessServer,
    _expect_remote_disconnected,
    _http_post_json,
    main as verify_main,
    run_dropped_claim_verification,
)


class DroppedClaimRecoveryTests(unittest.TestCase):
    def test_full_verification_suite_reports_cured(self) -> None:
        report = run_dropped_claim_verification()
        self.assertEqual(report.verdict, "CURED")
        self.assertEqual(len(report.scenarios), 4)
        for sc in report.scenarios:
            self.assertTrue(sc.passed, f"Scenario failed: {sc.name} -> {sc.evidence}")

    def test_drop_response_actually_commits_claim_and_raises_remote_disconnected(self) -> None:
        now = 1_800_000_000.0
        with tempfile.TemporaryDirectory(prefix="ft-drop-unit-") as td:
            with DroppedClaimHarnessServer(Path(td), clock=lambda: now) as srv:
                job_id = "r--n1--0"
                srv.enqueue_job(run_id="r", job_id=job_id, node="n1", retryable=True)
                srv.arm_drop_response(job_id, count=1)

                err = _expect_remote_disconnected(f"{srv.base_url}/claim", {"node": "n1"})
                self.assertIn("RemoteDisconnected", err)
                # Server really committed the claim before dropping the socket.
                self.assertFalse((srv.root / "queue" / "pending" / job_id).exists())
                claimed_json = srv.root / "queue" / "claimed" / job_id / "claimed.json"
                self.assertTrue(claimed_json.is_file())
                rec = json.loads(claimed_json.read_text(encoding="utf-8"))
                self.assertEqual(rec["node"], "n1")
                self.assertEqual(rec["attempt"], 1)
                self.assertEqual(rec["lease_expires_at"], now + 180.0)

    def test_live_lease_not_requeued_before_expiry(self) -> None:
        now_box = [1_800_000_000.0]
        with tempfile.TemporaryDirectory(prefix="ft-drop-live-") as td:
            with DroppedClaimHarnessServer(Path(td), clock=lambda: now_box[0]) as srv:
                job_id = "r--n1--0"
                srv.set_node_seen("n1", now_box[0])
                srv.enqueue_job(run_id="r", job_id=job_id, node="n1", retryable=True)
                srv.arm_drop_response(job_id, count=1)
                _expect_remote_disconnected(f"{srv.base_url}/claim", {"node": "n1"})

                # 1 second before lease expiry: sweeper must not touch it.
                actions = srv.dispatcher.sweep_expired(now=now_box[0] + 179.0)
                self.assertEqual(actions, [])
                self.assertTrue((srv.root / "queue" / "claimed" / job_id).is_dir())

    def test_heartbeat_extends_lease_and_fences_stale_attempt(self) -> None:
        now_box = [1_800_000_000.0]
        with tempfile.TemporaryDirectory(prefix="ft-drop-hb-") as td:
            with DroppedClaimHarnessServer(Path(td), clock=lambda: now_box[0]) as srv:
                job_id = "r--n1--0"
                srv.set_node_seen("n1", now_box[0])
                srv.enqueue_job(run_id="r", job_id=job_id, node="n1", retryable=True)
                srv.arm_drop_response(job_id, count=1)
                _expect_remote_disconnected(f"{srv.base_url}/claim", {"node": "n1"})

                # Expire attempt 1 -> requeue -> reclaim as attempt 2.
                now_box[0] += 181.0
                srv.set_node_seen("n1", now_box[0] - 1.0)
                srv.dispatcher.sweep_expired(now=now_box[0])
                st, body = _http_post_json(f"{srv.base_url}/claim", {"node": "n1"})
                self.assertEqual(st, 200)
                self.assertEqual(body["claim"]["attempt"], 2)

                # Attempt-2 heartbeat extends lease; attempt-1 heartbeat returns 409.
                now_box[0] += 100.0
                st_hb2, body_hb2 = _http_post_json(
                    f"{srv.base_url}/heartbeat", {"job_id": job_id, "attempt": 2}
                )
                self.assertEqual(st_hb2, 200)
                self.assertEqual(body_hb2["claim"]["lease_expires_at"], now_box[0] + 180.0)

                st_hb1, body_hb1 = _http_post_json(
                    f"{srv.base_url}/heartbeat", {"job_id": job_id, "attempt": 1}
                )
                self.assertEqual(st_hb1, 409)
                self.assertIn("STALE-ATTEMPT", body_hb1["error"])

    def test_stale_fail_post_is_fenced_and_does_not_overwrite_attempt2(self) -> None:
        now_box = [1_800_000_000.0]
        with tempfile.TemporaryDirectory(prefix="ft-drop-fail-") as td:
            with DroppedClaimHarnessServer(Path(td), clock=lambda: now_box[0]) as srv:
                job_id = "r--n1--0"
                srv.set_node_seen("n1", now_box[0])
                srv.enqueue_job(run_id="r", job_id=job_id, node="n1", retryable=True)
                srv.arm_drop_response(job_id, count=1)
                _expect_remote_disconnected(f"{srv.base_url}/claim", {"node": "n1"})

                now_box[0] += 181.0
                srv.set_node_seen("n1", now_box[0] - 1.0)
                srv.dispatcher.sweep_expired(now=now_box[0])
                _http_post_json(f"{srv.base_url}/claim", {"node": "n1"})

                st_fail1, body_fail1 = _http_post_json(
                    f"{srv.base_url}/fail", {"job_id": job_id, "attempt": 1, "node": "n1"}
                )
                self.assertEqual(st_fail1, 409)
                self.assertIn("STALE-ATTEMPT", body_fail1["error"])
                # Job remains claimed at attempt 2, unaffected by stale fail.
                self.assertTrue((srv.root / "queue" / "claimed" / job_id).is_dir())

    def test_cli_json_output_and_exit_code(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = verify_main(["--json", "--lease-s", "60"])
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["verdict"], "CURED")
        self.assertEqual(payload["passed"], 4)
        self.assertEqual(payload["total"], 4)
        self.assertEqual(payload["lease_duration_s"], 60.0)


if __name__ == "__main__":
    unittest.main()
