"""Hermetic unit tests for freetalon/audit.py and freetalon/hive.py."""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from enum import Enum
from pathlib import Path
from unittest import mock

from freetalon.audit import (
    AuditLogger,
    clear_request_id,
    current_request_id,
    set_request_id,
)
from freetalon.config import HiveConfig
from freetalon.hardware import HostCapabilities
from freetalon.hive import HiveController, TaskRecord, _retry_delay_seconds


class _SampleMode(Enum):
    FAST = "fast"


def _cpu_host(accel: tuple[str, ...] = ()) -> HostCapabilities:
    return HostCapabilities(
        cpu_count=4,
        memory_mib=8192,
        gpu_available=False,
        acceleration_libs=accel,
        gpu_count=0,
        nccl_available=False,
    )


def _gpu_host(gpu_count: int = 2, nccl: bool = True) -> HostCapabilities:
    return HostCapabilities(
        cpu_count=8,
        memory_mib=32768,
        gpu_available=True,
        acceleration_libs=("cuda",),
        gpu_count=gpu_count,
        nccl_available=nccl,
    )


def _make_config(tmp_dir: Path, **overrides) -> HiveConfig:
    defaults = dict(
        workspace=tmp_dir,
        state_path=tmp_dir / "hive-state.json",
        audit_log_path=tmp_dir / "audit.log",
        worker_cap=2,
        queue_multiplier=2,
        poll_interval_seconds=0.01,
        heartbeat_timeout_seconds=10.0,
        max_backoff_seconds=2.0,
        retry_jitter=False,
    )
    defaults.update(overrides)
    return HiveConfig(**defaults)


class AuditLoggerTests(unittest.TestCase):
    def tearDown(self) -> None:
        clear_request_id()

    def test_request_id_lifecycle_and_thread_isolation(self) -> None:
        clear_request_id()
        self.assertIsNone(current_request_id())

        set_request_id("req-main-1")
        self.assertEqual(current_request_id(), "req-main-1")

        observed_in_worker: list[str | None] = []

        def _worker() -> None:
            observed_in_worker.append(current_request_id())
            set_request_id("req-worker-2")
            observed_in_worker.append(current_request_id())
            clear_request_id()
            observed_in_worker.append(current_request_id())

        t = threading.Thread(target=_worker)
        t.start()
        t.join(timeout=5)
        self.assertFalse(t.is_alive())
        self.assertEqual(observed_in_worker, [None, "req-worker-2", None])
        # Main thread request_id must remain untouched by worker thread.
        self.assertEqual(current_request_id(), "req-main-1")

        clear_request_id()
        self.assertIsNone(current_request_id())

    def test_audit_logger_writes_jsonl_with_request_id_and_json_default(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "audit.jsonl"
            logger = AuditLogger(log_path)

            clear_request_id()
            logger.log("boot.check", path=Path("a/b"), mode=_SampleMode.FAST)

            set_request_id("req-42")
            logger.log("task.event", tags={"z", "a"}, count=3)

            lines = log_path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 2)

            first = json.loads(lines[0])
            self.assertEqual(first["event"], "boot.check")
            self.assertIn("ts", first)
            self.assertNotIn("request_id", first)
            self.assertEqual(first["path"], "a/b")
            self.assertEqual(first["mode"], "fast")

            second = json.loads(lines[1])
            self.assertEqual(second["event"], "task.event")
            self.assertEqual(second["request_id"], "req-42")
            self.assertEqual(second["tags"], ["a", "z"])
            self.assertEqual(second["count"], 3)


