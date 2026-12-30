"""Root-channel Slice 1 tests (design 2026-12-29 SS2.2/SS2.3/SS4).

Covered: (1) the console accepts a well-formed node-admin bundle and
refuses, by name, unknown ops, smuggled step keys, step/target
mismatches, unclaimed files, linger without install-unit,
requires_console above the running console, expired bundles, unnamed
health probes, off-segment timesyncd servers, and install-unit
content with no ExecStart profile or a profile mismatch (Risk R2);
(2) the executor runs steps in manifest order as recorded intents in
the sandbox, records compensation records in pending.json's shape,
arms the extended rollback window, prefixes reports with admin_id,
and rolls a bundle back inline when its health check fails;
(3) update-rollback.sh executes compensation records (counted and
logged, never executed, in sandbox mode); (4) the publisher mirrors
the node's validation at publish time; (5) the canonical-copy pin:
the provisioning-served console carries the same Slice 1 markers.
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

from freetalon.pairing.updates import FleetStore, InvalidBundle, build_bundle

REPO_ROOT = Path(__file__).resolve().parents[1]
CONSOLE_PATH = REPO_ROOT / "freetalon" / "pairing" / "node_console.py"
ROLLBACK_PATH = (REPO_ROOT / "freetalon" / "provisioning" / "assets"
                 / "http" / "console" / "update-rollback.sh")
PROVISIONING_CONSOLE = Path(
    os.environ.get(
        "FREETALON_PROVISIONING_CONSOLE",
        "/home/seeker/freetalon-workspace/provisioning/http/console/node_console.py",
    )
)
MACHINE = "380ba450743e4e1eab75b10c222f892d"
SSH_KEYGEN = shutil.which("ssh-keygen")

NTP_PATH = "/etc/systemd/timesyncd.conf.d/freetalon-fleet.conf"
NTP_CONF = b"[Time]\nNTP=10.50.0.1\n"
UNIT_PATH = "/etc/systemd/system/freetalon-pool-rpc.service"
# Slice 2 supersedes Slice 1's minimal fixture: for this admin_id
# the console now requires the full rendered template (User,
# WorkingDirectory, Environment, RestartSec, exact sections), so
# the accepted fixture is that template for 9c2c's fabric address.
UNIT_OK = (
    b"[Unit]\nDescription=FreeTalon pool RPC server\n\n[Service]\n"
    b"User=node\nWorkingDirectory=/home/node/rpc-stage\n"
    b"Environment=LD_LIBRARY_PATH=/home/node/rpc-stage\n"
    b"ExecStart=/home/node/rpc-stage/ggml-rpc-server "
    b"-H 10.99.0.14 -p 50052\nRestart=always\nRestartSec=3\n\n"
    b"[Install]\nWantedBy=multi-user.target\n"
)


def _load_console(name="node_console_slice1"):
    spec = importlib.util.spec_from_file_location(name, CONSOLE_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _bundle(manifest_extra, files_spec=None):
    """files_spec: {name: (path, bytes)}. Default: the NTP drop-in."""
    if files_spec is None:
        files_spec = {"dropin": (NTP_PATH, NTP_CONF)}
    entries = []
    blobs = {}
    for name, (path, data) in files_spec.items():
        entries.append({
            "name": name, "path": path,
            "sha256": hashlib.sha256(data).hexdigest(), "size": len(data),
        })
        blobs[name] = base64.b64encode(data).decode("ascii")
    manifest = {
        "version": "2099.01.01-ntp-fleet-v1-1",
        "machine_id": MACHINE,
        "files": entries,
    }
    manifest.update(manifest_extra)
    return {
        "manifest": manifest,
        "manifest_canonical": json.dumps(
            manifest, sort_keys=True, separators=(",", ":")),
        "signature": "dummy",
        "files": blobs,
    }


def _ntp_extra(**over):
    extra = {
        "kind": "node-admin",
        "admin_id": "ntp-fleet-v1",
        "steps": [{"op": "install-dropin", "path": NTP_PATH}],
    }
    extra.update(over)
    return extra


class ConsoleAdminVerifyTests(unittest.TestCase):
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
        self.console._verify_signature = lambda *a, **k: None

    def _refused(self, bundle, needle):
        with self.assertRaises(ValueError) as ctx:
            self.console.verify_update_bundle(bundle)
        self.assertIn(needle, str(ctx.exception))

    def test_valid_ntp_bundle_accepted(self) -> None:
        manifest, files = self.console.verify_update_bundle(
            _bundle(_ntp_extra(
                health_check={"probe": "timedate-synced",
                              "timeout_s": 300})))
        self.assertEqual(manifest["admin_id"], "ntp-fleet-v1")
        self.assertEqual(files["dropin"], NTP_CONF)

    def test_unknown_op_refused(self) -> None:
        self._refused(_bundle(_ntp_extra(
            steps=[{"op": "run-shell", "path": NTP_PATH}])), "unknown op")

    def test_reserved_capture_op_refused_until_slice3(self) -> None:
        # Superseded by Slice 3 (2026-12-30): capture-framebuffer is
        # now implemented at console 3.32, so this Slice 1 shape --
        # capture mixed into an NTP bundle whose files it does not
        # claim -- is refused by the unclaimed-files check instead
        # of as an unknown op. The lone action-only shape is
        # pinned by the Slice 3 tests.
        self._refused(_bundle(_ntp_extra(
            steps=[{"op": "capture-framebuffer"}])),
            "not claimed by any step")

    def test_step_command_key_refused(self) -> None:
        self._refused(_bundle(_ntp_extra(steps=[
            {"op": "install-dropin", "path": NTP_PATH,
             "command": "rm -rf /"}])), "forbidden keys")

    def test_step_target_not_a_bundle_file_refused(self) -> None:
        self._refused(_bundle(_ntp_extra(steps=[
            {"op": "install-dropin",
             "path": "/etc/sysctl.d/60-other.conf"}])),
            "not a bundle file")

    def test_unclaimed_file_refused(self) -> None:
        files = {"dropin": (NTP_PATH, NTP_CONF),
                 "extra": ("/etc/freetalon/sneaky", b"x\n")}
        self._refused(_bundle(_ntp_extra(), files), "not claimed")

    def test_linger_without_install_unit_refused(self) -> None:
        self._refused(_bundle(_ntp_extra(steps=[
            {"op": "install-dropin", "path": NTP_PATH},
            {"op": "enable-linger"}])),
            "enable-linger refused without an install-unit step")

    def test_requires_console_above_running_refused(self) -> None:
        self._refused(_bundle(_ntp_extra(requires_console="99.0")),
                      "requires-console 99.0 > running")

    def test_expired_bundle_refused(self) -> None:
        self._refused(_bundle(_ntp_extra(
            expires_at="2000-01-01T00:00:00Z")), "expired")

    def test_unparseable_expiry_refused(self) -> None:
        self._refused(_bundle(_ntp_extra(expires_at="next tuesday")),
                      "not an ISO-8601")

    def test_unnamed_health_probe_refused(self) -> None:
        self._refused(_bundle(_ntp_extra(
            health_check={"probe": "run:uptime", "timeout_s": 10})),
            "not a named probe")

    def test_timesyncd_off_segment_server_refused(self) -> None:
        bad = b"[Time]\nNTP=8.8.8.8\n"
        self._refused(
            _bundle(_ntp_extra(), {"dropin": (NTP_PATH, bad)}),
            "off-segment")

    def test_timesyncd_extra_key_refused(self) -> None:
        bad = b"[Time]\nNTP=10.50.0.1\nRootDistanceMaxSec=5\n"
        self._refused(
            _bundle(_ntp_extra(), {"dropin": (NTP_PATH, bad)}),
            "forbidden key")

    def test_install_unit_without_profile_refused(self) -> None:
        extra = _ntp_extra(steps=[{"op": "install-unit",
                                   "path": UNIT_PATH}])
        self._refused(_bundle(extra, {"unit": (UNIT_PATH, UNIT_OK)}),
                      "no ExecStart profile")

    def test_install_unit_profile_mismatch_refused(self) -> None:
        extra = {
            "kind": "node-admin",
            "admin_id": "pool-rpc-system-unit-v1",
            "steps": [{"op": "install-unit", "path": UNIT_PATH}],
        }
        bad = UNIT_OK.replace(b"ggml-rpc-server", b"evil-binary")
        self._refused(_bundle(extra, {"unit": (UNIT_PATH, bad)}),
                      "does not match the profile")

    def test_install_unit_extra_exec_directive_refused(self) -> None:
        extra = {
            "kind": "node-admin",
            "admin_id": "pool-rpc-system-unit-v1",
            "steps": [{"op": "install-unit", "path": UNIT_PATH}],
        }
        bad = UNIT_OK.replace(b"Restart=always",
                              b"ExecStartPre=/bin/true\nRestart=always")
        self._refused(_bundle(extra, {"unit": (UNIT_PATH, bad)}),
                      "forbidden directive")

    def test_install_unit_matching_profile_accepted(self) -> None:
        extra = {
            "kind": "node-admin",
            "admin_id": "pool-rpc-system-unit-v1",
            "steps": [{"op": "install-unit", "path": UNIT_PATH},
                      {"op": "enable-linger"}],
        }
        manifest, _files = self.console.verify_update_bundle(
            _bundle(extra, {"unit": (UNIT_PATH, UNIT_OK)}))
        self.assertEqual(manifest["kind"], "node-admin")


class ConsoleAdminApplyTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        tmp = Path(self._tmp.name)
        self.root = tmp / "root"
        env = {
            "FREETALON_VAR": str(tmp / "var"),
            "FREETALON_ETC": str(tmp / "etc"),
            "FREETALON_APPLY": "0",
            "FREETALON_MACHINE_ID": MACHINE,
            "FREETALON_ROOT_PREFIX": str(self.root),
        }
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.console = _load_console("node_console_slice1_apply")
        self._report = mock.patch.object(
            self.console, "report_update_state", lambda *a, **k: True)
        self._report.start()
        self.addCleanup(self._report.stop)

    def _apply(self, bundle):
        manifest, files = bundle["manifest"], None
        # Rebuild the {name: bytes} map the verifier would return.
        files = {
            entry["name"]: base64.b64decode(bundle["files"][entry["name"]])
            for entry in manifest["files"]
        }
        return self.console.apply_update_bundle(manifest, files)

    def test_ntp_apply_runs_steps_and_prefixes_report(self) -> None:
        result = self._apply(_bundle(_ntp_extra(
            health_check={"probe": "timedate-synced", "timeout_s": 300})))
        self.assertEqual(result, "applied")
        landed = self.root / NTP_PATH.lstrip("/")
        self.assertEqual(landed.read_bytes(), NTP_CONF)
        intents = self.console._load_update_state().get("intents", [])
        self.assertIn("admin-cmd:systemctl restart systemd-timesyncd",
                      intents)
        self.assertIn("admin-cmd:timedatectl set-ntp true", intents)
        state = self.console._load_update_state()
        self.assertEqual(state["last_detail"],
                         "node-admin ntp-fleet-v1: applied")

    def test_install_unit_and_linger_apply_in_order(self) -> None:
        extra = {
            "kind": "node-admin",
            "admin_id": "pool-rpc-system-unit-v1",
            "steps": [{"op": "install-unit", "path": UNIT_PATH},
                      {"op": "enable-linger"}],
        }
        result = self._apply(
            _bundle(extra, {"unit": (UNIT_PATH, UNIT_OK)}))
        self.assertEqual(result, "applied")
        intents = self.console._load_update_state().get("intents", [])
        enable = "admin-cmd:systemctl enable freetalon-pool-rpc.service"
        linger = "admin-cmd:loginctl enable-linger node"
        self.assertIn(enable, intents)
        self.assertIn(linger, intents)
        self.assertLess(intents.index(enable), intents.index(linger))

    def test_health_failure_rolls_back_inline(self) -> None:
        flag_path = "/etc/freetalon/ntp-enabled"
        extra = {
            "kind": "node-admin",
            "admin_id": "ntp-fleet-v1",
            "steps": [{"op": "set-flag", "path": flag_path}],
            "health_check": {
                "probe": "file-present:/etc/freetalon/not-there",
                "timeout_s": 5},
        }
        result = self._apply(
            _bundle(extra, {"flag": (flag_path, b"1\n")}))
        self.assertEqual(result, "rolled-back")
        self.assertFalse((self.root / flag_path.lstrip("/")).exists())
        state = self.console._load_update_state()
        self.assertEqual(state["rolled_back_version"],
                         "2099.01.01-ntp-fleet-v1-1")
        self.assertIn("node-admin ntp-fleet-v1: rolled back",
                      state["last_detail"])

    def test_rollback_seconds_by_op_set(self) -> None:
        self.assertEqual(self.console._rollback_seconds({}), 90)
        self.assertEqual(self.console._rollback_seconds(
            {"steps": [{"op": "enable-linger"}]}), 300)
        self.assertEqual(self.console._rollback_seconds(
            {"health_check": {"probe": "timedate-synced"}}), 300)

    def test_compensation_records(self) -> None:
        manifest = {"steps": [
            {"op": "install-unit", "path": UNIT_PATH},
            {"op": "enable-linger"},
            {"op": "install-dropin", "path": NTP_PATH},
        ]}
        fresh = self.console._build_compensations(
            manifest,
            [{"path": UNIT_PATH, "existed": False},
             {"path": NTP_PATH, "existed": True}],
            linger_before=False)
        self.assertEqual(fresh[0]["actions"][0],
                         ["systemctl", "disable", "--now",
                          "freetalon-pool-rpc.service"])
        self.assertEqual(fresh[1]["actions"],
                         [["loginctl", "disable-linger", "node"]])
        self.assertEqual(fresh[2]["actions"],
                         [["systemctl", "restart", "systemd-timesyncd"]])
        existed = self.console._build_compensations(
            manifest,
            [{"path": UNIT_PATH, "existed": True},
             {"path": NTP_PATH, "existed": True}],
            linger_before=True)
        self.assertEqual(existed[0]["actions"],
                         [["systemctl", "daemon-reload"],
                          ["systemctl", "restart",
                           "freetalon-pool-rpc.service"]])
        self.assertEqual(existed[1]["actions"], [])


class RollbackScriptCompensationTests(unittest.TestCase):
    def test_script_carries_compensation_section(self) -> None:
        text = ROLLBACK_PATH.read_text(encoding="utf-8")
        self.assertIn("compensations", text)
        self.assertIn("REVERSE step order", text)

    def test_sandbox_run_counts_compensations_and_restores(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            var = Path(tmp) / "var"
            updates = var / "updates"
            updates.mkdir(parents=True)
            root = Path(tmp) / "root"
            target = "/etc/freetalon/flag"
            live = root / target.lstrip("/")
            live.parent.mkdir(parents=True)
            live.write_text("new\n")
            backup = updates / "backup-v1"
            pending = {
                "version": "v1",
                "backup_dir": str(backup),
                "files": [{"path": target, "existed": False}],
                "compensations": [{
                    "op": "enable-linger", "actions": [
                        ["loginctl", "disable-linger", "node"]]}],
            }
            (updates / "pending.json").write_text(json.dumps(pending))
            env = dict(os.environ, FREETALON_VAR=str(var),
                       FREETALON_ROOT_PREFIX=str(root))
            proc = subprocess.run(
                ["bash", str(ROLLBACK_PATH)],
                capture_output=True, text=True, timeout=30, env=env)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertFalse(live.exists())
            self.assertTrue((updates / "rolled-back.json").exists())
            log = (updates / "update.log").read_text()
            self.assertIn("compensations recorded (1 actions)", log)


@unittest.skipUnless(SSH_KEYGEN, "ssh-keygen not available")
class PublisherMirrorTests(unittest.TestCase):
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

    def test_valid_admin_bundle_builds(self) -> None:
        bundle = self._build(
            kind="node-admin", admin_id="ntp-fleet-v1",
            steps=[{"op": "install-dropin", "path": NTP_PATH}],
            health_check={"probe": "timedate-synced", "timeout_s": 300},
            expires_at="2099-01-02T00:00:00Z")
        self.assertEqual(bundle["manifest"]["admin_id"], "ntp-fleet-v1")

    def test_unknown_op_rejected_at_publish(self) -> None:
        with self.assertRaises(InvalidBundle):
            self._build(kind="node-admin", admin_id="x-v1",
                        steps=[{"op": "run-shell", "path": NTP_PATH}])

    def test_forbidden_step_key_rejected_at_publish(self) -> None:
        with self.assertRaises(InvalidBundle):
            self._build(kind="node-admin", admin_id="x-v1", steps=[
                {"op": "install-dropin", "path": NTP_PATH,
                 "argv": ["rm"]}])

    def test_linger_without_unit_rejected_at_publish(self) -> None:
        with self.assertRaises(InvalidBundle):
            self._build(kind="node-admin", admin_id="x-v1",
                        steps=[{"op": "enable-linger"}])

    def test_admin_bundle_without_admin_id_rejected(self) -> None:
        with self.assertRaises(InvalidBundle):
            self._build(kind="node-admin",
                        steps=[{"op": "set-flag",
                                "path": "/etc/freetalon/x"}])

    def test_bad_probe_and_expiry_rejected_at_publish(self) -> None:
        with self.assertRaises(InvalidBundle):
            self._build(kind="node-admin", admin_id="x-v1",
                        steps=[{"op": "set-flag",
                                "path": "/etc/freetalon/x"}],
                        health_check={"probe": "run:uptime"})
        with self.assertRaises(InvalidBundle):
            self._build(kind="node-admin", admin_id="x-v1",
                        steps=[{"op": "set-flag",
                                "path": "/etc/freetalon/x"}],
                        expires_at="next tuesday")


class CanonicalCopyPinTests(unittest.TestCase):
    def test_repo_console_carries_slice1(self) -> None:
        text = CONSOLE_PATH.read_text(encoding="utf-8")
        self.assertIn('CONSOLE_VERSION = "3.32"', text)
        self.assertIn("EXECSTART_PROFILES", text)
        self.assertIn("_run_admin_steps", text)
        self.assertIn("_build_compensations", text)
        self.assertIn("_run_health_check", text)
        self.assertIn('"install-dropin": "3.30"', text)

    @unittest.skipUnless(PROVISIONING_CONSOLE.exists(),
                         "provisioning-served console not present")
    def test_provisioning_copy_carries_same_slice1_markers(self) -> None:
        text = PROVISIONING_CONSOLE.read_text(encoding="utf-8")
        for marker in ("EXECSTART_PROFILES", "_run_admin_steps",
                       "_build_compensations", "_run_health_check",
                       "install-dropin"):
            self.assertIn(marker, text)


if __name__ == "__main__":
    unittest.main()
