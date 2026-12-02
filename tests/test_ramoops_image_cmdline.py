"""Ramoops image-cmdline pins (BACKLOG #83, 2026-12-02).

Live survey (2026-12-02): nodes #1/#3 boot with
``BOOT_IMAGE=/vmlinuz-6.8.0-139-generic root=... ro console=tty0``
-- no ramoops.* parameters at all, so pstore is mounted with only
the stock EFI backend and a wedged node's crash record has nowhere
persistent to land. The R1 self-recovery pack already decides the
fragment (``freetalon.recovery.pack.ramoops_cmdline()``) and its
join checklist verifies it, but nothing in the image build ever
wrote it anywhere: kernel parameters are image parameters, not
bundle-deliverable (the node console allowlist has no GRUB target).

These tests pin the wiring: every autoinstall seed copy (template,
rendered payload, and the hand-maintained v4/bios variants, the
same four-copy pattern as the NIC allowlist pins) carries the
late-commands that write the fragment into the target's
/etc/default/grub.d and regenerate the target's grub.cfg, and the
installer kernel lines (grub.cfg / boot.ipxe) deliberately do NOT
carry it -- those boot the live installer, not the installed node.
"""
import importlib.util
import pathlib
import unittest

import yaml

REPO = pathlib.Path(__file__).resolve().parent.parent

# Load the recovery pack by path, not by package import: the pack
# module is dependency-free (json + typing), and loading it directly
# keeps this pin runnable on a stock node, whose python has yaml but
# not the hive's pydantic stack.
_spec = importlib.util.spec_from_file_location(
    "freetalon_recovery_pack", REPO / "freetalon" / "recovery" / "pack.py")
pack = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pack)
ASSETS = REPO / "freetalon" / "provisioning" / "assets"

USER_DATA_FILES = [
    ASSETS / "templates" / "http" / "autoinstall" / "user-data.tmpl",
    ASSETS / "http" / "autoinstall" / "user-data",
    ASSETS / "http" / "autoinstall-v4" / "user-data",
    ASSETS / "http" / "autoinstall-bios" / "user-data",
]

INSTALLER_KERNEL_FILES = [
    ASSETS / "templates" / "tftp" / "grub" / "grub.cfg.tmpl",
    ASSETS / "tftp" / "grub" / "grub.cfg",
    ASSETS / "templates" / "http" / "boot.ipxe.tmpl",
    ASSETS / "http" / "boot.ipxe",
]

GRUB_DROPIN = "/target/etc/default/grub.d/60-freetalon-ramoops.cfg"


def _late_commands(path):
    data = yaml.safe_load(path.read_text())
    return data["autoinstall"]["late-commands"]


class RamoopsImageCmdlineTests(unittest.TestCase):
    def test_fragment_matches_recovery_pack(self):
        # The seed must carry exactly the pack's decided fragment:
        # 1 MiB total, 16 KiB records, 16 KiB console, no pinned
        # address (pack design: identical on every node model).
        self.assertEqual(
            pack.ramoops_cmdline(),
            "ramoops.mem_size=1048576 ramoops.record_size=16384 "
            "ramoops.console_size=16384")

    def test_every_seed_copy_writes_grub_dropin(self):
        fragment = pack.ramoops_cmdline()
        for path in USER_DATA_FILES:
            with self.subTest(path=path.name):
                cmds = _late_commands(path)
                writes = [c for c in cmds if GRUB_DROPIN in c]
                self.assertEqual(len(writes), 1)
                self.assertIn(fragment, writes[0])
                self.assertIn("GRUB_CMDLINE_LINUX_DEFAULT", writes[0])

    def test_update_grub_runs_after_dropin_write(self):
        for path in USER_DATA_FILES:
            with self.subTest(path=path.name):
                cmds = _late_commands(path)
                write_idx = next(
                    i for i, c in enumerate(cmds) if GRUB_DROPIN in c)
                grub_idx = next(
                    i for i, c in enumerate(cmds)
                    if "update-grub" in c)
                self.assertGreater(grub_idx, write_idx)

    def test_installer_kernel_lines_carry_no_ramoops(self):
        for path in INSTALLER_KERNEL_FILES:
            with self.subTest(path=path.name):
                self.assertNotIn("ramoops", path.read_text())


if __name__ == "__main__":
    unittest.main()
