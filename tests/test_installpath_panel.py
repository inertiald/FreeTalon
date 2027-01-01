"""Hermetic unit tests for Install Pathway Slice 2 (freetalon.installpath.panel + dashboard.py wiring)."""

from __future__ import annotations

import ast
import tempfile
import unittest
from pathlib import Path

from freetalon.installpath import (
    HOST_OS_LINUX,
    HOST_OS_MACOS,
    HOST_OS_WINDOWS,
    INSTALL_QUESTION,
    TARGET_ANOTHER_COMPUTER,
    TARGET_KEEP_OS,
    TARGET_PARTITION,
    TARGET_WHOLE_DISK,
    VALID_HOST_OSES,
    VALID_TARGETS,
    InstallPanelError,
    MobileTokenStore,
    ProvisioningWindowController,
    build_install_plan,
    detect_host_os,
    list_claimed_devices,
    normalize_mac,
    revoke_claimed_device,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


class FakeClock:
    def __init__(self, start: float = 1_750_000_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class InstallPanelFlowTests(unittest.TestCase):
    def test_all_targets_and_oses_build_clean_plans(self) -> None:
        for target in VALID_TARGETS:
            for host_os in VALID_HOST_OSES:
                plan = build_install_plan(
                    target,
                    host_os=host_os,
                    sha256="a" * 64,
                    mode="desktop",
                )
                self.assertEqual(plan.question, INSTALL_QUESTION)
                self.assertEqual(plan.target, target)
                self.assertEqual(plan.host_os, host_os)
                self.assertGreaterEqual(len(plan.steps), 2)
                serialized = plan.to_dict()
                self.assertEqual(serialized["target"], target)
                self.assertEqual(len(serialized["steps"]), len(plan.steps))

    def test_per_os_media_commands_match_design_spec(self) -> None:
        linux_plan = build_install_plan(
            TARGET_WHOLE_DISK, host_os=HOST_OS_LINUX, sha256="b" * 64
        )
        linux_cmds = " ".join(s.command or "" for s in linux_plan.steps)
        self.assertIn("sha256sum -c", linux_cmds)
        self.assertIn("lsblk", linux_cmds)
        self.assertIn("dd if=", linux_cmds)
        self.assertTrue(any(s.destructive_confirm for s in linux_plan.steps))

        macos_plan = build_install_plan(
            TARGET_WHOLE_DISK, host_os=HOST_OS_MACOS, sha256="c" * 64
        )
        macos_cmds = " ".join(s.command or "" for s in macos_plan.steps)
        self.assertIn("shasum -a 256", macos_cmds)
        self.assertIn("diskutil unmountDisk", macos_cmds)
        self.assertIn("diskutil eject", macos_cmds)

        win_plan = build_install_plan(
            TARGET_WHOLE_DISK, host_os=HOST_OS_WINDOWS, sha256="d" * 64
        )
        win_cmds = " ".join(s.command or "" for s in win_plan.steps)
        win_notes = " ".join(s.note for s in win_plan.steps)
        self.assertIn("Invoke-WebRequest", win_cmds)
        self.assertIn("Get-FileHash -Algorithm SHA256", win_cmds)
        self.assertIn("Rufus", win_notes)
        self.assertIn("balenaEtcher", win_notes)

    def test_partition_target_includes_shrink_and_rejects_bcd_chainloading(self) -> None:
        for host_os, expected_tool in (
            (HOST_OS_WINDOWS, "diskmgmt.msc"),
            (HOST_OS_MACOS, "Disk Utility"),
            (HOST_OS_LINUX, "gparted"),
        ):
            plan = build_install_plan(TARGET_PARTITION, host_os=host_os)
            self.assertIn(expected_tool, (plan.steps[0].command or "") + plan.steps[0].note)
            self.assertTrue(
                any("BCD" in item and "Secure Boot" in item for item in plan.rejected_alternatives)
            )

    def test_another_computer_target_carries_seed_gate_and_mac(self) -> None:
        plan = build_install_plan(
            TARGET_ANOTHER_COMPUTER,
            host_os=HOST_OS_LINUX,
            seed_key="test-seed-label-for-panel",
            expected_mac="AA-BB-CC-DD-EE-FF",
            mode="compute",
        )
        notes = " ".join(s.note for s in plan.steps)
        self.assertIn("test-seed-label-for-panel", notes)
        self.assertIn("aa:bb:cc:dd:ee:ff", notes)
        self.assertIn("compute", notes)

    def test_validation_rejects_bad_inputs(self) -> None:
        with self.assertRaises(InstallPanelError):
            build_install_plan("invalid_target")
        with self.assertRaises(InstallPanelError):
            build_install_plan(TARGET_KEEP_OS, host_os="plan9")
        with self.assertRaises(InstallPanelError):
            build_install_plan(TARGET_WHOLE_DISK, mode="kiosk")
        with self.assertRaises(InstallPanelError):
            normalize_mac("not-a-mac")
        self.assertEqual(detect_host_os("darwin"), HOST_OS_MACOS)
        self.assertEqual(detect_host_os("win32"), HOST_OS_WINDOWS)
        self.assertEqual(detect_host_os("linux"), HOST_OS_LINUX)


class ClaimedDeviceManagementTests(unittest.TestCase):
    def test_list_and_revoke_claimed_devices_round_trip(self) -> None:
        clock = FakeClock()
        with tempfile.TemporaryDirectory() as tmp:
            store = MobileTokenStore(Path(tmp) / "mobile-store.json", now_fn=clock)
            cred_a = store.claim(store.mint(), device_label="Pat-iPhone")
            cred_b = store.claim(store.mint(), device_label="Lab-Pixel")

            devices = list_claimed_devices(store)
            self.assertEqual(len(devices), 2)
            labels = [d["label"] for d in devices]
            self.assertEqual(labels, ["Pat-iPhone", "Lab-Pixel"])

            first_id = devices[0]["id"]
            self.assertTrue(revoke_claimed_device(store, first_id))
            self.assertFalse(revoke_claimed_device(store, first_id))
            self.assertFalse(revoke_claimed_device(store, ""))
            self.assertIsNone(store.authenticate(cred_a))
            self.assertIsNotNone(store.authenticate(cred_b))
            remaining = list_claimed_devices(store)
            self.assertEqual([d["label"] for d in remaining], ["Lab-Pixel"])

    def test_list_claimed_devices_same_timestamp_order_is_deterministic(self) -> None:
        clock = FakeClock()
        expected = [f"Dev-{i}" for i in range(6)]
        with tempfile.TemporaryDirectory() as tmp:
            store_path = Path(tmp) / "mobile-store.json"
            store = MobileTokenStore(store_path, now_fn=clock)
            for label in expected:
                store.claim(store.mint(), device_label=label)
            # Reload from disk (sort_keys=True JSON) to verify tie-breaking survives persistence.
            reloaded = MobileTokenStore(store_path, now_fn=clock)
            self.assertEqual([d["label"] for d in list_claimed_devices(store)], expected)
            self.assertEqual([d["label"] for d in list_claimed_devices(reloaded)], expected)


class ProvisioningWindowControllerTests(unittest.TestCase):
    def test_start_status_expiry_and_stop_lifecycle(self) -> None:
        clock = FakeClock(1_750_000_000.0)
        started: list[dict[str, object]] = []
        stopped: list[object] = []

        def _fake_start(cfg: dict[str, object]) -> str:
            started.append(cfg)
            return "proc-42"

        def _fake_stop(handle: object) -> None:
            stopped.append(handle)

        ctrl = ProvisioningWindowController(
            now_fn=clock,
            start_fn=_fake_start,
            stop_fn=_fake_stop,
        )
        self.assertFalse(ctrl.status().active)

        status, seed_key = ctrl.start(
            mode="compute",
            expected_macs=["AA:BB:CC:DD:EE:01"],
            ttl_seconds=300,
        )
        self.assertTrue(status.active)
        self.assertTrue(seed_key.startswith("k-"))
        self.assertEqual(status.seed_key_prefix, seed_key[:10])
        self.assertNotIn(seed_key, str(status.to_dict()))
        self.assertEqual(status.expected_macs, ("aa:bb:cc:dd:ee:01",))
        self.assertEqual(status.remaining_seconds, 300.0)
        self.assertEqual(len(started), 1)

        clock.advance(120.0)
        self.assertAlmostEqual(ctrl.status().remaining_seconds, 180.0)

        # Lazy expiry tears down cleanly via stop_fn.
        clock.advance(200.0)
        expired = ctrl.status()
        self.assertFalse(expired.active)
        self.assertEqual(expired.remaining_seconds, 0.0)
        self.assertEqual(stopped, ["proc-42"])

        # Explicit stop after re-start is idempotent.
        ctrl.start(mode="desktop", ttl_seconds=60)
        ctrl.stop()
        ctrl.stop()
        self.assertEqual(len(stopped), 2)
        self.assertFalse(ctrl.status().active)


class DashboardInstallPanelWiringTests(unittest.TestCase):
    def test_dashboard_parses_and_wires_slice2_install_panel(self) -> None:
        source = (REPO_ROOT / "dashboard.py").read_text(encoding="utf-8")
        ast.parse(source, filename="dashboard.py")
        self.assertIn("INSTALL_QUESTION", source)
        self.assertIn("build_install_plan", source)
        self.assertIn("list_claimed_devices", source)
        self.assertIn("revoke_claimed_device", source)
        self.assertIn("ProvisioningWindowController", source)


if __name__ == "__main__":
    unittest.main()