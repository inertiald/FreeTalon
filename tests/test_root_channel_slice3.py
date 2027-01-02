"""Root-channel Slice 3 tests (design 2026-12-29 SS3.3 / SS4 Slice 3).

Covered: (1) the console advertises capture-framebuffer at 3.32 and
accepts an action-only node-admin bundle (empty files list -- the
SS3.3 relaxation), refusing capture with smuggled keys, capture
mixed with other steps at the publisher, and a files bundle with no
files; (2) the capture itself: a fake fb0 (sysfs fixture + raw
frame) converts to a real PNG (signature, IHDR dims, <=1 MiB),
32bpp and 16bpp both, a missing framebuffer degrades to a reported
no-framebuffer detail and never raises, dedup by (admin_id, version)
captures only once, and apply reports the SS3.3 detail line;
(3) the return path: FleetStore.store_capture round-trips a PNG to
captures/<mid>-<version>.png at 0600, refuses non-PNG / oversize /
bad ids, and captures never enter state.json or the fleet view;
(4) the server route: POST /fleet/capture/<mid> stores, GET is 405,
unknown fleet routes still 404; (5) publisher mirror + plan +
CLI-shaped build_bundle for an action-only bundle; (6) the
canonical-copy pin for the provisioning-served console.
"""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import os
import shutil
import struct
import subprocess
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest import mock

