"""Root-channel Slice 0 bridge tests (design 2026-12-29 SS2.4/SS4).

Covered: (1) the console refuses a bundle whose manifest kind is
present and not "files", and a files bundle carrying steps; (2) the
console's admin_ops capability is a pure function of ADMIN_OPS +
CONSOLE_VERSION and rides the fleet report; (3) FleetStore whitelists
admin_ops in reports (metrics/hardware precedent); (4) build_bundle
passes the new optional manifest fields through with publish-time
validation, without emitting any admin bundle by default; (5) the
canonical-copy pin: the repo console is canonical, the provisioning-
served copy carries the same Slice 0 markers (checked when present).
"""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from freetalon.pairing.updates import (
    FleetStore,
    InvalidBundle,
    build_bundle,
    canonical_manifest_bytes,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
CONSOLE_PATH = REPO_ROOT / "freetalon" / "pairing" / "node_console.py"
PROVISIONING_CONSOLE = Path(
    os.environ.get(
        "FREETALON_PROVISIONING_CONSOLE",
        "/home/seeker/freetalon-workspace/provisioning/http/console/node_console.py",
    )
)
MACHINE = "380ba450743e4e1eab75b10c222f892d"
SSH_KEYGEN = shutil.which("ssh-keygen")


def _load_console():
    spec = importlib.util.spec_from_file_location(
        "node_console_slice0", CONSOLE_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _bundle(console, manifest_extra):
    data = b"hello\n"
    manifest = {
        "version": "2099.01.01-1",
        "machine_id": MACHINE,
        "files": [{
            "name": "payload", "path": "/etc/freetalon/payload.txt",
            "sha256": hashlib.sha256(data).hexdigest(), "size": len(data),
        }],
    }
    manifest.update(manifest_extra)
    return {
        "manifest": manifest,
        "manifest_canonical": json.dumps(
            manifest, sort_keys=True, separators=(",", ":")),
        "signature": "dummy",
        "files": {"payload": base64.b64encode(data).decode("ascii")},
    }


class ConsoleKindRefusalTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        tmp = Path(self._tmp.name)
        env = {
            "FREETALON_VAR": str(tmp / "var"),
            "FREETALON_ETC": str(tmp / "etc"),
            "FREETALON_APPLY": "0",
            "FREETALON_MACHINE_ID": MACHINE,
        }
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.console = _load_console()
        # Signature verification is a different check; stub it so the
        # kind refusal (which precedes it) is what these tests price.
        self.console._verify_signature = lambda *a, **k: None

    def test_unknown_kind_refused(self) -> None:
        # Slice 1 supersedes the Slice 0 expectation for this shape:
        # node-admin is now an UNDERSTOOD kind, so an empty-steps,
        # admin_id-less node-admin bundle is refused by the admin
        # shape validation instead of the kind refusal. Unknown kinds
        # are still refused as not understood (next test).
        with self.assertRaises(ValueError) as ctx:
            self.console.verify_update_bundle(
                _bundle(self.console, {"kind": "node-admin", "steps": []}))
        self.assertIn("valid admin_id", str(ctx.exception))

    def test_arbitrary_kind_refused(self) -> None:
        with self.assertRaises(ValueError) as ctx:
            self.console.verify_update_bundle(
                _bundle(self.console, {"kind": "frobnicate"}))
        self.assertIn("kind is not understood", str(ctx.exception))

    def test_files_kind_accepted(self) -> None:
        manifest, files = self.console.verify_update_bundle(
            _bundle(self.console, {"kind": "files"}))
        self.assertEqual(manifest["kind"], "files")
        self.assertEqual(files["payload"], b"hello\n")

    def test_absent_kind_accepted(self) -> None:
        manifest, _files = self.console.verify_update_bundle(
            _bundle(self.console, {}))
        self.assertNotIn("kind", manifest)

    def test_files_bundle_with_steps_refused(self) -> None:
        with self.assertRaises(ValueError) as ctx:
            self.console.verify_update_bundle(_bundle(
                self.console,
                {"kind": "files", "steps": [{"op": "set-flag"}]}))
        self.assertIn("must not carry steps", str(ctx.exception))

    def test_admin_ops_pure_function_of_version(self) -> None:
        # Slice 1 populated the table (four state ops at 3.30);
        # Slice 3 (2026-12-30) supersedes the capture absence: the
        # action op lands at 3.32 and is now advertised.
        self.assertEqual(self.console.ADMIN_OPS, {
            "install-dropin": "3.30", "install-unit": "3.30",
            "set-flag": "3.30", "enable-linger": "3.30",
            "capture-framebuffer": "3.32"})
        self.assertEqual(self.console.admin_ops(), [
            "capture-framebuffer", "enable-linger", "install-dropin",
            "install-unit", "set-flag"])
        with mock.patch.dict(
                self.console.ADMIN_OPS,
                {"past-op": "3.0", "future-op": "99.0"}):
            self.assertIn("past-op", self.console.admin_ops())
            self.assertNotIn("future-op", self.console.admin_ops())

    def test_report_carries_admin_ops(self) -> None:
        captured = {}

        def fake_http(url, payload=None):
            captured.update(payload or {})
            return 200, {}

        with mock.patch.object(self.console, "_http_json", fake_http), \
                mock.patch.object(self.console, "_metrics_sample",
                                  lambda: None), \
                mock.patch.object(self.console, "_hardware_inventory",
                                  lambda: None), \
                mock.patch.object(self.console, "_load_update_state",
                                  lambda: {}):
            self.assertTrue(self.console.report_update_state())
        self.assertEqual(captured.get("admin_ops"), [
            "capture-framebuffer", "enable-linger", "install-dropin",
            "install-unit", "set-flag"])


class CanonicalCopyPinTests(unittest.TestCase):
    def test_repo_console_is_canonical_and_carries_slice0(self) -> None:
        text = CONSOLE_PATH.read_text(encoding="utf-8")
        self.assertIn('CONSOLE_VERSION = "3.32"', text)
        self.assertIn("ADMIN_OPS", text)
        self.assertIn("bundle kind is not understood", text)
        self.assertIn('"admin_ops": admin_ops()', text)

    @unittest.skipUnless(PROVISIONING_CONSOLE.exists(),
                         "provisioning-served console not present")
    def test_provisioning_copy_carries_same_slice0_markers(self) -> None:
        # The two copies still diverge in body (3.9 vs canonical 3.32);
        # Slice 0 edits BOTH for the bridge behaviours and pins the
        # shared markers here so a future edit to one copy is caught.
        text = PROVISIONING_CONSOLE.read_text(encoding="utf-8")
        self.assertIn("ADMIN_OPS", text)
        self.assertIn("bundle kind is not understood", text)
        self.assertIn('"admin_ops": admin_ops()', text)
        self.assertNotEqual(text, CONSOLE_PATH.read_text(encoding="utf-8"))


@unittest.skipUnless(SSH_KEYGEN, "ssh-keygen not available")
class PublisherPassThroughTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.key = self.root / "fleet-key"
        subprocess.run(
            ["ssh-keygen", "-t", "ed25519", "-N", "", "-C", "t",
             "-f", str(self.key)],
            capture_output=True, check=True, timeout=30)
        self.source = self.root / "payload.txt"
        self.source.write_text("hello fleet\n", encoding="utf-8")
        self.store = FleetStore(self.root / "fleet")

    def _build(self, **kw):
        return build_bundle(
            machine_id=MACHINE, version="2099.01.01-1",
            files=[("payload", "/etc/freetalon/payload.txt", self.source)],
            key_path=self.key, **kw)

    def test_default_manifest_has_no_admin_fields(self) -> None:
        manifest = self._build()["manifest"]
        for field in ("kind", "steps", "requires_console", "admin_id",
                      "health_check", "expires_at"):
            self.assertNotIn(field, manifest)

    def test_new_fields_pass_through_signed(self) -> None:
        bundle = self._build(
            kind="node-admin", steps=[{"op": "set-flag"}],
            requires_console="3.27", admin_id="ntp-fleet-v1",
            health_check={"probe": "timedate-synced", "timeout_s": 300},
            expires_at="2099-01-02T00:00:00Z")
        manifest = bundle["manifest"]
        self.assertEqual(manifest["kind"], "node-admin")
        self.assertEqual(manifest["steps"], [{"op": "set-flag"}])
        self.assertEqual(manifest["requires_console"], "3.27")
        self.assertEqual(manifest["admin_id"], "ntp-fleet-v1")
        self.assertEqual(manifest["health_check"]["probe"],
                         "timedate-synced")
        self.assertEqual(manifest["expires_at"], "2099-01-02T00:00:00Z")
        # Fields are inside the signed canonical bytes.
        self.assertEqual(
            bundle["manifest_canonical"].encode("utf-8"),
            canonical_manifest_bytes(manifest))

    def test_files_kind_with_steps_rejected(self) -> None:
        with self.assertRaises(InvalidBundle):
            self._build(kind="files", steps=[{"op": "set-flag"}])

    def test_node_admin_without_steps_rejected(self) -> None:
        with self.assertRaises(InvalidBundle):
            self._build(kind="node-admin")

    def test_unknown_kind_rejected(self) -> None:
        with self.assertRaises(InvalidBundle):
            self._build(kind="frobnicate")

    def test_admin_ops_report_whitelisted(self) -> None:
        view = self.store.record_report(MACHINE, {
            "hostname": "n1", "console_version": "3.27",
            "admin_ops": ["set-flag", "install-unit", "set-flag",
                          "Bad Op!", 42],
        })
        self.assertEqual(view["admin_ops"], ["install-unit", "set-flag"])
        # A later report without admin_ops keeps the stored capability.
        view = self.store.record_report(MACHINE, {"hostname": "n1"})
        self.assertEqual(view["admin_ops"], ["install-unit", "set-flag"])
        again = FleetStore(self.root / "fleet")
        self.assertEqual(
            again.fleet_view()["nodes"][0]["admin_ops"],
            ["install-unit", "set-flag"])


if __name__ == "__main__":
    unittest.main()
