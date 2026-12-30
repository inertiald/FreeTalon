"""Root-channel Slice 4 tests — provisioning parity.

Design 2026-12-29 SS4 Slice 4: "firstboot / autoinstall assets gain
whatever each landed leg installs, so new nodes are born converged
and bundles remain retrofits." Landed legs at the Slice 4 base
(53cd600): Slice 0 (console admin vocabulary: unknown-kind refusal,
ADMIN_OPS, admin_ops report field), Slice 1 (op executor +
install-dropin + leg 1 NTP: the timesyncd drop-in), Slice 2
(install-unit strict template + leg 2 pool-rpc system unit).

Parity gaps these tests pin closed:
  * NO provisioning asset carried the NTP drop-in at all — a new
    node was born unsynced and needed the retrofit bundle.
  * The pool-rpc system unit existed only as a bundle render — a
    re-imaged 9c00/9c2c was born without it. The unit is per-node
    rendered (fabric IP differs), so parity ships one rendered
    asset per named pool node and installs it ONLY on that node,
    ONLY when the rpc binary is already staged in place (the
    Slice 2 precondition) — never on a generic node.
  * The console/admin vocabulary parity is pinned: the rollback
    asset the provisioning tree ships already carries the Slice 1
    compensation section, and the parity plan names the console
    capability a new node is born with.
"""

from __future__ import annotations

import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from freetalon.provisioning import assets_root
from freetalon.recovery import ntp, parity, pool_rpc

CONSOLE_PATH = (
    Path(__file__).resolve().parents[1]
    / "freetalon" / "pairing" / "node_console.py")
ASSETS = assets_root()
CONSOLE_ASSETS = ASSETS / "http" / "console"
AUTOINSTALL_COPIES = (
    ASSETS / "templates" / "http" / "autoinstall" / "user-data.tmpl",
    ASSETS / "http" / "autoinstall" / "user-data",
    ASSETS / "http" / "autoinstall-v4" / "user-data",
    ASSETS / "http" / "autoinstall-bios" / "user-data",
)
MACHINE = "380ba450743e4e1eab75b10c222f892d"


