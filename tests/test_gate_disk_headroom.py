"""Hermetic unit tests for scripts/gate_disk_headroom.py."""

from __future__ import annotations

import io
import json
import os
import tempfile
import time
import types
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from scripts import gate_disk_headroom as gdh


def _fake_statvfs(
    *,
    free_gib: float,
    total_gib: float = 100.0,
    free_inodes: int = 500_000,
    total_inodes: int = 1_000_000,
    block_size: int = 4096,
):
    total_blocks = int((total_gib * gdh.GIB) // block_size)
    free_blocks = int((free_gib * gdh.GIB) // block_size)
    return types.SimpleNamespace(
        f_frsize=block_size,
        f_bsize=block_size,
        f_blocks=total_blocks,
        f_bavail=free_blocks,
        f_favail=free_inodes,
        f_files=total_inodes,
    )


class TestGateDiskHeadroom(unittest.TestCase):
    def test_headroom_pass_and_fail_floors(self) -> None:
        ok_rep = gdh.check_gate_headroom(
            ["/tmp"],
            min_free_gib=10.0,
            min_free_inodes=50_000,
            max_used_pct=92.0,
            statvfs_fn=lambda _p: _fake_statvfs(free_gib=25.0, total_gib=100.0, free_inodes=200_000),
        )
        self.assertTrue(ok_rep.ok)
        self.assertEqual(len(ok_rep.checks), 1)
        self.assertEqual(ok_rep.checks[0].reasons, ())

        low_space = gdh.check_gate_headroom(
            ["/tmp"],
            min_free_gib=10.0,
            min_free_inodes=50_000,
            max_used_pct=92.0,
            statvfs_fn=lambda _p: _fake_statvfs(free_gib=4.2, total_gib=100.0, free_inodes=12_000),
        )
        self.assertFalse(low_space.ok)
        reasons_joined = " ".join(low_space.checks[0].reasons)
        self.assertIn("free_gib=", reasons_joined)
        self.assertIn("free_inodes=", reasons_joined)
        self.assertIn("used_pct=", reasons_joined)

    def test_headroom_nonexistent_child_uses_existing_parent(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            missing = Path(td) / "staging" / "future-cleanroom"
            res = gdh.check_path_headroom(
                missing,
                min_free_gib=1.0,
                statvfs_fn=lambda _p: _fake_statvfs(free_gib=20.0, total_gib=100.0),
            )
            self.assertFalse(res.exists)
            self.assertTrue(res.ok)
            self.assertEqual(res.resolved_path, str(Path(td).resolve()))

    def test_prune_respects_allowlist_keep_newest_age_and_active_lock(self) -> None:
        now = 1_800_000_000.0
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            def _make_dir(name: str, age_h: float, payload_bytes: int = 1024) -> Path:
                d = root / name
                d.mkdir()
                (d / "blob.bin").write_bytes(b"x" * payload_bytes)
                ts = now - age_h * 3600.0
                os.utime(d, (ts, ts))
                return d

            # Non-matching directory must never appear in candidates.
            _make_dir("important-user-data", age_h=96.0, payload_bytes=4096)

            # Matching directories with varying ages & lock states.
            newest_1 = _make_dir("cleanroom-new1", age_h=48.0, payload_bytes=2000)
            newest_2 = _make_dir("cleanroom-new2", age_h=50.0, payload_bytes=2000)
            old_locked = _make_dir("pr37-staging-locked", age_h=72.0, payload_bytes=3000)
            (old_locked / "gate.pid").write_text("424242\n", encoding="utf-8")
            old_dead_lock = _make_dir("suite-gate-stale-lock", age_h=80.0, payload_bytes=4096)
            (old_dead_lock / "gate.pid").write_text("999999\n", encoding="utf-8")
            old_unprotected = _make_dir("batch-1-clone", age_h=90.0, payload_bytes=8192)
            too_fresh = _make_dir("freetalon-test-fresh", age_h=2.0, payload_bytes=1024)

            cands = gdh.find_prunable_artifacts(
                [root],
                max_age_hours=24.0,
                keep_newest=2,
                now=now,
                pid_alive_fn=lambda pid: pid == 424242,
            )
            by_name = {c.name: c for c in cands}

            self.assertNotIn("important-user-data", by_name)
            # too_fresh (2h) and newest_1 (48h) are the 2 newest matching dirs.
            self.assertFalse(by_name[too_fresh.name].prunable)
            self.assertFalse(by_name[newest_1.name].prunable)
            self.assertTrue(by_name[newest_2.name].prunable)
            self.assertFalse(by_name[old_locked.name].prunable)
            self.assertIn("active_pid:424242", by_name[old_locked.name].skip_reason or "")
            self.assertTrue(by_name[old_dead_lock.name].prunable)
            self.assertTrue(by_name[old_unprotected.name].prunable)

            # Dry-run must NOT delete anything.
            dry = gdh.prune_artifacts(cands, apply=False)
            self.assertEqual(dry.deleted_paths, ())
            self.assertEqual(dry.reclaimed_bytes, 2000 + 4096 + 8192 + len("999999\n"))
            self.assertTrue(old_unprotected.exists())

            # Apply deletes ONLY the 3 prunable directories.
            applied = gdh.prune_artifacts(cands, apply=True)
            self.assertEqual(len(applied.deleted_paths), 3)
            self.assertFalse(newest_2.exists())
            self.assertFalse(old_dead_lock.exists())
            self.assertFalse(old_unprotected.exists())
            self.assertTrue(old_locked.exists())
            self.assertTrue(newest_1.exists())
            self.assertTrue((root / "important-user-data").exists())

    def test_prune_skips_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "staging"
            outside = Path(td) / "outside_precious"
            root.mkdir()
            outside.mkdir()
            (outside / "keep.txt").write_text("do not delete", encoding="utf-8")
            link = root / "cleanroom-symlink"
            link.symlink_to(outside)

            cands = gdh.find_prunable_artifacts([root], max_age_hours=0.0, keep_newest=0)
            self.assertEqual(len(cands), 1)
            self.assertFalse(cands[0].prunable)
            self.assertEqual(cands[0].skip_reason, "symlink_skipped")

            rep = gdh.prune_artifacts(cands, apply=True)
            self.assertEqual(rep.deleted_paths, ())
            self.assertTrue((outside / "keep.txt").exists())

    def test_classify_enospc_overrides_cascading_test_errors(self) -> None:
        log = (
            "ERROR: test_sqlite_store (tests.test_run_store.TestRunStore)\n"
            "Traceback (most recent call last):\n"
            "sqlite3.OperationalError: database or disk is full\n"
            "OSError: [Errno 28] No space left on device\n"
            "FAILED (errors=12)\n"
        )
        res = gdh.classify_gate_failure(log, exit_code=1)
        self.assertEqual(res.category, "INFRA_ENOSPC")
        self.assertFalse(res.should_bisect)
        self.assertEqual(res.recommended_action, "prune_and_retry_gate")
        self.assertTrue(len(res.matched_signatures) >= 2)

    def test_classify_transient_vs_code_regression_vs_pass(self) -> None:
        transient = gdh.classify_gate_failure(
            "ssh: connect to host freetalon-9c2c port 22: Connection timed out\n",
            exit_code=255,
        )
        self.assertEqual(transient.category, "INFRA_TRANSIENT")
        self.assertFalse(transient.should_bisect)

        reg = gdh.classify_gate_failure(
            "FAIL: test_router (tests.test_api.TestApi)\nAssertionError: 200 != 500\nFAILED (failures=1)\n",
            exit_code=1,
        )
        self.assertEqual(reg.category, "CODE_REGRESSION")
        self.assertTrue(reg.should_bisect)
        self.assertEqual(reg.recommended_action, "run_halve_bisect")

        ok = gdh.classify_gate_failure("Ran 4600 tests in 120.4s\n\nOK\n", exit_code=0)
        self.assertEqual(ok.category, "PASS")
        self.assertFalse(ok.should_bisect)

    def test_cli_json_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            log_path = Path(td) / "gate.log"
            log_path.write_text("fatal: write error: No space left on device\n", encoding="utf-8")

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = gdh.main(["classify-log", "--log", str(log_path), "--exit-code", "1", "--json"])
            self.assertEqual(rc, 0)
            parsed = json.loads(buf.getvalue())
            self.assertEqual(parsed["category"], "INFRA_ENOSPC")
            self.assertFalse(parsed["should_bisect"])

            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = gdh.main(["check", td, "--min-free-gib", "0.0001", "--min-free-inodes", "1", "--max-used-pct", "99.99", "--json"])
            self.assertEqual(rc2, 0)
            parsed2 = json.loads(buf2.getvalue())
            self.assertTrue(parsed2["ok"])


if __name__ == "__main__":
    unittest.main()
