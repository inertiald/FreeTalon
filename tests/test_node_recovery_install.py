"""Node remote-recovery install/enable tests (CPU #44 install step).

The R1 pack rendered the recovery files; this step wires them in:
the install plan (freetalon/recovery/install.py), the firstboot and
bootstrap script wiring pinned to that plan, and the link guardian
integrated into the node console's poll loop (run_update_cycle).
The console is a single stdlib file on nodes, so its guardian is a
self-contained mirror of freetalon.recovery.link_guardian — these
tests pin the mirror's behaviour (debounce / cooldown / fabric
exclusion) so the two cannot drift silently.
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
from freetalon.recovery import boot_confirm, install, pack

CONSOLE_PATH = (
    Path(__file__).resolve().parents[1]
    / "freetalon" / "pairing" / "node_console.py"
)
MACHINE = "380ba450743e4e1eab75b10c222f892d"


class InstallPlanTests(unittest.TestCase):
    def test_plan_installs_pack_assets_to_pack_targets(self) -> None:
        plan = install.build_install_plan(watchdog_available=True)
        files = {s["target"] for s in plan["steps"]
                 if s["kind"] == "install-file"}
        self.assertEqual(files, set(install.ASSET_TARGETS.values()))
        self.assertEqual(files, {
            pack.SYSCTL_TARGET, pack.WATCHDOG_TARGET,
            "/etc/systemd/system/" + boot_confirm.SERVICE_NAME,
            "/etc/systemd/system/" + boot_confirm.TIMER_NAME,
        })

    def test_plan_without_watchdog_excludes_dropin_honestly(self) -> None:
        # Live nodes #1/#3: no /dev/watchdog* — no watchdog layer.
        plan = install.build_install_plan(watchdog_available=False)
        self.assertFalse(plan["watchdog_layer"])
        self.assertFalse(plan["hard_hang_self_recovery"])
        excluded = [s for s in plan["steps"] if s["kind"] == "excluded"]
        self.assertEqual(len(excluded), 1)
        self.assertEqual(excluded[0]["target"], pack.WATCHDOG_TARGET)
        self.assertIn("/dev/watchdog", excluded[0]["reason"])
        installed = {s["target"] for s in plan["steps"]
                     if s["kind"] == "install-file"}
        self.assertNotIn(pack.WATCHDOG_TARGET, installed)
        self.assertIn(pack.SYSCTL_TARGET, installed)

    def test_plan_sysctl_apply_and_timer_enable_steps(self) -> None:
        plan = install.build_install_plan(watchdog_available=False)
        apply_steps = [s for s in plan["steps"]
                       if s["kind"] == "sysctl-apply"]
        self.assertEqual(len(apply_steps), 1)
        self.assertEqual(apply_steps[0]["command"],
                         ["sysctl", "-p", pack.SYSCTL_TARGET])
        self.assertEqual(tuple(apply_steps[0]["command"]),
                         install.SYSCTL_APPLY_COMMAND)
        enable = [s for s in plan["steps"] if s["kind"] == "timer-enable"]
        self.assertEqual(len(enable), 1)
        self.assertEqual(enable[0]["commands"], [
            ["systemctl", "daemon-reload"],
            ["systemctl", "enable", boot_confirm.TIMER_NAME],
        ])
        self.assertEqual(
            enable[0]["offline_equivalent"],
            "/etc/systemd/system/timers.target.wants/"
            + boot_confirm.TIMER_NAME)


class ScriptWiringTests(unittest.TestCase):
    def test_firstboot_installs_applies_and_enables(self) -> None:
        src = (assets_root() / "http/firstboot/firstboot.sh").read_text()
        self.assertIn("60-freetalon-recovery.conf", src)
        self.assertIn("sysctl -p /etc/sysctl.d/60-freetalon-recovery.conf",
                      src)
        self.assertIn("freetalon-boot-confirm.service", src)
        self.assertIn("freetalon-boot-confirm.timer", src)
        self.assertIn("systemctl enable freetalon-boot-confirm.timer", src)
        self.assertIn("systemctl daemon-reload", src)
        # Watchdog drop-in gated on a device actually existing.
        self.assertIn("/dev/watchdog", src)
        self.assertIn("60-freetalon-watchdog.conf", src)

    def test_bootstrap_installs_pack_and_enables_timer_offline(self) -> None:
        src = (assets_root() / "http/fleet/bootstrap.sh").read_text()
        self.assertIn("60-freetalon-recovery.conf", src)
        self.assertIn("freetalon-boot-confirm.timer", src)
        self.assertIn("timers.target.wants", src)
        self.assertIn("/dev/watchdog", src)
        # Bootstrap never claims a live sysctl apply.
        self.assertIn("systemd-sysctl", src)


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
        "node_console_recovery_install_test", CONSOLE_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    patcher.stop()
    tmp.cleanup()
    return module


class ConsoleGuardianTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.console = _load_console()

    def _report(self, entries):
        return self.console._link_report_from_entries(entries)

    def _entry(self, name, driver, carrier="1", addr=(), route=False):
        return self.console._link_entry(
            name, driver=driver, carrier=carrier,
            operstate="up" if carrier == "1" else "down",
            ipv4_addresses=addr, is_default_route=route)

    def test_report_excludes_fabric_and_names_survivors(self) -> None:
        report = self._report([
            self._entry("enp89s0", "igc", addr=("10.50.0.151",),
                        route=True),
            self._entry("enx001", "cdc_ncm", carrier="1"),
            self._entry("enp1s0f0np0", "ice", addr=("10.99.0.1",)),
        ])
        self.assertEqual(report["addressed_interface"], "enp89s0")
        self.assertEqual(report["survivors"], ["enx001"])

    def test_guardian_cycle_debounces_then_redhcps(self) -> None:
        guardian = self.console._LinkGuardian(
            debounce_seconds=30, cooldown_seconds=300)
        healthy = self._report([
            self._entry("enp89s0", "igc", addr=("10.50.0.151",))])
        out = self.console.run_link_guardian_cycle(
            now=0, report=healthy, guardian=guardian,
            dhcp_runner=lambda survivors: None)
        self.assertEqual(out["action"], "none")
        lost = self._report([
            self._entry("enp89s0", "igc", carrier="0"),
            self._entry("enx001", "r8152", carrier="1")])
        out = self.console.run_link_guardian_cycle(
            now=10, report=lost, guardian=guardian,
            dhcp_runner=lambda survivors: None)
        self.assertEqual(out["action"], "wait")
        ran = []
        out = self.console.run_link_guardian_cycle(
            now=45, report=lost, guardian=guardian,
            dhcp_runner=ran.append)
        self.assertEqual(out["action"], "redhcp")
        self.assertEqual(out["interfaces"], ["enx001"])
        self.assertEqual(ran, [["enx001"]])

    def test_guardian_cycle_escalates_with_no_survivor(self) -> None:
        guardian = self.console._LinkGuardian(debounce_seconds=10)
        lost = self._report([
            self._entry("enp89s0", "igc", carrier="0")])
        self.console.run_link_guardian_cycle(
            now=0, report=lost, guardian=guardian,
            dhcp_runner=lambda survivors: None)
        out = self.console.run_link_guardian_cycle(
            now=20, report=lost, guardian=guardian,
            dhcp_runner=lambda survivors: None)
        self.assertEqual(out["action"], "escalate")

    def test_update_cycle_runs_guardian_in_poll_loop(self) -> None:
        calls = []
        with mock.patch.object(
                self.console, "run_link_guardian_cycle",
                lambda: calls.append(True)), \
             mock.patch.object(
                self.console, "fetch_update_bundle", lambda: None):
            outcome = self.console.run_update_cycle()
        self.assertEqual(outcome, "no-bundle")
        self.assertEqual(calls, [True])


if __name__ == "__main__":
    unittest.main()
