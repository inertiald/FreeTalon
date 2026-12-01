"""QEMU NIC allowlist pins (2026-11-29, Pat's direction).

virtio_net / e1000 joined the management-NIC driver allowlist so
QEMU-born test nodes can get DHCP from the seed and be tested end to
end. The fabric drivers (ice / mlx5_core) must NEVER become
DHCP-eligible: they are reserved for the static ring config.

The allowlist materializes in several files (the autoinstall template,
its rendered payload, the hand-maintained v4/bios payloads, the
installed-node netplan asset, and the console's MGMT_DRIVERS). These
tests pin every copy to the same set so the copies cannot drift apart
silently.

cdc_ncm joined 2026-11-30: node #2's AX88179B USB adapter binds
cdc_ncm (not ax88179_178a), and with cdc_ncm missing from the
allowlist its USB management path sat dark while the adapter's
link lights showed link and activity.
"""
import pathlib
import re
import unittest

import yaml

REPO = pathlib.Path(__file__).resolve().parent.parent
ASSETS = REPO / "freetalon" / "provisioning" / "assets"

NETPLAN_FILES = [
    ASSETS / "templates" / "http" / "autoinstall" / "user-data.tmpl",
    ASSETS / "http" / "autoinstall" / "user-data",
    ASSETS / "http" / "autoinstall-v4" / "user-data",
    ASSETS / "http" / "autoinstall-bios" / "user-data",
    ASSETS / "00-freetalon.yaml",
]

EXPECTED_MGMT = {
    "igc", "e1000e", "igb", "r8152", "ax88179_178a", "cdc_ether", "cdc_ncm",
    "virtio_net", "e1000",
}
EXPECTED_FABRIC = {"ice", "mlx5_core"}


def _driver_lists_from_text(text):
    """Extract (mgmt_drivers, fabric_drivers) from a netplan-bearing file.

    Works on raw text so the unrendered template (with {{PLACEHOLDER}}
    tokens) is pinned exactly like the rendered payloads.
    """
    stanzas = {}
    current = None
    in_driver_list = False
    for line in text.splitlines():
        m = re.match(r"^(\s*)(mgmt|fabric):\s*$", line)
        if m:
            current = m.group(2)
            stanzas[current] = {"drivers": [], "dhcp4": None}
            in_driver_list = False
            continue
        if current is None:
            continue
        if re.match(r"^\s*driver:\s*$", line):
            in_driver_list = True
            continue
        if in_driver_list:
            item = re.match(r'^\s*-\s*"([^"]+)"\s*$', line)
            if item:
                stanzas[current]["drivers"].append(item.group(1))
                continue
            in_driver_list = False
        d = re.match(r"^\s*dhcp4:\s*(true|false)\s*$", line)
        if d:
            stanzas[current]["dhcp4"] = d.group(1) == "true"
    mgmt = stanzas.get("mgmt", {})
    fabric = stanzas.get("fabric", {})
    return mgmt, fabric


class QemuNicAllowlistTests(unittest.TestCase):
    def test_console_mgmt_drivers_include_qemu_nics(self):
        from freetalon.pairing import node_console

        self.assertIn("virtio_net", node_console.MGMT_DRIVERS)
        self.assertIn("e1000", node_console.MGMT_DRIVERS)
        self.assertIn("cdc_ncm", node_console.MGMT_DRIVERS)
        self.assertEqual(set(node_console.MGMT_DRIVERS), EXPECTED_MGMT)

    def test_console_mgmt_drivers_exclude_fabric(self):
        from freetalon.pairing import node_console

        self.assertNotIn("ice", node_console.MGMT_DRIVERS)
        self.assertNotIn("mlx5_core", node_console.MGMT_DRIVERS)

    def test_every_netplan_copy_admits_qemu_nics(self):
        for path in NETPLAN_FILES:
            with self.subTest(path=path.name):
                mgmt, _ = _driver_lists_from_text(path.read_text(encoding="utf-8"))
                self.assertIn("virtio_net", mgmt["drivers"])
                self.assertIn("e1000", mgmt["drivers"])
                self.assertIn("cdc_ncm", mgmt["drivers"])
                self.assertTrue(mgmt["dhcp4"])

    def test_every_netplan_copy_keeps_fabric_dark(self):
        for path in NETPLAN_FILES:
            with self.subTest(path=path.name):
                mgmt, fabric = _driver_lists_from_text(
                    path.read_text(encoding="utf-8")
                )
                self.assertEqual(set(fabric["drivers"]), EXPECTED_FABRIC)
                self.assertFalse(fabric["dhcp4"])
                self.assertTrue(
                    EXPECTED_FABRIC.isdisjoint(set(mgmt["drivers"])),
                    "fabric driver leaked into the DHCP-eligible mgmt list",
                )

    def test_all_netplan_copies_agree(self):
        seen = []
        for path in NETPLAN_FILES:
            mgmt, fabric = _driver_lists_from_text(path.read_text(encoding="utf-8"))
            seen.append((set(mgmt["drivers"]), set(fabric["drivers"])))
        for drivers in seen:
            self.assertEqual(drivers, (EXPECTED_MGMT, EXPECTED_FABRIC))

    def test_shipped_netplan_asset_is_valid_yaml(self):
        data = yaml.safe_load(
            (ASSETS / "00-freetalon.yaml").read_text(encoding="utf-8")
        )
        ethernets = data["network"]["ethernets"]
        self.assertTrue(ethernets["mgmt"]["dhcp4"])
        self.assertFalse(ethernets["fabric"]["dhcp4"])


if __name__ == "__main__":
    unittest.main()
