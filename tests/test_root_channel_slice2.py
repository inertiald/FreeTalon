"""Root-channel Slice 2 tests (design 2026-12-29 SS3.2 / SS4 Slice 2).

Covered: (1) the publisher-side render module
(freetalon/recovery/pool_rpc.py) renders the pool-rpc system unit
byte-exactly per node fabric address, refuses non-address /
off-segment / injection-shaped fabric values, and builds an admin
plan whose only step is install-unit (no enable-linger, per the
design), with the listener health probe and both named
preconditions; (2) the console's strict template check for
admin_id=pool-rpc-system-unit-v1 accepts the render and refuses, by
name, every mutation of it -- the Slice 1 ExecStart-only shape, a
root User, a missing Restart, an extra directive, a wrong
WorkingDirectory/Environment/RestartSec, a missing or extra section;
(3) the publisher builds a valid pool-rpc admin bundle from the
plan (build_bundle mirror); (4) the canonical-copy pin: the
provisioning-served console carries the same strict check.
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

from freetalon.pairing.updates import FleetStore, build_bundle
from freetalon.recovery import pool_rpc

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

UNIT_PATH = "/etc/systemd/system/freetalon-pool-rpc.service"
EXPECTED_9C2C = (
    "[Unit]\n"
    "Description=FreeTalon pool RPC server\n"
    "\n"
    "[Service]\n"
    "User=node\n"
    "WorkingDirectory=/home/node/rpc-stage\n"
    "Environment=LD_LIBRARY_PATH=/home/node/rpc-stage\n"
    "ExecStart=/home/node/rpc-stage/ggml-rpc-server "
    "-H 10.99.0.14 -p 50052\n"
    "Restart=always\n"
    "RestartSec=3\n"
    "\n"
    "[Install]\n"
    "WantedBy=multi-user.target\n"
)


def _load_console(name="node_console_slice2"):
    spec = importlib.util.spec_from_file_location(name, CONSOLE_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _bundle(unit_bytes, **extra_over):
    entries = [{
        "name": "unit", "path": UNIT_PATH,
        "sha256": hashlib.sha256(unit_bytes).hexdigest(),
        "size": len(unit_bytes),
    }]
    manifest = {
        "version": "2099.01.01-pool-rpc-system-unit-v1-1",
        "machine_id": MACHINE,
        "files": entries,
        "kind": "node-admin",
        "admin_id": "pool-rpc-system-unit-v1",
        "requires_console": "3.31",
        "steps": [{"op": "install-unit", "path": UNIT_PATH}],
        "health_check": {"probe": "listener:10.99.0.14:50052",
                         "timeout_s": 120},
    }
    manifest.update(extra_over)
    return {
        "manifest": manifest,
        "manifest_canonical": json.dumps(
            manifest, sort_keys=True, separators=(",", ":")),
        "signature": "dummy",
        "files": {"unit": base64.b64encode(unit_bytes).decode("ascii")},
    }


class RenderTests(unittest.TestCase):
    def test_render_exact_template_9c2c(self) -> None:
        self.assertEqual(pool_rpc.render_pool_rpc_unit("10.99.0.14"),
                         EXPECTED_9C2C)

    def test_render_per_node_ip(self) -> None:
        self.assertEqual(pool_rpc.fabric_ip_for_node("9c00"),
                         "10.99.0.10")
        self.assertEqual(pool_rpc.fabric_ip_for_node("9c2c"),
                         "10.99.0.14")
        unit_9c00 = pool_rpc.render_pool_rpc_unit(
            pool_rpc.fabric_ip_for_node("9c00"))
        self.assertIn("-H 10.99.0.10 -p 50052", unit_9c00)
        self.assertEqual(
            unit_9c00.replace("10.99.0.10", "10.99.0.14"),
            EXPECTED_9C2C)

    def test_unknown_node_refused(self) -> None:
        with self.assertRaises(ValueError):
            pool_rpc.fabric_ip_for_node("9e06")
        with self.assertRaises(ValueError):
            pool_rpc.build_pool_rpc_admin_plan_for_node("seeker7")

    def test_render_rejects_bad_addresses(self) -> None:
        for bad in ("10.99.0.999", "192.168.1.5", "10.98.0.14",
                    "node-9c2c", "", "10.99.0.14 -p 1",
                    "10.99.0.14; rm -rf /", "010.99.0.14", None, 14):
            with self.assertRaises(ValueError, msg=repr(bad)):
                pool_rpc.render_pool_rpc_unit(bad)

    def test_plan_shape(self) -> None:
        plan = pool_rpc.build_pool_rpc_admin_plan_for_node("9c2c")
        self.assertEqual(plan["admin_id"], "pool-rpc-system-unit-v1")
        self.assertEqual(plan["kind"], "node-admin")
        self.assertEqual(plan["unit_target"], UNIT_PATH)
        self.assertEqual(plan["unit_text"], EXPECTED_9C2C)
        self.assertEqual(plan["steps"],
                         [{"op": "install-unit", "path": UNIT_PATH}])
        self.assertNotIn("enable-linger",
                         [s["op"] for s in plan["steps"]])
        self.assertEqual(plan["health_check"], {
            "probe": "listener:10.99.0.14:50052", "timeout_s": 120})
        self.assertEqual(plan["requires_console"], "3.31")
        joined = " ".join(plan["preconditions"])
        self.assertIn("/home/node/rpc-stage", joined)
        self.assertIn("pool-rpc.service", joined)


class ConsoleStrictTemplateTests(unittest.TestCase):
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

    def _refused(self, unit_bytes, needle):
        with self.assertRaises(ValueError) as ctx:
            self.console.verify_update_bundle(_bundle(unit_bytes))
        self.assertIn(needle, str(ctx.exception))

    def test_render_accepted(self) -> None:
        manifest, files = self.console.verify_update_bundle(
            _bundle(EXPECTED_9C2C.encode()))
        self.assertEqual(manifest["admin_id"],
                         "pool-rpc-system-unit-v1")
        self.assertEqual(files["unit"], EXPECTED_9C2C.encode())

    def test_render_for_9c00_accepted(self) -> None:
        unit = pool_rpc.render_pool_rpc_unit("10.99.0.10").encode()
        manifest, _ = self.console.verify_update_bundle(_bundle(
            unit, health_check={"probe": "listener:10.99.0.10:50052",
                                "timeout_s": 120}))
        self.assertEqual(manifest["admin_id"],
                         "pool-rpc-system-unit-v1")

    def test_slice1_minimal_shape_now_refused(self) -> None:
        minimal = (
            b"[Unit]\nDescription=pool rpc\n\n[Service]\n"
            b"ExecStart=/home/node/rpc-stage/ggml-rpc-server "
            b"-H 10.99.0.14 -p 50052\nRestart=always\n\n"
            b"[Install]\nWantedBy=multi-user.target\n")
        self._refused(minimal, "does not match the template")

    def test_mutations_refused(self) -> None:
        cases = {
            "User=root": EXPECTED_9C2C.replace("User=node",
                                               "User=root"),
            "no Restart": EXPECTED_9C2C.replace("Restart=always\n", ""),
            "Restart on-failure": EXPECTED_9C2C.replace(
                "Restart=always", "Restart=on-failure"),
            "RestartSec 5": EXPECTED_9C2C.replace("RestartSec=3",
                                                 "RestartSec=5"),
            "wrong workdir": EXPECTED_9C2C.replace(
                "WorkingDirectory=/home/node/rpc-stage",
                "WorkingDirectory=/home/node"),
            "wrong env": EXPECTED_9C2C.replace(
                "Environment=LD_LIBRARY_PATH=/home/node/rpc-stage",
                "Environment=LD_LIBRARY_PATH=/tmp"),
            "extra directive": EXPECTED_9C2C.replace(
                "RestartSec=3\n", "RestartSec=3\nNice=10\n"),
            "extra section": EXPECTED_9C2C + "\n[Foo]\nBar=1\n",
            "no Install": EXPECTED_9C2C.replace(
                "\n[Install]\nWantedBy=multi-user.target\n", ""),
            "wrong description": EXPECTED_9C2C.replace(
                "Description=FreeTalon pool RPC server",
                "Description=pool rpc"),
        }
        for name, text in cases.items():
            with self.subTest(mutation=name):
                self._refused(text.encode(),
                              "does not match the template")


@unittest.skipUnless(SSH_KEYGEN, "ssh-keygen not available")
class PublisherPlanTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.key = self.root / "fleet-key"
        subprocess.run(
            ["ssh-keygen", "-t", "ed25519", "-N", "", "-C", "t",
             "-f", str(self.key)],
            capture_output=True, check=True, timeout=30)
        self.store = FleetStore(self.root / "fleet")

    def test_bundle_builds_from_plan(self) -> None:
        plan = pool_rpc.build_pool_rpc_admin_plan_for_node("9c00")
        source = self.root / "freetalon-pool-rpc.service"
        source.write_text(plan["unit_text"], encoding="utf-8")
        bundle = build_bundle(
            machine_id=MACHINE,
            version="2099.01.01-pool-rpc-system-unit-v1-1",
            files=[("unit", plan["unit_target"], source)],
            key_path=self.key, kind=plan["kind"],
            admin_id=plan["admin_id"], steps=plan["steps"],
            health_check=plan["health_check"],
            requires_console=plan["requires_console"])
        manifest = bundle["manifest"]
        self.assertEqual(manifest["admin_id"],
                         "pool-rpc-system-unit-v1")
        self.assertEqual(manifest["steps"], plan["steps"])
        self.assertEqual(manifest["health_check"],
                         plan["health_check"])
        self.assertNotIn("console_version", manifest)


class CanonicalCopyPinTests(unittest.TestCase):
    def test_repo_console_carries_slice2(self) -> None:
        text = CONSOLE_PATH.read_text(encoding="utf-8")
        self.assertIn('CONSOLE_VERSION = "3.31"', text)
        self.assertIn("_validate_pool_rpc_unit", text)
        self.assertIn('"install-unit": "3.30"', text)

    @unittest.skipUnless(PROVISIONING_CONSOLE.exists(),
                         "provisioning-served console not present")
    def test_provisioning_copy_carries_same_slice2_check(self) -> None:
        text = PROVISIONING_CONSOLE.read_text(encoding="utf-8")
        self.assertIn("_validate_pool_rpc_unit", text)
        self.assertIn("pool-rpc unit %s does not match the template",
                      text)


if __name__ == "__main__":
    unittest.main()