from freetalon.pairing.updates import (
    FleetStore, InvalidBundle, build_bundle, build_capture_admin_plan,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
CONSOLE_PATH = REPO_ROOT / "freetalon" / "pairing" / "node_console.py"
SERVER_PATH = REPO_ROOT / "freetalon" / "pairing" / "server.py"
PROVISIONING_CONSOLE = Path(
    os.environ.get(
        "FREETALON_PROVISIONING_CONSOLE",
        "/home/seeker/freetalon-workspace/provisioning/http/console/node_console.py",
    )
)
MACHINE = "380ba450743e4e1eab75b10c222f892d"
VERSION = "2099.01.01-fb-capture-v1-1"
SSH_KEYGEN = shutil.which("ssh-keygen")


def _load_console(name="node_console_slice3"):
    spec = importlib.util.spec_from_file_location(name, CONSOLE_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _capture_bundle(**over):
    manifest = {
        "version": VERSION,
        "machine_id": MACHINE,
        "files": [],
        "kind": "node-admin",
        "admin_id": "fb-capture-v1",
        "requires_console": "3.32",
        "steps": [{"op": "capture-framebuffer"}],
    }
    manifest.update(over)
    return {
        "manifest": manifest,
        "manifest_canonical": json.dumps(
            manifest, sort_keys=True, separators=(",", ":")),
        "signature": "dummy",
        "files": {},
    }


def _fake_fb(root: Path, w=4, h=2, bpp=32):
    """A fixture framebuffer: sysfs geometry + a raw frame file."""
    sysfs = root / "fb0sys"
    sysfs.mkdir(parents=True)
    (sysfs / "virtual_size").write_text("%d,%d" % (w, h))
    (sysfs / "bits_per_pixel").write_text(str(bpp))
    stride = w * (bpp // 8)
    (sysfs / "stride").write_text(str(stride))
    frame = bytearray()
    for i in range(w * h):
        if bpp == 32:
            frame += bytes((10 + i, 20 + i, 30 + i, 255))
        else:
            frame += struct.pack("<H", 0xF800)
    dev = root / "fb0"
    dev.write_bytes(bytes(frame))
    return sysfs, dev


def _png_dims(png):
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    w, h = struct.unpack(">II", png[16:24])
    return w, h


class ConsoleCaptureVerifyTests(unittest.TestCase):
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
        self.tmp = tmp

    def test_advertises_capture_at_332(self) -> None:
        self.assertEqual(self.console.CONSOLE_VERSION, "3.32")
        self.assertIn("capture-framebuffer", self.console.admin_ops())

    def test_action_only_bundle_accepted(self) -> None:
        manifest, files = self.console.verify_update_bundle(
            _capture_bundle())
        self.assertEqual(files, {})
        self.assertEqual(manifest["steps"],
                         [{"op": "capture-framebuffer"}])

    def test_capture_step_smuggled_key_refused(self) -> None:
        bundle = _capture_bundle(
            steps=[{"op": "capture-framebuffer", "command": "id"}])
        with self.assertRaises(ValueError) as ctx:
            self.console.verify_update_bundle(bundle)
        self.assertIn("forbidden keys", str(ctx.exception))

    def test_capture_step_with_path_refused(self) -> None:
        bundle = _capture_bundle(
            steps=[{"op": "capture-framebuffer", "path": "/dev/fb0"}])
        with self.assertRaises(ValueError):
            self.console.verify_update_bundle(bundle)

    def test_empty_files_still_refused_for_files_kind(self) -> None:
        bundle = _capture_bundle()
        bundle["manifest"].pop("kind")
        bundle["manifest"].pop("steps")
        bundle["manifest"].pop("admin_id")
        bundle["manifest_canonical"] = json.dumps(
            bundle["manifest"], sort_keys=True, separators=(",", ":"))
        with self.assertRaises(ValueError) as ctx:
            self.console.verify_update_bundle(bundle)
        self.assertIn("no files", str(ctx.exception))

    def test_capture_with_config_flag_file_accepted(self) -> None:
        data = b"capture=1\n"
        path = "/etc/freetalon/fb-capture.conf"
        bundle = _capture_bundle(
            steps=[{"op": "capture-framebuffer"},
                   {"op": "set-flag", "path": path}],
            files=[{"name": "flag", "path": path,
                    "sha256": hashlib.sha256(data).hexdigest(),
                    "size": len(data)}])
        bundle["files"] = {"flag": base64.b64encode(data).decode()}
        manifest, files = self.console.verify_update_bundle(bundle)
        self.assertEqual(files["flag"], data)


class CaptureExecutionTests(unittest.TestCase):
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
        self.console = _load_console(
            "node_console_slice3_exec%d" % id(self))
        self.console._verify_signature = lambda *a, **k: None
        self.tmp = tmp

    def _point_at_fb(self, w=4, h=2, bpp=32):
        sysfs, dev = _fake_fb(self.tmp / ("fb%d" % bpp), w, h, bpp)
        self.console.FB_SYSFS_ROOT = str(sysfs)
        self.console.FB_DEVICE_PATH = str(dev)

    def test_frame_converts_to_png_32bpp(self) -> None:
        self._point_at_fb()
        png, w, h = self.console._read_framebuffer_png()
        self.assertEqual((w, h), (4, 2))
        self.assertEqual(_png_dims(png), (4, 2))
        self.assertLessEqual(len(png), 1024 * 1024)

    def test_frame_converts_to_png_16bpp(self) -> None:
        self._point_at_fb(bpp=16)
        png, w, h = self.console._read_framebuffer_png()
        self.assertEqual(_png_dims(png), (4, 2))

    def test_no_framebuffer_degrades_never_raises(self) -> None:
        self.console.FB_SYSFS_ROOT = str(self.tmp / "nope")
        self.console.FB_DEVICE_PATH = str(self.tmp / "nope0")
        self.assertIsNone(self.console._read_framebuffer_png())
        detail = self.console._do_capture_framebuffer(
            {"admin_id": "fb-capture-v1", "version": VERSION})
        self.assertEqual(
            detail, "node-admin fb-capture-v1: no-framebuffer")

    def test_capture_detail_and_dedup(self) -> None:
        self._point_at_fb()
        manifest = {"admin_id": "fb-capture-v1", "version": VERSION,
                    "steps": [{"op": "capture-framebuffer"}]}
        detail = self.console._do_capture_framebuffer(manifest)
        self.assertTrue(detail.startswith(
            "node-admin fb-capture-v1: captured 4x2 sha256 "))
        state = self.console._load_update_state()
        intents = [i for i in state.get("intents", [])
                   if i.startswith("capture-upload:")]
        self.assertEqual(len(intents), 1)
        again = self.console._do_capture_framebuffer(manifest)
        self.assertIn("deduplicated", again)
        state = self.console._load_update_state()
        intents = [i for i in state.get("intents", [])
                   if i.startswith("capture-upload:")]
        self.assertEqual(len(intents), 1)

    def test_apply_reports_capture_detail(self) -> None:
        self._point_at_fb()
        manifest, files = self.console.verify_update_bundle(
            _capture_bundle())
        result = self.console.apply_update_bundle(manifest, files)
        self.assertEqual(result, "applied")
        state = self.console._load_update_state()
        self.assertTrue(state["last_detail"].startswith(
            "node-admin fb-capture-v1: captured 4x2 sha256 "),
            state.get("last_detail"))


class StaleCaptureDetailRegressionTests(unittest.TestCase):
    """Regression (2026-12-31): a capture bundle leaves
    state["capture_detail"] behind; a later non-capture admin bundle
    must report its OWN applied detail, not the stale capture detail
    (the NTP rollout recorded applied+synced nodes as FAILED)."""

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
        self.console = _load_console(
            "node_console_slice3_stale%d" % id(self))
        self.console._verify_signature = lambda *a, **k: None
        self._report = mock.patch.object(
            self.console, "report_update_state", lambda *a, **k: True)
        self._report.start()
        self.addCleanup(self._report.stop)
        self.tmp = tmp

    def _dropin_bundle(self):
        data = b"[Time]\nNTP=10.50.0.1\n"
        path = "/etc/systemd/timesyncd.conf.d/freetalon-fleet.conf"
        manifest = {
            "version": "2099.01.01-ntp-fleet-v1-1",
            "machine_id": MACHINE,
            "files": [{"name": "dropin", "path": path,
                       "sha256": hashlib.sha256(data).hexdigest(),
                       "size": len(data)}],
            "kind": "node-admin",
            "admin_id": "ntp-fleet-v1",
            "steps": [{"op": "install-dropin", "path": path}],
        }
        return {
            "manifest": manifest,
            "manifest_canonical": json.dumps(
                manifest, sort_keys=True, separators=(",", ":")),
            "signature": "dummy",
            "files": {"dropin": base64.b64encode(data).decode()},
        }

    def test_dropin_after_capture_reports_own_detail(self) -> None:
        sysfs, dev = _fake_fb(self.tmp / "fbreg", 4, 2, 32)
        self.console.FB_SYSFS_ROOT = str(sysfs)
        self.console.FB_DEVICE_PATH = str(dev)
        manifest, files = self.console.verify_update_bundle(
            _capture_bundle())
        self.assertEqual(
            self.console.apply_update_bundle(manifest, files), "applied")
        state = self.console._load_update_state()
        self.assertTrue(state["last_detail"].startswith(
            "node-admin fb-capture-v1: captured 4x2 sha256 "),
            state.get("last_detail"))
        manifest, files = self.console.verify_update_bundle(
            self._dropin_bundle())
        self.assertEqual(
            self.console.apply_update_bundle(manifest, files), "applied")
        state = self.console._load_update_state()
        self.assertEqual(state["last_detail"],
                         "node-admin ntp-fleet-v1: applied")


class FleetStoreCaptureTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "fleet"
        self.store = FleetStore(self.root)
        self.png = (b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)

    def test_store_round_trip_0600_not_in_view(self) -> None:
        info = self.store.store_capture(MACHINE, VERSION, self.png)
        dest = self.root / "captures" / ("%s-%s.png" % (MACHINE, VERSION))
        self.assertEqual(dest.read_bytes(), self.png)
        self.assertEqual(oct(dest.stat().st_mode & 0o777), "0o600")
        self.assertEqual(info["sha256"],
                         hashlib.sha256(self.png).hexdigest())
        view = self.store.fleet_view()
        self.assertNotIn("captures", json.dumps(view))
        state_text = (self.root / "state.json").read_text() \
            if (self.root / "state.json").exists() else ""
        self.assertNotIn("captures", state_text)

    def test_store_refuses_non_png_oversize_bad_ids(self) -> None:
        with self.assertRaises(InvalidBundle):
            self.store.store_capture(MACHINE, VERSION, b"not png")
        with self.assertRaises(InvalidBundle):
            self.store.store_capture(
                MACHINE, VERSION,
                b"\x89PNG\r\n\x1a\n" + b"\x00" * (1024 * 1024))
        with self.assertRaises(InvalidBundle):
            self.store.store_capture("nope", VERSION, self.png)
        with self.assertRaises(InvalidBundle):
            self.store.store_capture(MACHINE, "../evil", self.png)


class ServerCaptureRouteTests(unittest.TestCase):
    def test_capture_http_round_trip(self) -> None:
        import threading
        import urllib.error
        import urllib.request
        from freetalon.pairing.server import make_server
        from freetalon.pairing.store import PairingStore
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        pairing = PairingStore(root / "pairing.json", ttl_seconds=600)
        fleet_dir = root / "fleet"
        httpd = make_server(pairing, "tok", host="127.0.0.1", port=0,
                            fleet_dir=str(fleet_dir))
        thread = threading.Thread(
            target=httpd.serve_forever,
            kwargs={"poll_interval": 0.01},
            daemon=True,
        )
        thread.start()

        def _join_thread() -> None:
            thread.join(timeout=3.0)
            self.assertFalse(
                thread.is_alive(),
                "HTTP server thread did not stop cleanly",
            )

        self.addCleanup(httpd.server_close)
        self.addCleanup(_join_thread)
        self.addCleanup(httpd.shutdown)
        base = "http://127.0.0.1:%d" % httpd.server_address[1]
        png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
        req = urllib.request.Request(
            base + "/fleet/capture/" + MACHINE, data=png, method="POST",
            headers={"Content-Type": "image/png",
                     "X-Bundle-Version": VERSION})
        with urllib.request.urlopen(req, timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            body = json.loads(resp.read().decode())
        self.assertTrue(body["ok"])
        dest = fleet_dir / "captures" / ("%s-%s.png" % (MACHINE, VERSION))
        self.assertEqual(dest.read_bytes(), png)
        # GET on the capture route is a 405, never a read-back.
        req = urllib.request.Request(
            base + "/fleet/capture/" + MACHINE, method="GET")
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req, timeout=5)
        try:
            self.assertEqual(ctx.exception.code, 405)
        finally:
            ctx.exception.close()

    def test_route_kind(self) -> None:
        from freetalon.pairing import server as module
        self.assertEqual(
            module._fleet_route_kind("/fleet/capture/" + MACHINE),
            "capture")
        self.assertIsNone(
            module._fleet_route_kind("/fleet/capture/"))
        self.assertEqual(
            module._fleet_route_kind("/fleet/report"), "report")


@unittest.skipUnless(SSH_KEYGEN, "ssh-keygen not available")
class PublisherCaptureTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.key = self.root / "fleet-key"
        subprocess.run(
            ["ssh-keygen", "-t", "ed25519", "-N", "", "-C", "t",
             "-f", str(self.key)],
            capture_output=True, check=True, timeout=30)

    def test_plan_shape(self) -> None:
        plan = build_capture_admin_plan()
        self.assertEqual(plan["admin_id"], "fb-capture-v1")
        self.assertEqual(plan["steps"], [{"op": "capture-framebuffer"}])
        self.assertEqual(plan["requires_console"], "3.32")
        self.assertEqual(plan["files"], [])

    def test_action_only_bundle_builds(self) -> None:
        plan = build_capture_admin_plan()
        bundle = build_bundle(
            machine_id=MACHINE, version=VERSION, files=[],
            key_path=self.key, kind=plan["kind"],
            admin_id=plan["admin_id"], steps=plan["steps"],
            requires_console=plan["requires_console"])
        self.assertEqual(bundle["manifest"]["files"], [])
        self.assertEqual(bundle["manifest"]["steps"], plan["steps"])

    def test_capture_mixed_steps_refused_at_publish(self) -> None:
        with self.assertRaises(InvalidBundle):
            build_bundle(
                machine_id=MACHINE, version=VERSION, files=[],
                key_path=self.key, kind="node-admin",
                admin_id="fb-capture-v1",
                steps=[{"op": "capture-framebuffer"},
                       {"op": "install-dropin",
                        "path": "/etc/sysctl.d/freetalon-x.conf"}])

    def test_capture_health_check_refused_at_publish(self) -> None:
        with self.assertRaises(InvalidBundle):
            build_bundle(
                machine_id=MACHINE, version=VERSION, files=[],
                key_path=self.key, kind="node-admin",
                admin_id="fb-capture-v1",
                steps=[{"op": "capture-framebuffer"}],
                health_check={"probe": "timedate-synced",
                              "timeout_s": 30})


class CanonicalCopyPinTests(unittest.TestCase):
    def test_repo_console_carries_slice3(self) -> None:
        text = CONSOLE_PATH.read_text(encoding="utf-8")
        self.assertIn('CONSOLE_VERSION = "3.32"', text)
        self.assertIn('"capture-framebuffer": "3.32"', text)
        self.assertIn("_do_capture_framebuffer", text)
        self.assertIn("/fleet/capture/", text)

    @unittest.skipUnless(PROVISIONING_CONSOLE.exists(),
                         "provisioning-served console not present")
    def test_provisioning_copy_carries_slice3(self) -> None:
        text = PROVISIONING_CONSOLE.read_text(encoding="utf-8")
        self.assertIn("_do_capture_framebuffer", text)
        self.assertIn("capture-framebuffer", text)


if __name__ == "__main__":
    unittest.main()
