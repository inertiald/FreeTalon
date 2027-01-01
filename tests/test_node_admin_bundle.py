"""Hermetic unit tests for freetalon.fleet.node_admin (node-admin.v1 signed bundles)."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from freetalon.fleet.node_admin import (
    NodeAdminApplier,
    NodeAdminBundle,
    NodeAdminOperation,
    ReplayError,
    SignatureVerificationError,
    TargetMismatchError,
    ValidationError,
    build_framebuffer_capture_operation,
    build_ntp_config_operation,
    build_systemd_unit_operation,
    create_bundle,
    make_hmac_verifier,
    sign_bundle_hmac,
)


class TestNodeAdminBundle(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.root = self.tmp_path / "root"
        self.root.mkdir()
        self.state_path = self.tmp_path / "applied_state.json"
        self.secret = "test-fleet-root-secret-01"
        self.keyring = {"key-v1": self.secret, "key-v2": "test-fleet-root-secret-02"}
        self.cmds: list[list[str]] = []

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _applier(self, node_id: str = "node-9c2c") -> NodeAdminApplier:
        return NodeAdminApplier(
            node_id=node_id,
            verifier=make_hmac_verifier(self.keyring),
            state_path=self.state_path,
            root_dir=self.root,
            command_runner=lambda cmd: self.cmds.append(list(cmd)),
        )

    def test_signature_or_nothing_rejects_unsigned_and_tampered(self) -> None:
        bundle = create_bundle(
            bundle_id="2027.01.01-unsigned",
            sequence=1,
            operations=(build_ntp_config_operation(servers=("10.99.0.1",)),),
        )
        applier = self._applier()
        with self.assertRaises(SignatureVerificationError):
            applier.apply(bundle)
        self.assertFalse(self.state_path.exists())
        self.assertEqual(self.cmds, [])

        # Unknown key_id rejected.
        bad_key_bundle = sign_bundle_hmac(bundle, "other-secret", key_id="unknown-key")
        with self.assertRaises(SignatureVerificationError):
            applier.apply(bad_key_bundle)

        # Tampered operation after signing rejected before any write.
        signed = sign_bundle_hmac(bundle, self.secret, key_id="key-v1")
        raw = signed.to_dict()
        raw["operations"][0]["params"]["servers"] = ["10.99.0.99"]
        tampered = NodeAdminBundle.from_dict(raw)
        with self.assertRaises(SignatureVerificationError):
            applier.apply(tampered)
        self.assertFalse((self.root / "etc").exists())

    def test_monotonic_sequence_expiry_and_target_guards(self) -> None:
        op = build_ntp_config_operation(servers=("10.99.0.1",))
        b1 = sign_bundle_hmac(
            create_bundle(
                bundle_id="2027.01.01-seq-5",
                sequence=5,
                target_nodes=("node-9c2c",),
                issued_at_utc="2027-01-01T10:00:00Z",
                expires_at_utc="2027-01-01T12:00:00Z",
                operations=(op,),
            ),
            self.secret,
            key_id="key-v1",
        )
        # Wrong target node rejected.
        with self.assertRaises(TargetMismatchError):
            self._applier("node-other").apply(b1, now_utc=datetime(2027, 1, 1, 11, 0, tzinfo=timezone.utc))

        # Expired bundle rejected.
        with self.assertRaises(ValidationError):
            self._applier().apply(b1, now_utc=datetime(2027, 1, 1, 12, 1, tzinfo=timezone.utc))

        # Valid apply succeeds.
        applier = self._applier()
        res = applier.apply(b1, now_utc=datetime(2027, 1, 1, 11, 0, tzinfo=timezone.utc))
        self.assertEqual(res.sequence, 5)

        # Replaying same or lower sequence raises ReplayError.
        with self.assertRaises(ReplayError):
            applier.apply(b1, now_utc=datetime(2027, 1, 1, 11, 5, tzinfo=timezone.utc))
        b_lower = sign_bundle_hmac(
            create_bundle(bundle_id="2027.01.01-seq-4", sequence=4, operations=(op,)),
            self.secret,
            key_id="key-v1",
        )
        with self.assertRaises(ReplayError):
            applier.apply(b_lower)

    def test_leg1_ntp_config_timesyncd_and_chrony_plus_injection_rejection(self) -> None:
        b = sign_bundle_hmac(
            create_bundle(
                bundle_id="2027.01.01-ntp-leg2",
                sequence=1,
                operations=(
                    build_ntp_config_operation(
                        servers=("10.99.0.1", "ntp.internal"),
                        fallback_servers=("10.99.0.2",),
                        daemon="timesyncd",
                        filename="50-fleet.conf",
                    ),
                    build_ntp_config_operation(
                        servers=("10.99.0.1",),
                        daemon="chrony",
                        filename="50-fleet-chrony.conf",
                        reload_service=False,
                    ),
                ),
            ),
            self.secret,
            key_id="key-v1",
        )
        res = self._applier().apply(b)
        self.assertEqual(len(res.operations), 2)
        ts_file = self.root / "etc/systemd/timesyncd.conf.d/50-fleet.conf"
        ch_file = self.root / "etc/chrony/conf.d/50-fleet-chrony.conf"
        self.assertIn("NTP=10.99.0.1 ntp.internal", ts_file.read_text(encoding="utf-8"))
        self.assertIn("server 10.99.0.1 iburst", ch_file.read_text(encoding="utf-8"))
        self.assertEqual(self.cmds, [["systemctl", "restart", "systemd-timesyncd.service"]])

        # Path traversal and shell/newline injection rejected.
        with self.assertRaises(ValidationError):
            build_ntp_config_operation(servers=("10.99.0.1",), filename="../evil.conf")
        with self.assertRaises(ValidationError):
            build_ntp_config_operation(servers=("10.99.0.1; rm -rf /",))

    def test_leg2_systemd_unit_durable_pool_rpc_and_validation(self) -> None:
        unit_text = (
            "[Unit]\n"
            "Description=FreeTalon Pool RPC Durable Service\n"
            "After=network-online.target\n\n"
            "[Service]\n"
            "Type=simple\n"
            "ExecStart=/usr/local/bin/rpc-server --host 0.0.0.0 --port 50052\n"
            "Restart=always\n\n"
            "[Install]\n"
            "WantedBy=multi-user.target\n"
        )
        b = sign_bundle_hmac(
            create_bundle(
                bundle_id="2027.01.01-pool-rpc-unit",
                sequence=2,
                operations=(
                    build_systemd_unit_operation(
                        unit_name="freetalon-pool-rpc.service",
                        content=unit_text,
                        actions=("restart", "daemon-reload", "enable"),
                    ),
                ),
            ),
            self.keyring["key-v2"],
            key_id="key-v2",  # also verifies key rotation
        )
        self._applier().apply(b)
        unit_file = self.root / "etc/systemd/system/freetalon-pool-rpc.service"
        self.assertTrue(unit_file.exists())
        self.assertIn("ExecStart=/usr/local/bin/rpc-server", unit_file.read_text(encoding="utf-8"))
        # daemon-reload must always run before enable and restart.
        self.assertEqual(
            self.cmds,
            [
                ["systemctl", "daemon-reload"],
                ["systemctl", "enable", "freetalon-pool-rpc.service"],
                ["systemctl", "restart", "freetalon-pool-rpc.service"],
            ],
        )

        # Missing [Service] or path traversal rejected.
        with self.assertRaises(ValidationError):
            build_systemd_unit_operation(unit_name="bad.service", content="[Unit]\nDescription=No service\n")
        with self.assertRaises(ValidationError):
            build_systemd_unit_operation(unit_name="../etc/passwd", content=unit_text)

    def test_leg3_framebuffer_capture_and_fresh_capture_detail_reset(self) -> None:
        fb_dev = self.root / "dev/fb0"
        fb_dev.parent.mkdir(parents=True, exist_ok=True)
        fb_dev.write_bytes(b"FRAMEBUFFER_PAYLOAD_BYTES_1234567890")

        applier = self._applier()
        b1 = sign_bundle_hmac(
            create_bundle(
                bundle_id="2027.01.01-fb-cap-1",
                sequence=10,
                operations=(
                    build_framebuffer_capture_operation(
                        device="/dev/fb0", max_bytes=16, output_name="snap.raw"
                    ),
                ),
            ),
            self.secret,
            key_id="key-v1",
        )
        res1 = applier.apply(b1)
        self.assertIsNotNone(res1.capture_detail)
        assert res1.capture_detail is not None
        self.assertEqual(res1.capture_detail["bundle_id"], "2027.01.01-fb-cap-1")
        self.assertEqual(res1.capture_detail["bytes_captured"], 16)
        self.assertEqual(Path(res1.capture_detail["output_path"]).read_bytes(), b"FRAMEBUFFER_PAYLOAD_BYTES_1234567890"[:16])

        # Subsequent bundle WITHOUT a framebuffer_capture op MUST reset capture_detail to None
        # (prevents stale capture_detail from poisoning the next bundle's applied-detail).
        b2 = sign_bundle_hmac(
            create_bundle(
                bundle_id="2027.01.01-ntp-after-fb",
                sequence=11,
                operations=(build_ntp_config_operation(servers=("10.99.0.1",), reload_service=False),),
            ),
            self.secret,
            key_id="key-v1",
        )
        res2 = applier.apply(b2)
        self.assertIsNone(res2.capture_detail)
        persisted = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertIsNone(persisted["capture_detail"])
        self.assertEqual(persisted["last_bundle_id"], "2027.01.01-ntp-after-fb")

        # Invalid device rejected.
        with self.assertRaises(ValidationError):
            build_framebuffer_capture_operation(device="/etc/shadow")

    def test_cli_demo_and_verify_round_trip(self) -> None:
        env = dict(os.environ)
        repo_root = str(Path(__file__).resolve().parents[1])
        env["PYTHONPATH"] = repo_root + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        proc = subprocess.run(
            [sys.executable, "-W", "error", "-m", "freetalon.fleet.node_admin", "demo"],
            capture_output=True,
            text=True,
            check=True,
            env=env,
        )
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(len(payload["result"]["operations"]), 3)
        self.assertIsNotNone(payload["result"]["capture_detail"])

        # Verify subcommand round-trip.
        signed = sign_bundle_hmac(
            create_bundle(
                bundle_id="2027.01.01-cli-verify",
                sequence=1,
                operations=(build_ntp_config_operation(servers=("10.99.0.1",)),),
            ),
            self.secret,
            key_id="key-v1",
        )
        bundle_file = self.tmp_path / "signed.json"
        bundle_file.write_text(json.dumps(signed.to_dict()), encoding="utf-8")
        env["FT_TEST_SIGNING_SECRET"] = self.secret
        proc2 = subprocess.run(
            [
                sys.executable, "-W", "error", "-m", "freetalon.fleet.node_admin",
                "verify", "--bundle", str(bundle_file), "--key-id", "key-v1",
                "--secret-env", "FT_TEST_SIGNING_SECRET",
            ],
            capture_output=True,
            text=True,
            check=True,
            env=env,
        )
        out2 = json.loads(proc2.stdout)
        self.assertTrue(out2["verified"])
        self.assertEqual(out2["bundle_id"], "2027.01.01-cli-verify")


if __name__ == "__main__":
    unittest.main()
