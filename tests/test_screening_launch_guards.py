"""Hermetic unit tests for freetalon.screening.launch_guards."""

from __future__ import annotations

import io
import json
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from freetalon.screening.launch_guards import (
    DEFAULT_RESIDENCY_REISSUE_INTERVAL_S,
    DEFAULT_RESIDENCY_TIMEOUT_S,
    LaunchGuardError,
    OllamaResidentEntry,
    assert_not_backward_push,
    check_sequencer_launch_discipline,
    main,
    parse_ollama_timestamp,
    reset_ollama_residency,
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


class ResidencyResetTests(unittest.TestCase):
    def test_defaults_meet_intake_bounds(self) -> None:
        self.assertGreaterEqual(DEFAULT_RESIDENCY_TIMEOUT_S, 120.0)
        self.assertAlmostEqual(DEFAULT_RESIDENCY_REISSUE_INTERVAL_S, 15.0)

    def test_parse_ollama_timestamp_handles_z_offsets_and_nanoseconds(self) -> None:
        ts_z = parse_ollama_timestamp("2027-01-02T08:41:12.123456789Z")
        ts_off = parse_ollama_timestamp("2027-01-02T00:41:12.123456789-08:00")
        self.assertIsNotNone(ts_z)
        self.assertIsNotNone(ts_off)
        assert ts_z is not None and ts_off is not None
        self.assertAlmostEqual(ts_z, ts_off, places=5)
        self.assertIsNone(parse_ollama_timestamp(""))
        self.assertIsNone(parse_ollama_timestamp("not-a-timestamp"))

    def test_past_expires_at_teardown_exceeding_30s_succeeds_with_15s_reissues(self) -> None:
        # Mirrors the Task B run 338 failure: 17.9 GB runner takes 42s to exit
        # after unload rewrites expires_at into the past.
        mono = [0.0]
        base_wall = 1_800_000_000.0
        unloads: list[tuple[float, str]] = []

        def fake_sleep(dt: float) -> None:
            mono[0] += dt

        def fake_ps() -> list[OllamaResidentEntry]:
            t = mono[0]
            if t >= 42.0:
                return []
            if t == 0.0:
                # Initial poll before first unload: active future expiry.
                return [OllamaResidentEntry(name="bms2-s22:latest", expires_at_epoch=base_wall + 300.0)]
            # After unload: expires_at rewritten into the past while runner tears down.
            return [OllamaResidentEntry(name="bms2-s22:latest", expires_at_epoch=base_wall - 5.0)]

        res = reset_ollama_residency(
            read_ps_entries=fake_ps,
            unload_model=lambda m: unloads.append((mono[0], m)),
            target_model="bms2-s22",
            timeout_s=120.0,
            poll_interval_s=2.0,
            reissue_interval_s=15.0,
            sleep_fn=fake_sleep,
            clock_fn=lambda: mono[0],
            wall_clock_fn=lambda: base_wall + mono[0],
        )
        self.assertTrue(res.ok)
        self.assertEqual(res.reason, "residency_cleared")
        self.assertAlmostEqual(res.elapsed_s, 42.0)
        self.assertEqual(res.teardown_observed_models, ("bms2-s22:latest",))
        self.assertEqual(res.aborted_refreshed_models, ())
        # Initial unload at t=0, re-issues at t=16 and t=32 (2s poll grid >= 15s).
        self.assertEqual(res.unload_requests, 3)
        self.assertEqual(res.reissue_count, 2)
        self.assertEqual([t for t, _ in unloads], [0.0, 16.0, 32.0])

    def test_aborts_immediately_when_teardown_model_gets_refreshed_future_expiry(self) -> None:
        mono = [0.0]
        base_wall = 1_800_000_000.0
        unloads: list[str] = []

        def fake_sleep(dt: float) -> None:
            mono[0] += dt

        def fake_ps() -> list[OllamaResidentEntry]:
            t = mono[0]
            if t == 0.0:
                return [OllamaResidentEntry(name="bms2-s22:latest", expires_at_epoch=base_wall + 300.0)]
            if t == 2.0:
                return [OllamaResidentEntry(name="bms2-s22:latest", expires_at_epoch=base_wall - 1.0)]
            # External caller reloaded the model -> future expires_at after teardown!
            return [OllamaResidentEntry(name="bms2-s22:latest", expires_at_epoch=base_wall + 600.0)]

        res = reset_ollama_residency(
            read_ps_entries=fake_ps,
            unload_model=lambda m: unloads.append(m),
            timeout_s=120.0,
            poll_interval_s=2.0,
            reissue_interval_s=15.0,
            sleep_fn=fake_sleep,
            clock_fn=lambda: mono[0],
            wall_clock_fn=lambda: base_wall + mono[0],
        )
        self.assertFalse(res.ok)
        self.assertEqual(res.aborted_refreshed_models, ("bms2-s22:latest",))
        self.assertIn("aborted_refreshed_future_expiry", res.reason)
        self.assertAlmostEqual(res.elapsed_s, 4.0)
        self.assertEqual(len(unloads), 1)

    def test_aborts_immediately_when_future_expiry_advances_forward(self) -> None:
        mono = [0.0]
        base_wall = 1_800_000_000.0

        def fake_sleep(dt: float) -> None:
            mono[0] += dt

        snapshots = iter([
            [OllamaResidentEntry(name="bms2-s22:latest", expires_at_epoch=base_wall + 300.0)],
            [OllamaResidentEntry(name="bms2-s22:latest", expires_at_epoch=base_wall + 360.0)],
        ])

        res = reset_ollama_residency(
            read_ps_entries=lambda: next(snapshots),
            unload_model=lambda _m: None,
            timeout_s=120.0,
            poll_interval_s=2.0,
            reissue_interval_s=15.0,
            sleep_fn=fake_sleep,
            clock_fn=lambda: mono[0],
            wall_clock_fn=lambda: base_wall + mono[0],
        )
        self.assertFalse(res.ok)
        self.assertEqual(res.aborted_refreshed_models, ("bms2-s22:latest",))
        self.assertAlmostEqual(res.elapsed_s, 2.0)

    def test_times_out_cleanly_and_reports_transient_unload_error(self) -> None:
        mono = [0.0]
        base_wall = 1_800_000_000.0

        def fake_sleep(dt: float) -> None:
            mono[0] += dt

        def flaky_unload(model: str) -> None:
            raise LaunchGuardError(f"temporary 503 unloading {model}")

        res = reset_ollama_residency(
            read_ps_entries=lambda: [
                OllamaResidentEntry(name="bms2-s22:latest", expires_at_epoch=base_wall - 10.0)
            ],
            unload_model=flaky_unload,
            timeout_s=20.0,
            poll_interval_s=5.0,
            reissue_interval_s=15.0,
            sleep_fn=fake_sleep,
            clock_fn=lambda: mono[0],
            wall_clock_fn=lambda: base_wall + mono[0],
        )
        self.assertFalse(res.ok)
        self.assertIn("timeout:", res.reason)
        self.assertIn("teardown_incomplete=", res.reason)
        self.assertIn("temporary 503", res.reason)
        self.assertEqual(res.reissue_count, 1)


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

    def test_cli_reset_residency_json_exit_zero(self) -> None:
        buf = io.StringIO()
        with mock.patch(
            "freetalon.screening.launch_guards.fetch_ollama_ps_entries",
            return_value=[],
        ), mock.patch(
            "freetalon.screening.launch_guards.request_ollama_unload",
            return_value=True,
        ), redirect_stdout(buf):
            rc = main(["reset-residency", "--ollama-base", "http://localhost:11434", "--json"])
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertTrue(data["ok"])
        self.assertEqual(data["reason"], "residency_cleared")
        self.assertEqual(data["unload_requests"], 0)


if __name__ == "__main__":
    unittest.main()
