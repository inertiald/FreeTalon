"""Hermetic unit tests for freetalon.fleet.root_escalation."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch

from freetalon.fleet.root_escalation import (
    CLOSED_NODE_ADMIN_OPS,
    EscalationError,
    NeedStatus,
    RAW_SHELL_OP,
    RootEscalationRouter,
    RootEscalationStore,
    TrustMode,
    TrustPolicy,
    detect_permission_failure,
    main,
    run_demo,
)


class RootEscalationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="test-root-esc-")
        self.state_dir = Path(self._td.name)
        self.store = RootEscalationStore(self.state_dir)
        self.router = RootEscalationRouter(self.store)

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_root_yolo_requires_explicit_red_acknowledgment_and_badge(self) -> None:
        with self.assertRaises(EscalationError):
            TrustPolicy(mode=TrustMode.ROOT_YOLO, yolo_acknowledged=False)

        with self.assertRaises(EscalationError):
            self.router.set_trust_mode(TrustMode.ROOT_YOLO, acknowledge_red_warning=False)

        pol = self.router.set_trust_mode(
            TrustMode.ROOT_YOLO,
            acknowledge_red_warning=True,
            updated_by="operator",
            now_s=1000.0,
        )
        badge = pol.ui_badge()
        self.assertEqual(badge.level, "RED_DANGER")
        self.assertTrue(badge.is_red_setting)
        self.assertIn("ROOT YOLO", badge.label)

        # Persisted atomically with 0600 permissions and survives reload.
        mode_bits = stat.S_IMODE(os.stat(self.store.state_path).st_mode)
        self.assertEqual(mode_bits, 0o600)
        reloaded = RootEscalationStore(self.state_dir).get_policy()
        self.assertEqual(reloaded.mode, TrustMode.ROOT_YOLO)
        self.assertTrue(reloaded.yolo_acknowledged)

    def test_surface_only_default_queues_non_blockingly_and_blocks_secrets(self) -> None:
        self.assertEqual(self.router.get_policy().mode, TrustMode.SURFACE_ONLY)
        self.assertFalse(self.router.get_policy().ui_badge().is_red_setting)

        dec = self.router.submit_need(
            job_id="job-1",
            node_id="node-01",
            op_kind="ntp_config",
            reason="Clock drift > 1s",
            payload={"servers": ["10.50.0.1"]},
            now_s=100.0,
        )
        self.assertEqual(dec.action, "surfaced")
        self.assertFalse(dec.red_warning)
        self.assertEqual(dec.request.status, NeedStatus.SURFACED)
        self.assertEqual(len(self.router.list_surfaced()), 1)

        # Secret-bearing payloads are rejected cleanly.
        with self.assertRaises(EscalationError):
            self.router.submit_need(
                job_id="job-2",
                node_id="node-01",
                op_kind="ntp_config",
                reason="Bad payload",
                payload={"nested": {"api_key": "should-never-store"}},
            )

    def test_allowlisted_ops_auto_authorizes_subset_and_surfaces_others(self) -> None:
        with self.assertRaises(EscalationError):
            self.router.set_trust_mode(
                TrustMode.ALLOWLISTED_OPS,
                allowlisted_ops=["raw_shell"],
            )

        self.router.set_trust_mode(
            TrustMode.ALLOWLISTED_OPS,
            allowlisted_ops=["ntp_config", "framebuffer_capture"],
        )
        d_ok = self.router.submit_need(
            job_id="job-10",
            node_id="node-02",
            op_kind="ntp_config",
            reason="Sync fleet NTP",
        )
        d_other = self.router.submit_need(
            job_id="job-11",
            node_id="node-02",
            op_kind="systemd_unit",
            reason="Install service unit",
        )
        self.assertEqual(d_ok.action, "auto_authorize_bundle")
        self.assertEqual(d_ok.request.status, NeedStatus.AUTO_AUTHORIZED)
        self.assertFalse(d_ok.red_warning)

        self.assertEqual(d_other.action, "surfaced")
        self.assertEqual(d_other.request.status, NeedStatus.SURFACED)
        self.assertEqual([r.request_id for r in self.router.list_surfaced()], [d_other.request.request_id])

    def test_signed_auto_allows_closed_ops_but_surfaces_raw_shell(self) -> None:
        self.router.set_trust_mode(TrustMode.SIGNED_AUTO)
        for op in sorted(CLOSED_NODE_ADMIN_OPS):
            dec = self.router.submit_need(
                job_id=f"job-{op}",
                node_id="node-03",
                op_kind=op,
                reason=f"Need {op}",
            )
            self.assertEqual(dec.action, "auto_authorize_bundle")
            self.assertFalse(dec.red_warning)

        raw_dec = self.router.submit_need(
            job_id="job-raw",
            node_id="node-03",
            op_kind=RAW_SHELL_OP,
            reason="Arbitrary shell command",
        )
        self.assertEqual(raw_dec.action, "surfaced")
        self.assertEqual(raw_dec.request.status, NeedStatus.SURFACED)

    def test_root_yolo_auto_authorizes_raw_shell_with_red_warning_and_audit(self) -> None:
        self.router.set_trust_mode(TrustMode.ROOT_YOLO, acknowledge_red_warning=True, now_s=50.0)
        dec = self.router.submit_need(
            job_id="job-yolo",
            node_id="node-04",
            op_kind=RAW_SHELL_OP,
            reason="Emergency hardware probe",
            now_s=55.0,
        )
        self.assertEqual(dec.action, "auto_authorize_bundle")
        self.assertTrue(dec.red_warning)
        self.assertEqual(dec.request.status, NeedStatus.AUTO_AUTHORIZED)

        audit = self.store.read_audit()
        self.assertEqual([e["event"] for e in audit], ["policy_updated", "need_submitted"])
        self.assertTrue(audit[0]["is_red_setting"])
        self.assertTrue(audit[1]["red_warning"])

    def test_inbox_resolution_and_bundle_application_lifecycle(self) -> None:
        d1 = self.router.submit_need(
            job_id="job-a",
            node_id="node-05",
            op_kind="systemd_unit",
            reason="Install unit",
            request_id="req-approve",
        )
        d2 = self.router.submit_need(
            job_id="job-b",
            node_id="node-05",
            op_kind="systemd_unit",
            reason="No longer needed",
            request_id="req-dismiss",
        )
        # Cannot mark applied before approval.
        with self.assertRaises(EscalationError):
            self.router.mark_applied(d1.request.request_id, bundle_id="2027.01.01-u1")

        approved = self.router.resolve_need(d1.request.request_id, decision="approve", actor="pat")
        self.assertEqual(approved.status, NeedStatus.USER_APPROVED)

        applied = self.router.mark_applied(d1.request.request_id, bundle_id="2027.01.01-u1")
        self.assertEqual(applied.status, NeedStatus.APPLIED)
        self.assertEqual(applied.bundle_id, "2027.01.01-u1")

        dismissed = self.router.resolve_need(d2.request.request_id, decision="dismiss", actor="pat")
        self.assertEqual(dismissed.status, NeedStatus.USER_DISMISSED)
        self.assertEqual(self.router.list_surfaced(), [])

        # Double resolution is rejected.
        with self.assertRaises(EscalationError):
            self.router.resolve_need(d2.request.request_id, decision="approve")

    def test_detect_permission_failure_positives_and_negatives(self) -> None:
        for sample in (
            "PermissionError: [Errno 13] Permission denied: '/etc/systemd/system/foo.service'",
            "Failed to write: EACCES",
            "chmod: changing permissions: Operation not permitted",
            "sudo: a password is required",
            "Interactive authentication required.",
        ):
            sig = detect_permission_failure(1, sample)
            self.assertTrue(sig.detected, f"Expected detection for {sample!r}")
            self.assertTrue(sig.matched_rule)

        self.assertFalse(detect_permission_failure(0, "Permission denied").detected)
        self.assertFalse(detect_permission_failure(1, "ModuleNotFoundError: No module named foo").detected)
        self.assertFalse(detect_permission_failure(1, "").detected)

    def test_cli_demo_and_state_roundtrip(self) -> None:
        summary = run_demo()
        self.assertEqual(summary["surface_only_action"], "surfaced")
        self.assertEqual(summary["allowlisted_action"], "auto_authorize_bundle")
        self.assertEqual(summary["signed_auto_raw_shell_action"], "surfaced")
        self.assertEqual(summary["root_yolo_action"], "auto_authorize_bundle")
        self.assertTrue(summary["root_yolo_red_warning"])
        self.assertEqual(summary["inbox_count"], 2)

        buf = io.StringIO()
        with patch("sys.stdout", buf):
            rc = main(["--json", "demo"])
        self.assertEqual(rc, 0)
        parsed = json.loads(buf.getvalue())
        self.assertEqual(parsed["root_yolo_action"], "auto_authorize_bundle")

        # State-dir CLI roundtrip: submit -> inbox -> resolve
        buf2 = io.StringIO()
        with patch("sys.stdout", buf2):
            rc2 = main(
                [
                    "--state-dir",
                    str(self.state_dir),
                    "--json",
                    "submit",
                    "--job-id",
                    "cli-job",
                    "--node-id",
                    "node-cli",
                    "--op-kind",
                    "ntp_config",
                    "--reason",
                    "CLI test",
                ]
            )
        self.assertEqual(rc2, 0)
        req_id = json.loads(buf2.getvalue())["request"]["request_id"]

        buf3 = io.StringIO()
        with patch("sys.stdout", buf3):
            rc3 = main(["--state-dir", str(self.state_dir), "--json", "resolve", req_id, "approve"])
        self.assertEqual(rc3, 0)
        self.assertEqual(json.loads(buf3.getvalue())["status"], "user_approved")


if __name__ == "__main__":
    unittest.main()