class RetryDelayTests(unittest.TestCase):
    def test_exponential_backoff_and_cap_without_jitter(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_config(Path(tmp), max_backoff_seconds=1.5, retry_jitter=False)
            self.assertAlmostEqual(_retry_delay_seconds(cfg, 0.25, 1), 0.25)
            self.assertAlmostEqual(_retry_delay_seconds(cfg, 0.25, 2), 0.50)
            self.assertAlmostEqual(_retry_delay_seconds(cfg, 0.25, 3), 1.00)
            self.assertAlmostEqual(_retry_delay_seconds(cfg, 0.25, 4), 1.50)

    def test_retry_jitter_bounds_within_capped_range(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_config(Path(tmp), max_backoff_seconds=1.0, retry_jitter=True)
            with mock.patch("freetalon.hive.random.uniform", return_value=0.37) as m_uni:
                delay = _retry_delay_seconds(cfg, 0.4, 2)
            m_uni.assert_called_once_with(0, 0.8)
            self.assertAlmostEqual(delay, 0.37)


class HiveControllerTests(unittest.TestCase):
    def test_submit_list_get_status_and_queue_full(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_config(Path(tmp), worker_cap=2, queue_multiplier=1)
            hive = HiveController(cfg, host=_cpu_host())
            try:
                t1 = hive.submit_task({"action": "echo", "text": "hello"})
                t2 = hive.submit_task({"action": "sum", "values": [1, 2, 3]})
                self.assertEqual(t1.status, "queued")
                self.assertEqual(hive.get_task(t1.task_id)["payload"]["text"], "hello")
                self.assertIsNone(hive.get_task("missing-id"))
                self.assertEqual(len(hive.list_tasks()), 2)
                self.assertEqual(len(hive.list_tasks(status="queued")), 2)
                self.assertEqual(len(hive.list_tasks(status="succeeded")), 0)

                while len(hive.list_tasks()) < hive.tuning.max_queue_size:
                    hive.submit_task({"action": "echo", "text": "fill"})

                with self.assertRaisesRegex(ValueError, "Queue is full"):
                    hive.submit_task({"action": "echo", "text": "overflow"})

                snap = hive.status()
                self.assertEqual(snap["queue"]["active"], hive.tuning.max_queue_size)
                self.assertEqual(snap["queue"]["queued"], hive.tuning.max_queue_size)
                self.assertEqual(snap["queue"]["running"], 0)
                self.assertEqual(snap["queue"]["max"], hive.tuning.max_queue_size)
                self.assertEqual(snap["host"]["cpu_count"], 4)
                self.assertIn(t2.task_id, snap["tasks"])
            finally:
                hive.stop()

    def test_ml_capability_gating_rejects_and_accepts_appropriately(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_cpu = _make_config(Path(tmp) / "cpu")
            hive_cpu = HiveController(cfg_cpu, host=_cpu_host())
            try:
                with self.assertRaisesRegex(ValueError, "requires GPU-capable workers"):
                    hive_cpu.submit_task(
                        {"task_type": "inference", "model": "llama", "prompt": "hi"}
                    )
            finally:
                hive_cpu.stop()

            cfg_gpu_no_nccl = _make_config(Path(tmp) / "gpu_no_nccl")
            hive_gpu_no_nccl = HiveController(
                cfg_gpu_no_nccl, host=_gpu_host(gpu_count=2, nccl=False)
            )
            try:
                with self.assertRaisesRegex(ValueError, "exceeds available GPUs"):
                    hive_gpu_no_nccl.submit_task(
                        {
                            "task_type": "inference",
                            "model": "llama",
                            "prompt": "hi",
                            "tensor_parallel_size": 4,
                        }
                    )
                with self.assertRaisesRegex(ValueError, "requires NCCL"):
                    hive_gpu_no_nccl.submit_task(
                        {
                            "task_type": "inference",
                            "model": "llama",
                            "prompt": "hi",
                            "tensor_parallel_size": 2,
                        }
                    )
                with self.assertRaisesRegex(ValueError, "requires NCCL"):
                    hive_gpu_no_nccl.submit_task(
                        {
                            "task_type": "training",
                            "model": "llama",
                            "dataset": "ds",
                            "deepspeed_zero_stage": 2,
                        }
                    )
                # Single-GPU inference without NCCL is permitted.
                ok_task = hive_gpu_no_nccl.submit_task(
                    {"task_type": "inference", "model": "llama", "prompt": "hi"}
                )
                self.assertEqual(ok_task.payload["task_type"], "inference")
            finally:
                hive_gpu_no_nccl.stop()

    def test_cancel_task_transitions_for_missing_queued_running_and_terminal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_config(Path(tmp))
            hive = HiveController(cfg, host=_cpu_host())
            try:
                self.assertFalse(hive.cancel_task("no-such-task"))

                t_q = hive.submit_task({"action": "echo", "text": "cancel me"})
                self.assertTrue(hive.cancel_task(t_q.task_id))
                self.assertEqual(hive.get_task(t_q.task_id)["status"], "cancelled")
                # Already cancelled -> terminal -> False
                self.assertFalse(hive.cancel_task(t_q.task_id))

                t_run = hive.submit_task({"action": "echo", "text": "in flight"})
                hive._tasks[t_run.task_id].status = "running"
                self.assertTrue(hive.cancel_task(t_run.task_id))
                self.assertTrue(hive.get_task(t_run.task_id)["cancel_requested"])
                self.assertEqual(hive.get_task(t_run.task_id)["status"], "running")
            finally:
                hive.stop()

    def test_execute_actions_echo_sum_gpu_error_and_retry_exhaustion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_config(Path(tmp), retry_jitter=False)
            hive = HiveController(cfg, host=_cpu_host(accel=("openblas",)))
            try:
                t_echo = hive.submit_task({"action": "echo", "text": "ping"})
                hive._tasks[t_echo.task_id].status = "running"
                hive._tasks[t_echo.task_id].attempt = 1
                hive._execute_task(t_echo.task_id)
                self.assertEqual(hive.get_task(t_echo.task_id)["status"], "succeeded")
                self.assertEqual(
                    hive.get_task(t_echo.task_id)["result"], {"echo": "ping"}
                )

                t_sum = hive.submit_task({"action": "sum", "values": [2, 5, 8]})
                hive._tasks[t_sum.task_id].status = "running"
                hive._tasks[t_sum.task_id].attempt = 1
                hive._execute_task(t_sum.task_id)
                self.assertEqual(
                    hive.get_task(t_sum.task_id)["result"],
                    {"sum": 15.0, "path": "openblas"},
                )

                # requires_gpu on CPU host with max_retries=1 -> retrying then failed
                t_gpu = hive.submit_task(
                    {
                        "action": "echo",
                        "text": "gpu",
                        "requires_gpu": True,
                        "retries": 1,
                        "backoff_seconds": 0.05,
                    }
                )
                hive._tasks[t_gpu.task_id].status = "running"
                hive._tasks[t_gpu.task_id].attempt = 1
                hive._execute_task(t_gpu.task_id)
                self.assertEqual(hive.get_task(t_gpu.task_id)["status"], "retrying")
                self.assertIn("requires GPU", hive.get_task(t_gpu.task_id)["last_error"])

                hive._tasks[t_gpu.task_id].status = "running"
                hive._tasks[t_gpu.task_id].attempt = 2
                hive._execute_task(t_gpu.task_id)
                self.assertEqual(hive.get_task(t_gpu.task_id)["status"], "failed")
            finally:
                hive.stop()

    def test_sleep_action_completes_and_respects_cancellation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_config(Path(tmp))
            hive = HiveController(cfg, host=_cpu_host())
            try:
                t_ok = hive.submit_task({"action": "sleep", "duration": 0.02})
                hive._tasks[t_ok.task_id].status = "running"
                hive._tasks[t_ok.task_id].attempt = 1
                hive._execute_task(t_ok.task_id)
                self.assertEqual(hive.get_task(t_ok.task_id)["status"], "succeeded")
                self.assertEqual(
                    hive.get_task(t_ok.task_id)["result"], {"slept_seconds": 0.02}
                )

                t_cancel = hive.submit_task({"action": "sleep", "duration": 1.0})
                hive._tasks[t_cancel.task_id].status = "running"
                hive._tasks[t_cancel.task_id].attempt = 1
                hive._tasks[t_cancel.task_id].cancel_requested = True
                hive._execute_task(t_cancel.task_id)
                self.assertEqual(hive.get_task(t_cancel.task_id)["status"], "cancelled")
            finally:
                hive.stop()

    def test_docker_claw_success_cancellation_and_timeout_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_config(Path(tmp))
            hive = HiveController(cfg, host=_cpu_host())
            try:
                # 1. Success path
                fake_dm = mock.MagicMock()
                fake_dm.claw_status.return_value = "exited"
                fake_dm.collect_result.return_value = {"exit_code": 0, "stdout": "ok"}
                t_ok = TaskRecord(
                    task_id="dc-ok",
                    payload={"action": "docker_claw", "code": "print('ok')", "timeout": 2.0},
                    status="running",
                    attempt=1,
                )
                hive._tasks[t_ok.task_id] = t_ok
                with mock.patch("freetalon.hive.DockerManager", return_value=fake_dm):
                    hive._execute_task(t_ok.task_id)
                self.assertEqual(hive.get_task("dc-ok")["status"], "succeeded")
                self.assertEqual(
                    hive.get_task("dc-ok")["result"], {"exit_code": 0, "stdout": "ok"}
                )
                fake_dm.remove_claw.assert_called_once_with("dc-ok")

                # 2. Cancellation path
                fake_dm_c = mock.MagicMock()
                t_c = TaskRecord(
                    task_id="dc-cancel",
                    payload={"action": "docker_claw", "code": "x", "timeout": 2.0},
                    status="running",
                    attempt=1,
                    cancel_requested=True,
                )
                hive._tasks[t_c.task_id] = t_c
                with mock.patch("freetalon.hive.DockerManager", return_value=fake_dm_c):
                    hive._execute_task(t_c.task_id)
                self.assertEqual(hive.get_task("dc-cancel")["status"], "cancelled")
                fake_dm_c.kill_claw.assert_called_once_with("dc-cancel")
                fake_dm_c.remove_claw.assert_called_once_with("dc-cancel")

                # 3. Timeout path
                fake_dm_t = mock.MagicMock()
                t_t = TaskRecord(
                    task_id="dc-timeout",
                    payload={"action": "docker_claw", "code": "x", "timeout": 0.0},
                    status="running",
                    attempt=1,
                )
                hive._tasks[t_t.task_id] = t_t
                with mock.patch("freetalon.hive.DockerManager", return_value=fake_dm_t):
                    hive._execute_task(t_t.task_id)
                self.assertEqual(hive.get_task("dc-timeout")["status"], "failed")
                self.assertIn("timed out", hive.get_task("dc-timeout")["last_error"])
                fake_dm_t.kill_claw.assert_called_once_with("dc-timeout")
                fake_dm_t.remove_claw.assert_called_once_with("dc-timeout")
            finally:
                hive.stop()

    def test_state_persistence_recovers_running_tasks_and_handles_corrupt_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cfg = _make_config(base / "recover")
            cfg.ensure_directories()
            persisted = {
                "saved_at": time.time(),
                "tasks": [
                    {
                        "task_id": "t-running",
                        "payload": {"action": "echo", "text": "x"},
                        "status": "running",
                        "attempt": 1,
                        "max_retries": 0,
                        "backoff_seconds": 0.2,
                        "next_run_at": 0.0,
                        "last_error": None,
                        "result": None,
                        "created_at": 0.0,
                        "updated_at": 0.0,
                        "cancel_requested": False,
                        "worker_id": "worker-0",
                    },
                    {
                        "task_id": "t-done",
                        "payload": {"action": "echo", "text": "y"},
                        "status": "succeeded",
                        "attempt": 1,
                        "max_retries": 0,
                        "backoff_seconds": 0.2,
                        "next_run_at": 0.0,
                        "last_error": None,
                        "result": {"echo": "y"},
                        "created_at": 0.0,
                        "updated_at": 0.0,
                        "cancel_requested": False,
                        "worker_id": "worker-0",
                    },
                ],
            }
            cfg.state_path.write_text(json.dumps(persisted), encoding="utf-8")

            hive = HiveController(cfg, host=_cpu_host())
            try:
                rec_run = hive.get_task("t-running")
                self.assertEqual(rec_run["status"], "failed")
                self.assertIn("Recovered after restart", rec_run["last_error"])
                self.assertEqual(hive.get_task("t-done")["status"], "succeeded")
            finally:
                hive.stop()

            # Corrupt state file logs state.load_failed without raising.
            cfg_bad = _make_config(base / "corrupt")
            cfg_bad.ensure_directories()
            cfg_bad.state_path.write_text("{not-valid-json", encoding="utf-8")
            hive_bad = HiveController(cfg_bad, host=_cpu_host())
            try:
                self.assertEqual(hive_bad.list_tasks(), [])
                events = [
                    json.loads(line)["event"]
                    for line in cfg_bad.audit_log_path.read_text(encoding="utf-8").splitlines()
                ]
                self.assertIn("state.load_failed", events)
            finally:
                hive_bad.stop()

    def test_end_to_end_scheduler_start_execute_and_stop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_config(Path(tmp), poll_interval_seconds=0.01)
            hive = HiveController(cfg, host=_cpu_host())
            try:
                hive.start()
                # Second start() is a no-op when scheduler thread is alive.
                first_thread = hive._scheduler_thread
                hive.start()
                self.assertIs(hive._scheduler_thread, first_thread)

                t = hive.submit_task({"action": "echo", "text": "live"})
                deadline = time.time() + 5.0
                while time.time() < deadline:
                    rec = hive.get_task(t.task_id)
                    if rec and rec["status"] == "succeeded":
                        break
                    time.sleep(0.01)

                rec = hive.get_task(t.task_id)
                self.assertEqual(rec["status"], "succeeded")
                self.assertEqual(rec["result"], {"echo": "live"})
                self.assertGreaterEqual(hive.status()["workers"]["healthy"], 1)
            finally:
                hive.stop()

            events = [
                json.loads(line)["event"]
                for line in cfg.audit_log_path.read_text(encoding="utf-8").splitlines()
            ]
            self.assertIn("hive.started", events)
            self.assertIn("task.submitted", events)
            self.assertIn("task.completed", events)
            self.assertIn("hive.stopped", events)


if __name__ == "__main__":
    unittest.main()
