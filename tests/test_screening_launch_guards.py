"""Hermetic unit tests for freetalon.screening.launch_guards."""

from __future__ import annotations

import io
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace

from freetalon.screening.launch_guards import (
    assert_not_backward_push,
    check_sequencer_launch_discipline,
    main,
    sync_train_clone,
    wait_for_batch_preflight,
)


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


class TrainCloneSyncGuardTests(unittest.TestCase):
    def test_stale_local_branch_is_reset_to_origin_and_backward_push_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            origin = root / "origin.git"
            writer = root / "writer"
            clone = root / "train-clone"

            _git(root, "init", "--bare", str(origin))
            _git(root, "clone", str(origin), str(writer))
            _git(writer, "config", "user.email", "test@example.com")
            _git(writer, "config", "user.name", "Test")
            _git(writer, "checkout", "-b", "dev/train-a")
            (writer / "a.txt").write_text("v1\n", encoding="utf-8")
            _git(writer, "add", "a.txt")
            _git(writer, "commit", "-m", "v1")
            _git(writer, "push", "-u", "origin", "dev/train-a")
            v1_sha = _git(writer, "rev-parse", "HEAD")

            # Train driver clones once and checks out dev/train-a at v1.
            _git(root, "clone", str(origin), str(clone))
            _git(clone, "checkout", "dev/train-a")
            self.assertEqual(_git(clone, "rev-parse", "HEAD"), v1_sha)

            # Another commit lands on origin/dev/train-a (like c709d6d over cd003d8).
            (writer / "a.txt").write_text("v2\n", encoding="utf-8")
            _git(writer, "add", "a.txt")
            _git(writer, "commit", "-m", "v2")
            _git(writer, "push", "origin", "dev/train-a")
            v2_sha = _git(writer, "rev-parse", "HEAD")

            # Fetch only (without reset): pushing stale v1 MUST be refused.
            _git(clone, "fetch", "origin", "dev/train-a")
            backward = assert_not_backward_push(clone, "dev/train-a", target_sha=v1_sha)
            self.assertFalse(backward.ok)
            self.assertFalse(backward.is_ancestor)
            self.assertIn("REFUSED", backward.detail)

            # sync_train_clone resets stale local branch hard to origin/dev/train-a.
            synced = sync_train_clone(clone, "dev/train-a")
            self.assertTrue(synced.ok)
            self.assertTrue(synced.was_stale)
            self.assertEqual(synced.before_sha, v1_sha)
            self.assertEqual(synced.after_sha, v2_sha)
            self.assertEqual(_git(clone, "rev-parse", "HEAD"), v2_sha)

            # Now pushing v2 (or a descendant of v2) passes the backward-push guard.
            forward = assert_not_backward_push(clone, "dev/train-a", target_sha="HEAD")
            self.assertTrue(forward.ok)
            self.assertTrue(forward.is_ancestor)


class SequencerLaunchDisciplineTests(unittest.TestCase):
    def test_rejects_root_launch_and_root_owned_grading_artifacts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            grading = root / ".grading"
            grading.mkdir()
            poisoned = grading / "task-base-run1"
            poisoned.mkdir()
            log_file = root / "driver.log"
            log_file.write_text("ok\n", encoding="utf-8")

            # Fake stat reporting root ownership on poisoned child only.
            def fake_stat(p: Path):
                return SimpleNamespace(st_uid=0 if p == poisoned else 1000)

            res = check_sequencer_launch_discipline(
                [grading, log_file],
                expected_user="seeker",
                current_uid=0,
                current_user="root",
                stat_fn=fake_stat,
                writable_fn=lambda p: p != poisoned,
            )
            self.assertFalse(res.ok)
            codes = {v.code for v in res.violations}
            self.assertIn("root_launch_forbidden", codes)
            self.assertIn("unexpected_user", codes)
            self.assertIn("root_owned_artifact", codes)
            self.assertIn("not_writable", codes)

    def test_passes_clean_seeker_launch_with_existing_and_pending_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            grading = root / ".grading"
            grading.mkdir()
            pending_log = root / "logs" / "new-run.log"

            res = check_sequencer_launch_discipline(
                [grading, pending_log],
                expected_user="seeker",
                current_uid=1000,
                current_user="seeker",
                stat_fn=lambda _p: SimpleNamespace(st_uid=1000),
                writable_fn=lambda _p: True,
            )
            self.assertTrue(res.ok)
            self.assertEqual(res.violations, ())
            self.assertIn(str(grading), res.checked_paths)
            self.assertIn(str(root), res.checked_paths)


class BatchPreflightWaitTests(unittest.TestCase):
    def test_waits_for_both_cooldown_and_ollama_empty(self) -> None:
        now = [0.0]
        temps = iter([63.0, 59.0, 56.5, 55.0])
        models = iter([["bms2-s22"], ["bms2-s22"], ["bms2-s22"], []])

        def fake_sleep(dt: float) -> None:
            now[0] += dt

        res = wait_for_batch_preflight(
            read_temp_c=lambda: next(temps),
            read_ollama_models=lambda: next(models),
            max_temp_c=58.0,
            timeout_s=120.0,
            poll_interval_s=5.0,
            sleep_fn=fake_sleep,
            clock_fn=lambda: now[0],
        )
        self.assertTrue(res.ok)
        self.assertEqual(res.polls, 4)
        self.assertEqual(res.last_temp_c, 55.0)
        self.assertEqual(res.last_models, ())
        self.assertAlmostEqual(res.elapsed_s, 15.0)

    def test_times_out_with_structured_reason_when_still_hot_or_resident(self) -> None:
        now = [0.0]

        def fake_sleep(dt: float) -> None:
            now[0] += dt

        res = wait_for_batch_preflight(
            read_temp_c=lambda: 64.0,
            read_ollama_models=lambda: ["bms2-s22"],
            max_temp_c=58.0,
            timeout_s=10.0,
            poll_interval_s=5.0,
            sleep_fn=fake_sleep,
            clock_fn=lambda: now[0],
        )
        self.assertFalse(res.ok)
        self.assertIn("temp=64.0C", res.reason)
        self.assertIn("bms2-s22", res.reason)


class LaunchGuardsCliTests(unittest.TestCase):
    def test_cli_sync_clone_json_exit_zero(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            origin = root / "origin.git"
            work = root / "work"
            _git(root, "init", "--bare", str(origin))
            _git(root, "clone", str(origin), str(work))
            _git(work, "config", "user.email", "test@example.com")
            _git(work, "config", "user.name", "Test")
            _git(work, "checkout", "-b", "dev/test")
            (work / "f.txt").write_text("hi\n", encoding="utf-8")
            _git(work, "add", "f.txt")
            _git(work, "commit", "-m", "init")
            _git(work, "push", "-u", "origin", "dev/test")

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = main(["sync-clone", "--repo", str(work), "--branch", "dev/test", "--json"])
            self.assertEqual(rc, 0)
            data = json.loads(buf.getvalue())
            self.assertTrue(data["ok"])
            self.assertFalse(data["was_stale"])


if __name__ == "__main__":
    unittest.main()
