"""Node remote-recovery R1 tests (design note 2026-11-30, CPU #22).

Covers the three R1 pieces built in freetalon/recovery/:
the self-recovery pack (sysctl / watchdog / pstore rendering and
per-node verification), boot confirm-or-restore (deadline decision
+ filesystem restore with update-rollback.sh semantics, and the
systemd assets pinned to the module renders), and the link guardian
(per-interface reporting, fabric exclusion, debounce/cooldown).
Also pins the node console bundle allowlist extension that makes
the pack deliverable as a signed bundle.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from freetalon.provisioning import assets_root
from freetalon.recovery import boot_confirm, link_guardian, pack

CONSOLE_PATH = (
    Path(__file__).resolve().parents[1]
    / "freetalon" / "pairing" / "node_console.py"
)
MACHINE = "380ba450743e4e1eab75b10c222f892d"


def _iso(epoch: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


class SelfRecoveryPackTests(unittest.TestCase):
    def test_sysctl_render_round_trip(self) -> None:
        text = pack.render_sysctl_conf()
        self.assertEqual(pack.parse_sysctl_conf(text),
                         dict(pack.SYSCTL_SETTINGS))
        self.assertEqual(pack.parse_sysctl_conf(text)["kernel.panic"], "10")

    def test_pack_files_and_watchdog_gating(self) -> None:
        with_wd = pack.build_self_recovery_pack(watchdog_available=True)
        self.assertEqual(set(with_wd["files"]), {
            pack.SYSCTL_TARGET, pack.WATCHDOG_TARGET,
            pack.CHECKLIST_TARGET, pack.POLKIT_TARGET})
        self.assertIn("RuntimeWatchdogSec=30s",
                      with_wd["files"][pack.WATCHDOG_TARGET])
        without = pack.build_self_recovery_pack(watchdog_available=False)
        self.assertNotIn(pack.WATCHDOG_TARGET, without["files"])
        self.assertIn(pack.SYSCTL_TARGET, without["files"])
        # The polkit rule is not a hardware layer: it ships either way.
        self.assertIn(pack.POLKIT_TARGET, without["files"])

    def test_polkit_render_is_scoped_to_node_user_and_logind(self) -> None:
        text = pack.render_polkit_rules()
        self.assertIn('subject.user == "%s"' % pack.POLKIT_NODE_USER, text)
        self.assertEqual(pack.POLKIT_NODE_USER, "node")
        for action in pack.POLKIT_ACTIONS:
            self.assertIn('action.id == "%s"' % action, text)
            self.assertTrue(action.startswith("org.freedesktop.login1."))
        self.assertIn("polkit.Result.YES", text)
        # Nothing beyond the six logind reboot/power-off actions.
        self.assertEqual(text.count("org.freedesktop.login1."),
                         len(pack.POLKIT_ACTIONS))
        self.assertNotIn("org.freedesktop.systemd1", text)
        self.assertNotIn("Result.AUTH", text)

    def test_verify_all_present(self) -> None:
        record = pack.verify_self_recovery(
            sysctl_values=dict(pack.SYSCTL_SETTINGS),
            watchdog_devices=["watchdog0"],
            cmdline="BOOT_IMAGE=/vmlinuz " + pack.ramoops_cmdline(),
            pstore_mounted=True)
        self.assertTrue(record["ok"])
        self.assertTrue(record["hard_hang_self_recovery"])
        self.assertEqual(record["watchdog"]["device"], "/dev/watchdog0")

    def test_verify_node_without_watchdog_is_honest(self) -> None:
        # The design's Q1 node shape: no /dev/watchdog* at all.
        record = pack.verify_self_recovery(
            sysctl_values=dict(pack.SYSCTL_SETTINGS),
            watchdog_devices=[],
            cmdline="BOOT_IMAGE=/vmlinuz " + pack.ramoops_cmdline(),
            pstore_mounted=True)
        self.assertFalse(record["ok"])
        self.assertFalse(record["hard_hang_self_recovery"])
        failed = [c["name"] for c in record["checks"] if not c["ok"]]
        self.assertEqual(failed, ["watchdog_device"])

    def test_verify_detects_unapplied_sysctls(self) -> None:
        record = pack.verify_self_recovery(
            sysctl_values={"kernel.panic": "0"},
            watchdog_devices=["watchdog"],
            cmdline="quiet", pstore_mounted=False)
        self.assertFalse(record["ok"])
        failed = {c["name"] for c in record["checks"] if not c["ok"]}
        self.assertIn("kernel.panic", failed)
        self.assertIn("kernel.hung_task_panic", failed)
        self.assertIn("ramoops.mem_size", failed)
        self.assertIn("pstore_mounted", failed)


class BootConfirmTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.updates = self.root / "var" / "updates"
        self.updates.mkdir(parents=True)
        self.live = self.root / "live"
        self.target = "/usr/local/lib/freetalon/node_console.py"
        (self.live / self.target.lstrip("/")).parent.mkdir(parents=True)
        (self.live / self.target.lstrip("/")).write_text("OLD CONSOLE\n")
        self.backup = self.updates / "backup-v2"
        mirror = self.backup / self.target.lstrip("/")
        mirror.parent.mkdir(parents=True)
        mirror.write_text("OLD CONSOLE\n")
        (self.live / self.target.lstrip("/")).write_text("NEW CONSOLE\n")

    def _write_pending(self, armed_at: float, version: str = "v2") -> None:
        pending = {
            "version": version,
            "backup_dir": str(self.backup),
            "files": [{"path": self.target, "existed": True}],
            "armed_at": _iso(armed_at),
        }
        (self.updates / "pending.json").write_text(json.dumps(pending))

    def test_no_pending_is_noop(self) -> None:
        out = boot_confirm.confirm_or_restore(self.updates, now=1_000.0)
        self.assertEqual(out["action"], "noop")

    def test_within_window_waits_and_touches_nothing(self) -> None:
        self._write_pending(armed_at=1_000.0)
        out = boot_confirm.confirm_or_restore(
            self.updates, now=1_100.0, root_prefix=str(self.live))
        self.assertEqual(out["action"], "wait")
        self.assertTrue((self.updates / "pending.json").is_file())
        self.assertEqual(
            (self.live / self.target.lstrip("/")).read_text(), "NEW CONSOLE\n")

    def test_expired_pending_restores_backups(self) -> None:
        self._write_pending(armed_at=1_000.0)
        restarted = []
        out = boot_confirm.confirm_or_restore(
            self.updates, now=1_000.0 + boot_confirm.CONFIRM_DEADLINE_SECONDS,
            root_prefix=str(self.live),
            restart_fn=lambda: restarted.append(True))
        self.assertEqual(out["action"], "restored")
        self.assertEqual(out["restored"], [self.target])
        self.assertEqual(
            (self.live / self.target.lstrip("/")).read_text(), "OLD CONSOLE\n")
        self.assertFalse((self.updates / "pending.json").exists())
        marker = json.loads((self.updates / "rolled-back.json").read_text())
        self.assertEqual(marker["version"], "v2")
        self.assertEqual(marker["via"], "boot-confirm-or-restore")
        self.assertEqual(restarted, [True])

    def test_created_file_is_removed_on_restore(self) -> None:
        new_target = "/etc/freetalon/recovery-checklist.json"
        live_new = self.live / new_target.lstrip("/")
        live_new.parent.mkdir(parents=True, exist_ok=True)
        live_new.write_text("{}\n")
        pending = {
            "version": "v3", "backup_dir": str(self.backup),
            "files": [{"path": new_target, "existed": False}],
            "armed_at": _iso(0.0),
        }
        (self.updates / "pending.json").write_text(json.dumps(pending))
        out = boot_confirm.confirm_or_restore(
            self.updates, now=10_000.0, root_prefix=str(self.live))
        self.assertEqual(out["action"], "restored")
        self.assertEqual(out["removed"], [new_target])
        self.assertFalse(live_new.exists())

    def test_unparseable_pending_is_left_in_place(self) -> None:
        (self.updates / "pending.json").write_text("{not json")
        out = boot_confirm.confirm_or_restore(self.updates, now=10_000.0)
        self.assertEqual(out["action"], "error")
        self.assertTrue((self.updates / "pending.json").is_file())

    def test_evaluate_undated_pending_restores(self) -> None:
        out = boot_confirm.evaluate_pending({"version": "v9"}, now=5.0)
        self.assertEqual(out["action"], "restore")
        self.assertEqual(out["reason"], "pending-undated")


class BootConfirmAssetTests(unittest.TestCase):
    def test_assets_match_module_renders(self) -> None:
        root = assets_root() / "http" / "console"
        self.assertEqual(
            (root / "freetalon-boot-confirm.service").read_text(),
            boot_confirm.render_boot_confirm_service())
        self.assertEqual(
            (root / "freetalon-boot-confirm.timer").read_text(),
            boot_confirm.render_boot_confirm_timer())
        self.assertEqual(
            (root / "60-freetalon-recovery.conf").read_text(),
            pack.render_sysctl_conf())
        self.assertEqual(
            (root / "60-freetalon-watchdog.conf").read_text(),
            pack.render_watchdog_conf())
        self.assertEqual(
            (root / "49-freetalon-reboot.rules").read_text(),
            pack.render_polkit_rules())
        self.assertEqual(
            (root / "recovery-checklist.json").read_text(),
            pack.render_checklist())


def _entry(name, driver, carrier="1", addr=(), route=False):
    return link_guardian.interface_entry(
        name, driver=driver, carrier=carrier,
        operstate="up" if carrier == "1" else "down",
        ipv4_addresses=addr, is_default_route=route)


class LinkGuardianTests(unittest.TestCase):
    def test_report_picks_addressed_and_survivors(self) -> None:
        report = link_guardian.build_interface_report([
            _entry("enp89s0", "igc", addr=("10.50.0.151",), route=True),
            _entry("enx001", "cdc_ncm", carrier="1"),
            _entry("enp1s0f0np0", "ice", addr=("10.99.0.1",)),
        ])
        self.assertEqual(report["addressed_interface"], "enp89s0")
        self.assertEqual(report["survivors"], ["enx001"])
        fabric = [e for e in report["interfaces"] if e["is_fabric"]]
        self.assertEqual(len(fabric), 1)
        self.assertFalse(fabric[0]["is_mgmt"])

    def test_fabric_address_never_counts_as_addressed(self) -> None:
        report = link_guardian.build_interface_report([
            _entry("enp1s0f0np0", "ice", addr=("10.99.0.1",)),
        ])
        self.assertIsNone(report["addressed_interface"])
        self.assertEqual(report["survivors"], [])

    def test_guardian_debounces_then_redhcps_survivor(self) -> None:
        guardian = link_guardian.LinkGuardian(
            debounce_seconds=30, cooldown_seconds=300)
        healthy = link_guardian.build_interface_report([
            _entry("enp89s0", "igc", addr=("10.50.0.151",))])
        self.assertEqual(guardian.observe(healthy, now=0)["action"], "none")
        lost = link_guardian.build_interface_report([
            _entry("enp89s0", "igc", carrier="0"),
            _entry("enx001", "r8152", carrier="1")])
        self.assertEqual(guardian.observe(lost, now=10)["action"], "wait")
        ran = []
        out = guardian.observe(lost, now=45, dhcp_runner=ran.append)
        self.assertEqual(out["action"], "redhcp")
        self.assertEqual(out["interfaces"], ["enx001"])
        self.assertEqual(out["lost_interface"], "enp89s0")
        self.assertEqual(ran, [["enx001"]])
        # Cooldown: a second loss right after acting waits.
        self.assertEqual(guardian.observe(lost, now=50)["action"], "wait")
        self.assertEqual(
            guardian.observe(lost, now=50)["reason"], "cooldown")

    def test_guardian_escalates_once_with_no_survivor(self) -> None:
        guardian = link_guardian.LinkGuardian(debounce_seconds=10)
        lost = link_guardian.build_interface_report([
            _entry("enp89s0", "igc", carrier="0")])
        self.assertEqual(guardian.observe(lost, now=0)["action"], "wait")
        out = guardian.observe(lost, now=20)
        self.assertEqual(out["action"], "escalate")
        self.assertEqual(guardian.observe(lost, now=30)["action"], "wait")

    def test_guardian_recovers_when_address_returns(self) -> None:
        guardian = link_guardian.LinkGuardian(debounce_seconds=10)
        lost = link_guardian.build_interface_report([
            _entry("enx001", "cdc_ncm", carrier="0")])
        guardian.observe(lost, now=0)
        healthy = link_guardian.build_interface_report([
            _entry("enx001", "cdc_ncm", addr=("10.50.0.126",))])
        out = guardian.observe(healthy, now=5)
        self.assertEqual(out["action"], "none")
        self.assertTrue(out["recovered"])

    def test_collect_report_from_fake_sysfs(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            base = Path(d)
            for name, driver in (("enp89s0", "igc"), ("enp1s0f0", "ice")):
                iface = base / name
                (iface / "device").mkdir(parents=True)
                os.symlink("/drivers/" + driver, iface / "device" / "driver")
                (iface / "carrier").write_text("1\n")
                (iface / "operstate").write_text("up\n")
            report = link_guardian.collect_interface_report(
                str(base), addresses={"enp89s0": ("10.50.0.187",)},
                default_route_iface="enp89s0")
        self.assertEqual(report["addressed_interface"], "enp89s0")
        self.assertEqual(report["survivors"], [])


class ConsoleAllowlistTests(unittest.TestCase):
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
        spec = importlib.util.spec_from_file_location(
            "node_console_recovery_test", CONSOLE_PATH)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.console = module

    def test_recovery_pack_targets_allowed(self) -> None:
        for path in (
            "/etc/sysctl.d/60-freetalon-recovery.conf",
            "/etc/systemd/system.conf.d/60-freetalon-watchdog.conf",
            "/etc/systemd/system/freetalon-boot-confirm.service",
            "/etc/systemd/system/freetalon-boot-confirm.timer",
            "/etc/freetalon/recovery-checklist.json",
            "/etc/polkit-1/rules.d/49-freetalon-reboot.rules",
        ):
            self.assertTrue(self.console._allowed_target(path), path)

    def test_authorized_keys_target_allowed_exactly(self) -> None:
        # The fleet access path (TRACKER #127): exactly the node
        # user's authorized_keys is a bundle target; every neighbour
        # stays refused.
        self.assertTrue(
            self.console._allowed_target("/home/node/.ssh/authorized_keys"))
        for path in (
            "/home/node/.ssh/config",
            "/home/node/.ssh/authorized_keys.bak",
            "/home/node/.ssh/sub/authorized_keys",
            "/home/other/.ssh/authorized_keys",
            "/home/node/authorized_keys",
            "/root/.ssh/authorized_keys",
        ):
            self.assertFalse(self.console._allowed_target(path), path)

    def test_allowlist_still_confined(self) -> None:
        for path in (
            "/etc/systemd/system/sshd.service",
            "/etc/systemd/system/freetalon-evil/../../etc/passwd",
            "/etc/sysctl.d/../passwd.conf",
            "/etc/passwd",
            "/etc/systemd/system.conf.d/evil.sh",
            "/usr/local/lib/freetalon/../../etc/shadow",
            # Polkit rules stay confined to the pack's own shape:
            # no freetalon name, no .rules suffix, no subdirs.
            "/etc/polkit-1/rules.d/50-other.rules",
            "/etc/polkit-1/rules.d/freetalon-evil.conf",
            "/etc/polkit-1/rules.d/sub/49-freetalon-reboot.rules",
        ):
            self.assertFalse(self.console._allowed_target(path), path)


if __name__ == "__main__":
    unittest.main()
