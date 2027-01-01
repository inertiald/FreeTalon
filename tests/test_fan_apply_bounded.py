"""Hermetic unit tests for scripts/fan_apply_bounded.sh."""

from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import time
import unittest


REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "scripts" / "fan_apply_bounded.sh"


def _make_executable(path: Path, content: str) -> Path:
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    stat_path = Path(f"/proc/{pid}/stat")
    if stat_path.exists():
        try:
            text = stat_path.read_text(encoding="utf-8", errors="replace")
            rparen = text.rfind(")")
            if rparen != -1:
                state = text[rparen + 2 : rparen + 3]
                if state == "Z":
                    return False
        except OSError:
            return False
    return True


class FanApplyBoundedTests(unittest.TestCase):
    def _base_env(self) -> dict[str, str]:
        env = os.environ.copy()
        for key in list(env):
            if key.startswith("FREETALON_"):
                del env[key]
        env["FREETALON_HOST_ID"] = "test-host"
        env["FREETALON_FAN_USE_SUDO"] = "0"
        return env

    def test_capability_none_waived_and_unavailable(self) -> None:
        for waived, expected_status in (("1", "waived"), ("0", "unavailable")):
            env = self._base_env()
            env["FREETALON_FAN_CAPABILITY"] = "none"
            env["FREETALON_FAN_WAIVED"] = waived
            res = subprocess.run(
                ["bash", str(SCRIPT_PATH), "--json", "max"],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            payload = json.loads(res.stdout.strip())
            self.assertEqual(payload["status"], expected_status)
            self.assertTrue(payload["proceed"])
            self.assertEqual(payload["mode"], "max")
            self.assertEqual(payload["host_id"], "test-host")

    def test_wrapper_mode_success(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            log_file = tmp_path / "called.txt"
            wrapper = _make_executable(
                tmp_path / "set-gpu-fans.sh",
                f"#!/usr/bin/env bash\necho \"$1\" > {str(log_file)!r}\nexit 0\n",
            )
            env = self._base_env()
            env["FREETALON_FAN_CMD"] = str(wrapper)
            res = subprocess.run(
                ["bash", str(SCRIPT_PATH), "--json", "100"],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            payload = json.loads(res.stdout.strip())
            self.assertEqual(payload["status"], "applied")
            self.assertEqual(payload["rc"], 0)
            self.assertTrue(payload["proceed"])
            self.assertEqual(log_file.read_text(encoding="utf-8").strip(), "100")

    def test_wrapper_timeout_reaps_entire_process_group_and_falls_back(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            child_pid_file = tmp_path / "child.pid"
            # Wrapper ignores SIGTERM and spawns a grandchild sleep that also ignores SIGTERM,
            # proving SIGKILL process-group reaping leaves zero orphaned grandchildren.
            grandchild = tmp_path / "grandchild.py"
            grandchild.write_text(
                (
                    "import os, signal, sys, time\n"
                    "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                    "with open(sys.argv[1], 'w', encoding='utf-8') as f:\n"
                    "    f.write(str(os.getpid()))\n"
                    "    f.flush()\n"
                    "time.sleep(60)\n"
                ),
                encoding="utf-8",
            )
            wrapper = _make_executable(
                tmp_path / "hung-set-fans.sh",
                (
                    "#!/usr/bin/env bash\n"
                    "trap '' TERM\n"
                    f"python3 {str(grandchild)!r} {str(child_pid_file)!r} &\n"
                    "wait\n"
                ),
            )
            env = self._base_env()
            env["FREETALON_FAN_CMD"] = str(wrapper)
            env["FREETALON_FAN_APPLY_TIMEOUT_S"] = "0.5"
            env["FREETALON_FAN_APPLY_KILL_S"] = "0.2"

            t0 = time.monotonic()
            res = subprocess.run(
                ["bash", str(SCRIPT_PATH), "--json", "max"],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            elapsed = time.monotonic() - t0

            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertLess(elapsed, 5.0)
            payload = json.loads(res.stdout.strip())
            self.assertEqual(payload["status"], "timed_out")
            self.assertIn(payload["rc"], (124, 137))
            self.assertTrue(payload["proceed"])

            # Verify grandchild was actually spawned and then reaped.
            self.assertTrue(child_pid_file.exists(), "grandchild pid file was not written")
            child_pid = int(child_pid_file.read_text(encoding="utf-8").strip())
            time.sleep(0.1)
            self.assertFalse(_pid_alive(child_pid), f"grandchild PID {child_pid} leaked after timeout")

    def test_strict_mode_propagates_timeout_exit_code(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            wrapper = _make_executable(
                tmp_path / "slow-fans.sh",
                "#!/usr/bin/env bash\nsleep 30\n",
            )
            env = self._base_env()
            env["FREETALON_FAN_CMD"] = str(wrapper)
            env["FREETALON_FAN_APPLY_TIMEOUT_S"] = "0.3"
            env["FREETALON_FAN_APPLY_KILL_S"] = "0.2"
            env["FREETALON_FAN_APPLY_STRICT"] = "1"

            res = subprocess.run(
                ["bash", str(SCRIPT_PATH), "--json", "85"],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertIn(res.returncode, (124, 137))
            payload = json.loads(res.stdout.strip())
            self.assertEqual(payload["status"], "timed_out")
            self.assertFalse(payload["proceed"])

    def test_direct_mode_emits_exact_nvidia_settings_assignments(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            args_log = tmp_path / "nv_args.txt"
            fake_nv = _make_executable(
                tmp_path / "fake-nvidia-settings",
                f"#!/usr/bin/env bash\nprintf '%s\\n' \"$@\" > {str(args_log)!r}\nexit 0\n",
            )
            env = self._base_env()
            env["FREETALON_NVIDIA_SETTINGS_BIN"] = str(fake_nv)
            env["FREETALON_FAN_GPU_INDEX"] = "0"
            env["FREETALON_FAN_INDICES"] = "0,1"

            # Manual percentage across two fans
            res = subprocess.run(
                ["bash", str(SCRIPT_PATH), "--direct", "--json", "85"],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(json.loads(res.stdout.strip())["status"], "applied")
            self.assertEqual(
                args_log.read_text(encoding="utf-8").splitlines(),
                [
                    "-a", "[gpu:0]/GPUFanControlState=1",
                    "-a", "[fan:0]/GPUTargetFanSpeed=85",
                    "-a", "[fan:1]/GPUTargetFanSpeed=85",
                ],
            )

            # Auto mode resets GPUFanControlState=0
            res_auto = subprocess.run(
                ["bash", str(SCRIPT_PATH), "--direct", "--json", "auto"],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res_auto.returncode, 0, res_auto.stderr)
            self.assertEqual(
                args_log.read_text(encoding="utf-8").splitlines(),
                ["-a", "[gpu:0]/GPUFanControlState=0"],
            )

    def test_direct_mode_hanging_nvidia_settings_times_out_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fake_nv = _make_executable(
                tmp_path / "hung-nvidia-settings",
                "#!/usr/bin/env bash\nsleep 30\n",
            )
            env = self._base_env()
            env["FREETALON_NVIDIA_SETTINGS_BIN"] = str(fake_nv)
            env["FREETALON_FAN_APPLY_TIMEOUT_S"] = "0.3"
            env["FREETALON_FAN_APPLY_KILL_S"] = "0.2"

            res = subprocess.run(
                ["bash", str(SCRIPT_PATH), "--direct", "max"],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("timed out", res.stdout)
            self.assertIn("proceed=true", res.stdout)

    def test_invalid_mode_fails_fast_without_running_command(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            sentinel = tmp_path / "should_not_exist"
            wrapper = _make_executable(
                tmp_path / "set-gpu-fans.sh",
                f"#!/usr/bin/env bash\ntouch {str(sentinel)!r}\n",
            )
            env = self._base_env()
            env["FREETALON_FAN_CMD"] = str(wrapper)
            for bad_mode in ("150", "turbo", "--bogus"):
                res = subprocess.run(
                    ["bash", str(SCRIPT_PATH), bad_mode],
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(res.returncode, 2)
                self.assertFalse(sentinel.exists())

    def test_sourcing_exposes_function_without_executing(self) -> None:
        env = self._base_env()
        env["FREETALON_FAN_CAPABILITY"] = "none"
        env["FREETALON_FAN_WAIVED"] = "1"
        res = subprocess.run(
            ["bash", "-c", f"source {str(SCRIPT_PATH)!r} && fan_apply_bounded --json auto"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        payload = json.loads(res.stdout.strip())
        self.assertEqual(payload["status"], "waived")
        self.assertEqual(payload["mode"], "auto")


if __name__ == "__main__":
    unittest.main()
