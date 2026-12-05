"""Node console root-LV grow tests (console 3.8).

The grow hook is exercised end to end against a fake LVM: an
injectable command runner stands in for findmnt/lvs/vgs/lvextend/
resize2fs and a fake statvfs for the mounted filesystem, so no
test touches a real disk. Covered: the sizing math (target = VG
minus the 10 GiB reserve, tolerance, never shrink), the guard
conditions (no flag, done-marker, sandboxed), the safe skips
(non-LVM layout, unsupported filesystem, tiny VG), the failure
paths (extend failure, verification failure — both leave the flag
and write no marker), and the verified-success path that alone
earns the done-marker.
"""

from __future__ import annotations

import importlib.util
import json
import os
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

CONSOLE_PATH = (
    Path(__file__).resolve().parents[1]
    / "freetalon" / "pairing" / "node_console.py"
)
MACHINE = "380ba450743e4e1eab75b10c222f892d"
GIB = 1024 ** 3
VG_SIZE = 1_020_932_390_912          # ~951 GiB VG (1 TB NVMe fleet disk)
SMALL_LV = 100 * GIB                 # the autoinstall default root LV
SOURCE = "/dev/mapper/ubuntu--vg-ubuntu--lv"


def _load_console():
    spec = importlib.util.spec_from_file_location(
        "node_console_grow_under_test", CONSOLE_PATH
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeLvm:
    """A runner(argv) -> (rc, output) double for the LVM probe and
    grow commands. lv_size mutates on a successful lvextend, exactly
    like the real thing; fs_total mutates on a successful filesystem
    grow unless grow_fs is False (the unverified case)."""

    def __init__(self, lv_size=SMALL_LV, vg_size=VG_SIZE,
                 fstype="ext4", source=SOURCE, lvextend_rc=0,
                 resize_rc=0, grow_fs=True, fs_overhead_frac=0.0):
        self.lv_size = lv_size
        self.vg_size = vg_size
        self.fstype = fstype
        self.source = source
        self.lvextend_rc = lvextend_rc
        self.resize_rc = resize_rc
        self.grow_fs = grow_fs
        self.fs_overhead_frac = fs_overhead_frac
        self.fs_total = self._fs_for(lv_size)
        self.calls = []

    def _fs_for(self, lv_size):
        if self.fs_overhead_frac:
            return int(lv_size * (1 - self.fs_overhead_frac))
        return lv_size - GIB // 2

    def __call__(self, argv):
        self.calls.append(list(argv))
        tool = argv[0]
        if tool == "findmnt":
            return 0, "%s %s\n" % (self.source, self.fstype)
        if tool == "lvs":
            return 0, "%d ubuntu-vg\n" % (self.lv_size,)
        if tool == "vgs":
            return 0, "%d\n" % (self.vg_size,)
        if tool == "lvextend":
            if self.lvextend_rc != 0:
                return self.lvextend_rc, "simulated lvextend failure"
            size_arg = argv[argv.index("--size") + 1]
            self.lv_size = int(size_arg.rstrip("B"))
            return 0, "Logical volume successfully extended"
        if tool in ("resize2fs", "xfs_growfs"):
            if self.resize_rc != 0:
                return self.resize_rc, "simulated fs grow failure"
            if self.grow_fs:
                self.fs_total = self._fs_for(self.lv_size)
            return 0, "filesystem resized"
        raise AssertionError("unexpected command: %r" % (argv,))

    def statvfs(self, _path):
        return types.SimpleNamespace(
            f_blocks=self.fs_total // 4096, f_frsize=4096)

    def called(self, tool):
        return [c for c in self.calls if c[0] == tool]


class NodeConsoleGrowTests(unittest.TestCase):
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
        # The loader's sandbox env marks the module sandboxed (the
        # guard that keeps demos/tests off real systems). These
        # tests inject a fake runner and a fake statvfs, so nothing
        # can reach a real disk; lift the sandbox flag to exercise
        # the cycle itself.
        self.console._UPDATE_SANDBOXED = False
        os.makedirs(self.console.ETC, exist_ok=True)
        os.makedirs(self.console.VAR, exist_ok=True)

    # -- helpers -----------------------------------------------------

    def _flag(self) -> None:
        Path(self.console.GROW_FLAG).write_text("grow\n")

    def _marker(self):
        path = Path(self.console.GROW_DONE)
        if not path.exists():
            return None
        return json.loads(path.read_text())

    def _cycle(self, fake: FakeLvm) -> str:
        return self.console.run_grow_root_cycle(
            runner=fake, statvfs=fake.statvfs)

    # -- pure sizing math ---------------------------------------------

    def test_target_bytes_math(self) -> None:
        c = self.console
        self.assertEqual(
            c._grow_target_bytes(VG_SIZE), VG_SIZE - 10 * GIB)
        self.assertIsNone(c._grow_target_bytes(10 * GIB))
        self.assertIsNone(c._grow_target_bytes(10 * GIB - 1))
        self.assertIsNone(c._grow_target_bytes(None))
        self.assertEqual(
            c._grow_target_bytes(100 * GIB, reserve=5 * GIB),
            95 * GIB)

    def test_decision_grow_sized_skip_and_never_shrink(self) -> None:
        c = self.console
        target = VG_SIZE - 10 * GIB
        self.assertEqual(c._grow_decision(SMALL_LV, VG_SIZE),
                         ("grow", target))
        self.assertEqual(c._grow_decision(target, VG_SIZE),
                         ("sized", target))
        # Within tolerance below target still counts as sized.
        self.assertEqual(
            c._grow_decision(target - c.GROW_TOLERANCE_BYTES, VG_SIZE),
            ("sized", target))
        # Above target: sized, never a shrink.
        self.assertEqual(c._grow_decision(target + 50 * GIB, VG_SIZE),
                         ("sized", target))
        self.assertEqual(c._grow_decision(SMALL_LV, 8 * GIB),
                         ("skip", "vg-too-small"))

    # -- probe parsing --------------------------------------------------

    def test_probe_parses_standard_layout(self) -> None:
        fake = FakeLvm()
        probe = self.console._probe_root_lv(runner=fake)
        self.assertEqual(probe["lv_path"], SOURCE)
        self.assertEqual(probe["fstype"], "ext4")
        self.assertEqual(probe["lv_size"], SMALL_LV)
        self.assertEqual(probe["vg_name"], "ubuntu-vg")
        self.assertEqual(probe["vg_size"], VG_SIZE)

    def test_probe_rejects_non_lvm_and_garbage(self) -> None:
        fake = FakeLvm(source="/dev/nvme0n1p3")
        self.assertIsNone(self.console._probe_root_lv(runner=fake))

        def garbage(argv):
            return 0, "not numbers at all\n"

        fake2 = FakeLvm()

        def flaky(argv):
            if argv[0] == "lvs":
                return 0, "?? ubuntu-vg\n"
            return fake2(argv)

        self.assertIsNone(self.console._probe_root_lv(runner=flaky))
        self.assertIsNone(self.console._probe_root_lv(runner=garbage))

    # -- cycle guards ---------------------------------------------------

    def test_cycle_no_flag_runs_nothing(self) -> None:
        fake = FakeLvm()
        self.assertEqual(self._cycle(fake), "no-flag")
        self.assertEqual(fake.calls, [])
        self.assertIsNone(self._marker())

    def test_cycle_done_marker_short_circuits(self) -> None:
        self._flag()
        Path(self.console.GROW_DONE).write_text("{}")
        fake = FakeLvm()
        self.assertEqual(self._cycle(fake), "done")
        self.assertEqual(fake.calls, [])

    def test_cycle_sandboxed_by_default(self) -> None:
        self.console._UPDATE_SANDBOXED = True
        self._flag()
        fake = FakeLvm()
        self.assertEqual(self._cycle(fake), "sandboxed")
        self.assertEqual(fake.calls, [])

    # -- safe skips -------------------------------------------------------

    def test_cycle_non_lvm_layout_skips_safely(self) -> None:
        self._flag()
        fake = FakeLvm(source="/dev/nvme0n1p3")
        self.assertEqual(self._cycle(fake), "skip-layout")
        self.assertEqual(fake.called("lvextend"), [])
        self.assertIsNone(self._marker())
        # The flag survives: a skip is not a success.
        self.assertTrue(Path(self.console.GROW_FLAG).exists())

    def test_cycle_unsupported_fstype_skips_before_extending(self) -> None:
        self._flag()
        fake = FakeLvm(fstype="btrfs")
        self.assertEqual(self._cycle(fake), "skip-fstype")
        self.assertEqual(fake.called("lvextend"), [])
        self.assertIsNone(self._marker())

    def test_cycle_tiny_vg_skips(self) -> None:
        self._flag()
        fake = FakeLvm(lv_size=4 * GIB, vg_size=8 * GIB)
        self.assertEqual(self._cycle(fake), "skip")
        self.assertEqual(fake.called("lvextend"), [])
        self.assertIsNone(self._marker())

    # -- the grow itself ---------------------------------------------------

    def test_cycle_grows_verifies_and_marks_done(self) -> None:
        self._flag()
        fake = FakeLvm()
        self.assertEqual(self._cycle(fake), "grown")
        target = VG_SIZE - 10 * GIB
        extends = fake.called("lvextend")
        self.assertEqual(len(extends), 1)
        self.assertIn("--size", extends[0])
        self.assertEqual(
            extends[0][extends[0].index("--size") + 1], "%dB" % (target,))
        self.assertEqual(extends[0][-1], SOURCE)
        self.assertEqual(len(fake.called("resize2fs")), 1)
        marker = self._marker()
        self.assertIsNotNone(marker)
        self.assertEqual(marker["lv_size"], target)
        self.assertEqual(marker["target"], target)
        self.assertEqual(marker["vg_name"], "ubuntu-vg")
        # A second cycle is a no-op behind the marker.
        fake2 = FakeLvm(lv_size=target)
        self.assertEqual(self._cycle(fake2), "done")
        self.assertEqual(fake2.calls, [])

    def test_cycle_grows_with_ext4_scale_overhead(self) -> None:
        # Regression (live, 2026-12-04): on the fleet's 1 TB disks
        # the grown ext4 reports ~1.6% under its LV (15.3 GiB on
        # 941 GiB) — a fixed 2 GiB verification slack rejected a
        # grow that had in fact succeeded. The slack scales with
        # the LV; this overhead shape must verify as grown.
        self._flag()
        fake = FakeLvm(fs_overhead_frac=0.0163)
        self.assertEqual(self._cycle(fake), "grown")
        self.assertIsNotNone(self._marker())

    def test_cycle_xfs_uses_xfs_growfs_on_mountpoint(self) -> None:
        self._flag()
        fake = FakeLvm(fstype="xfs")
        self.assertEqual(self._cycle(fake), "grown")
        grows = fake.called("xfs_growfs")
        self.assertEqual(len(grows), 1)
        self.assertEqual(grows[0][-1], "/")
        self.assertEqual(fake.called("resize2fs"), [])

    def test_cycle_already_sized_marks_done_without_extending(self) -> None:
        self._flag()
        target = VG_SIZE - 10 * GIB
        fake = FakeLvm(lv_size=target)
        self.assertEqual(self._cycle(fake), "sized")
        self.assertEqual(fake.called("lvextend"), [])
        self.assertEqual(fake.called("resize2fs"), [])
        self.assertIsNotNone(self._marker())

    # -- failures: loud, flag kept, no marker ------------------------------

    def test_cycle_lvextend_failure(self) -> None:
        self._flag()
        fake = FakeLvm(lvextend_rc=5)
        self.assertEqual(self._cycle(fake), "failed")
        self.assertEqual(fake.called("resize2fs"), [])
        self.assertIsNone(self._marker())
        self.assertTrue(Path(self.console.GROW_FLAG).exists())

    def test_cycle_resize_failure(self) -> None:
        self._flag()
        fake = FakeLvm(resize_rc=1)
        self.assertEqual(self._cycle(fake), "failed")
        self.assertIsNone(self._marker())

    def test_cycle_unverified_when_filesystem_does_not_grow(self) -> None:
        self._flag()
        fake = FakeLvm(grow_fs=False)
        self.assertEqual(self._cycle(fake), "unverified")
        self.assertIsNone(self._marker())
        self.assertTrue(Path(self.console.GROW_FLAG).exists())


if __name__ == "__main__":
    unittest.main()