def _load_console():
    tmp = tempfile.TemporaryDirectory()
    env = {
        "FREETALON_VAR": str(Path(tmp.name) / "var"),
        "FREETALON_ETC": str(Path(tmp.name) / "etc"),
        "FREETALON_APPLY": "0",
        "FREETALON_MACHINE_ID": MACHINE,
    }
    patcher = mock.patch.dict(os.environ, env)
    patcher.start()
    spec = importlib.util.spec_from_file_location(
        "node_console_slice4_test", CONSOLE_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    patcher.stop()
    tmp.cleanup()
    return module


class NtpDropinParityTests(unittest.TestCase):
    def test_render_is_byte_exact_and_console_valid(self) -> None:
        text = ntp.render_timesyncd_dropin()
        self.assertEqual(text, "[Time]\nNTP=10.50.0.1\n")
        console = _load_console()
        # The born-installed drop-in must be exactly what the landed
        # Slice 1 console would accept as a retrofit bundle file:
        # allowlisted target + stage-time content validation.
        self.assertTrue(console._allowed_target(ntp.DROPIN_TARGET))
        console._validate_timesyncd_dropin(
            ntp.DROPIN_TARGET, text.encode())

    def test_provisioning_asset_matches_render(self) -> None:
        asset = CONSOLE_ASSETS / ntp.DROPIN_NAME
        self.assertTrue(asset.exists(), "NTP drop-in asset missing")
        self.assertEqual(asset.read_bytes(),
                         ntp.render_timesyncd_dropin().encode())

    def test_ntp_constants_match_design(self) -> None:
        self.assertEqual(ntp.NTP_SERVER, "10.50.0.1")
        self.assertEqual(
            ntp.DROPIN_TARGET,
            "/etc/systemd/timesyncd.conf.d/freetalon-fleet.conf")
        self.assertEqual(
            [list(c) for c in ntp.TIMESYNCD_APPLY_COMMANDS],
            [["systemctl", "restart", "systemd-timesyncd"],
             ["timedatectl", "set-ntp", "true"]])


class PoolRpcParityTests(unittest.TestCase):
    def test_per_node_assets_match_slice2_render(self) -> None:
        for node, asset_name in pool_rpc.PROVISIONING_ASSETS.items():
            asset = CONSOLE_ASSETS / asset_name
            self.assertTrue(asset.exists(), asset_name)
            self.assertEqual(
                asset.read_bytes(),
                pool_rpc.render_pool_rpc_unit(
                    pool_rpc.fabric_ip_for_node(node)).encode())

    def test_generic_node_plan_excludes_pool_rpc_honestly(self) -> None:
        plan = parity.build_parity_plan(node_name="node-01")
        rpc = [s for s in plan["steps"]
               if s.get("target") == pool_rpc.UNIT_TARGET]
        self.assertEqual(len(rpc), 1)
        self.assertEqual(rpc[0]["kind"], "excluded")
        self.assertIn("9c00", rpc[0]["reason"])
        self.assertIn("9c2c", rpc[0]["reason"])

    def test_pool_node_plan_installs_and_enables_unit(self) -> None:
        for node in ("9c00", "9c2c"):
            plan = parity.build_parity_plan(node_name=node)
            rpc = [s for s in plan["steps"]
                   if s.get("target") == pool_rpc.UNIT_TARGET
                   and s["kind"] == "install-file"]
            self.assertEqual(len(rpc), 1, node)
            self.assertEqual(rpc[0]["asset"],
                             pool_rpc.PROVISIONING_ASSETS[node])
            enable = [s for s in plan["steps"]
                      if s["kind"] == "unit-enable"]
            self.assertEqual(len(enable), 1, node)
            self.assertEqual(enable[0]["commands"], [
                ["systemctl", "daemon-reload"],
                ["systemctl", "enable", pool_rpc.UNIT_NAME],
                ["systemctl", "restart", pool_rpc.UNIT_NAME],
            ])
            # The Slice 2 precondition travels with the plan: no
            # staged binary, no born-installed unit.
            self.assertTrue(any(
                pool_rpc.RPC_BINARY in p
                for p in plan["preconditions"]))

    def test_unknown_node_name_still_gets_ntp(self) -> None:
        plan = parity.build_parity_plan(node_name=None)
        files = {s["target"] for s in plan["steps"]
                 if s["kind"] == "install-file"}
        self.assertIn(ntp.DROPIN_TARGET, files)
        self.assertNotIn(pool_rpc.UNIT_TARGET, files)


class ParityPlanTests(unittest.TestCase):
    def test_plan_carries_ntp_install_and_live_steps(self) -> None:
        plan = parity.build_parity_plan(node_name="node-01")
        files = {s["target"] for s in plan["steps"]
                 if s["kind"] == "install-file"}
        self.assertIn(ntp.DROPIN_TARGET, files)
        live = [s for s in plan["steps"]
                if s["kind"] == "timesyncd-apply"]
        self.assertEqual(len(live), 1)
        self.assertEqual(live[0]["commands"],
                         [list(c) for c in ntp.TIMESYNCD_APPLY_COMMANDS])
        self.assertIn("next boot", live[0]["deferred_note"])

    def test_plan_names_born_console_vocabulary(self) -> None:
        plan = parity.build_parity_plan(node_name="node-01")
        self.assertEqual(plan["console_admin_ops"],
                         ["enable-linger", "install-dropin",
                          "install-unit", "set-flag"])
        self.assertEqual(plan["console_requires"], "3.30")


class ScriptWiringTests(unittest.TestCase):
    def test_firstboot_installs_ntp_and_applies_it(self) -> None:
        src = (ASSETS / "http/firstboot/firstboot.sh").read_text()
        self.assertIn(ntp.DROPIN_NAME, src)
        self.assertIn(ntp.DROPIN_TARGET, src)
        self.assertIn("systemctl restart systemd-timesyncd", src)
        self.assertIn("timedatectl set-ntp true", src)

    def test_firstboot_pool_rpc_is_conditional(self) -> None:
        src = (ASSETS / "http/firstboot/firstboot.sh").read_text()
        for asset in pool_rpc.PROVISIONING_ASSETS.values():
            self.assertIn(asset, src)
        self.assertIn(pool_rpc.UNIT_TARGET, src)
        self.assertIn(pool_rpc.RPC_BINARY, src)
        self.assertIn("systemctl enable freetalon-pool-rpc.service", src)

    def test_bootstrap_installs_ntp_offline(self) -> None:
        src = (ASSETS / "http/fleet/bootstrap.sh").read_text()
        self.assertIn(ntp.DROPIN_NAME, src)
        self.assertIn(ntp.DROPIN_TARGET, src)
        # Bootstrap runs on the installer's kernel: it installs the
        # drop-in and says the restart happens on the node's boot —
        # it never claims a live timesyncd restart.
        self.assertIn("timesyncd", src)
        self.assertNotIn("systemctl restart systemd-timesyncd", src)

    def test_bootstrap_pool_rpc_is_conditional(self) -> None:
        src = (ASSETS / "http/fleet/bootstrap.sh").read_text()
        for asset in pool_rpc.PROVISIONING_ASSETS.values():
            self.assertIn(asset, src)
        self.assertIn("node-name", src)
        self.assertIn("timers.target.wants", src)  # pre-existing pin

    def test_every_autoinstall_copy_installs_ntp_dropin(self) -> None:
        for path in AUTOINSTALL_COPIES:
            src = path.read_text()
            self.assertIn(ntp.DROPIN_NAME, src, str(path))
            self.assertIn(
                "/target" + ntp.DROPIN_TARGET, src, str(path))

    def test_rollback_asset_carries_slice1_compensations(self) -> None:
        src = (CONSOLE_ASSETS / "update-rollback.sh").read_text()
        self.assertIn("compensations", src)
        self.assertIn("node-admin", src)


if __name__ == "__main__":
    unittest.main()
