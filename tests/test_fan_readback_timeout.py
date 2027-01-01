"""Hermetic unit tests for bounded-timeout fan-control readback & auditor.

Covers the 2027-01-01 BOARD.md INTAKE defect where an un-timeout'd
``sudo nvidia-settings -q [gpu:0]/GPUFanControlState`` readback hung a
Task B batch for ~2h49m between runs.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from freetalon.screening.host_profile import ScreeningHostProfile
from freetalon.screening.thermal import (
    DEFAULT_FAN_READBACK_TIMEOUT_S,
    FanReadback,
    FanReadbackState,
    GpuReading,
    GpuState,
    probe_fan_control_state,
    run_record_fragment,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
FAN_VERIFY_SCRIPT = REPO_ROOT / "scripts" / "fan_verify_bounded.sh"
AUDITOR_SCRIPT = REPO_ROOT / "scripts" / "audit_nvidia_settings_timeouts.py"


def _gpu_profile(**overrides: object) -> ScreeningHostProfile:
    base = dict(
        host_id="test-seeker",
        gpu_capability="nvidia",
        fan_capability="nvidia-settings",
        fan_waived=False,
    )
    base.update(overrides)
    return ScreeningHostProfile(**base)  # type: ignore[arg-type]


class TestProbeFanControlState(unittest.TestCase):
    def test_parses_standard_nvidia_settings_output_enabled_and_disabled(self) -> None:
        profile = _gpu_profile()

        def ok_enabled(argv: list[str], timeout_s: float) -> subprocess.CompletedProcess[str]:
            self.assertEqual(timeout_s, DEFAULT_FAN_READBACK_TIMEOUT_S)
            self.assertIn("[gpu:0]/GPUFanControlState", argv)
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout="  Attribute 'GPUFanControlState' (seeker7:0[gpu:0]): 1.\n",
                stderr="",
            )

        res1 = probe_fan_control_state(profile, runner=ok_enabled)
        self.assertEqual(res1.state, FanReadbackState.OK)
        self.assertEqual(res1.control_state, 1)
        self.assertTrue(res1.proceed)

        def ok_disabled(argv: list[str], timeout_s: float) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(argv, 0, stdout="0\n", stderr="")

        res0 = probe_fan_control_state(profile, runner=ok_disabled)
        self.assertEqual(res0.state, FanReadbackState.OK)
        self.assertEqual(res0.control_state, 0)
        self.assertTrue(res0.proceed)

    def test_timeout_expired_returns_named_fallback_and_proceeds(self) -> None:
        profile = _gpu_profile()

        def hang(argv: list[str], timeout_s: float) -> subprocess.CompletedProcess[str]:
            raise subprocess.TimeoutExpired(cmd=argv, timeout=timeout_s)

        res = probe_fan_control_state(profile, timeout_s=5.0, runner=hang)
        self.assertEqual(res.state, FanReadbackState.TIMEOUT)
        self.assertIsNone(res.control_state)
        self.assertTrue(res.proceed)
        self.assertIn("timed out", res.detail)

    def test_real_hanging_subprocess_is_bounded_and_never_blocks(self) -> None:
        profile = _gpu_profile()
        with tempfile.TemporaryDirectory() as td:
            fake_nv = Path(td) / "nvidia-settings"
            fake_nv.write_text("#!/bin/sh\nsleep 30\n", encoding="utf-8")
            fake_nv.chmod(0o755)

            t0 = time.monotonic()
            res = probe_fan_control_state(
                profile,
                timeout_s=0.4,
                use_sudo=False,
                nvidia_settings_bin=str(fake_nv),
            )
            elapsed = time.monotonic() - t0

        self.assertEqual(res.state, FanReadbackState.TIMEOUT)
        self.assertTrue(res.proceed)
        self.assertLess(elapsed, 3.0)

    def test_unavailable_and_waived_hosts_return_named_states(self) -> None:
        waived = _gpu_profile(fan_capability="none", fan_waived=True)
        res_w = probe_fan_control_state(waived)
        self.assertEqual(res_w.state, FanReadbackState.WAIVED)
        self.assertTrue(res_w.proceed)

        no_ctrl = _gpu_profile(fan_capability="none", fan_waived=False)
        res_nc = probe_fan_control_state(no_ctrl)
        self.assertEqual(res_nc.state, FanReadbackState.NO_CONTROL)
        self.assertTrue(res_nc.proceed)

        def failed(argv: list[str], timeout_s: float) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="X11 error")

        res_err = probe_fan_control_state(_gpu_profile(), runner=failed)
        self.assertEqual(res_err.state, FanReadbackState.UNAVAILABLE)
        self.assertIsNone(res_err.control_state)
        self.assertTrue(res_err.proceed)

        with self.assertRaises(ValueError):
            probe_fan_control_state(_gpu_profile(), timeout_s=0)

    def test_run_record_fragment_backward_compatible_and_carries_fan_readback(self) -> None:
        profile = _gpu_profile()
        base = run_record_fragment(profile, GpuReading(GpuState.OK, temp_c=62.0))
        self.assertNotIn("fan_readback", base)

        rb = FanReadback(
            state=FanReadbackState.TIMEOUT,
            control_state=None,
            proceed=True,
            elapsed_s=15.0,
            detail="timed out after 15s",
        )
        enriched = run_record_fragment(profile, fan_readback=rb)
        self.assertIn("fan_readback", enriched)
        fr = enriched["fan_readback"]
        self.assertEqual(fr["state"], "timeout")  # type: ignore[index]
        self.assertTrue(fr["proceed"])  # type: ignore[index]


class TestFanVerifyBoundedShellHelper(unittest.TestCase):
    def test_shell_helper_kills_hung_nvidia_settings_and_exits_zero(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fake_nv = Path(td) / "nvidia-settings"
            fake_nv.write_text("#!/bin/sh\nsleep 30\n", encoding="utf-8")
            fake_nv.chmod(stat.S_IRWXU)

            env = os.environ.copy()
            env.update(
                {
                    "FREETALON_HOST_ID": "test-seeker",
                    "FREETALON_FAN_CAPABILITY": "nvidia-settings",
                    "FREETALON_FAN_USE_SUDO": "0",
                    "FREETALON_FAN_QUERY_TIMEOUT_S": "1",
                    "FREETALON_FAN_QUERY_KILL_S": "1",
                    "FREETALON_NVIDIA_SETTINGS_BIN": str(fake_nv),
                }
            )
            t0 = time.monotonic()
            proc = subprocess.run(
                ["bash", "-euo", "pipefail", str(FAN_VERIFY_SCRIPT)],
                capture_output=True,
                text=True,
                env=env,
                timeout=10,
            )
            elapsed = time.monotonic() - t0

        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertIn("timed out", proc.stdout)
        self.assertIn("proceeding", proc.stdout)
        self.assertLess(elapsed, 4.0)

    def test_shell_helper_returns_valid_output_when_query_succeeds(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fake_nv = Path(td) / "nvidia-settings"
            fake_nv.write_text(
                "#!/bin/sh\necho \"Attribute 'GPUFanControlState' (seeker7:0[gpu:0]): 1.\"\n",
                encoding="utf-8",
            )
            fake_nv.chmod(stat.S_IRWXU)

            env = os.environ.copy()
            env.update(
                {
                    "FREETALON_FAN_USE_SUDO": "0",
                    "FREETALON_FAN_QUERY_TIMEOUT_S": "5",
                    "FREETALON_NVIDIA_SETTINGS_BIN": str(fake_nv),
                }
            )
            proc = subprocess.run(
                ["bash", "-euo", "pipefail", str(FAN_VERIFY_SCRIPT)],
                capture_output=True,
                text=True,
                env=env,
                timeout=10,
            )

        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertIn("GPUFanControlState", proc.stdout)
        self.assertIn("1.", proc.stdout)


class TestNvidiaSettingsTimeoutAuditor(unittest.TestCase):
    def test_auditor_flags_unbounded_run_heldout_and_accepts_bounded_calls(self) -> None:
        sample = """#!/usr/bin/env bash
# comment: nvidia-settings -q "[gpu:0]/GPUFanControlState"
export FREETALON_FAN_CAPABILITY=nvidia-settings
if command -v nvidia-settings >/dev/null 2>&1; then
    sudo DISPLAY=:0 XAUTHORITY=/var/run/lightdm/root/:0 nvidia-settings -q "[gpu:0]/GPUFanControlState" 2>/dev/null || \\
        echo "fan_verify: nvidia-settings query unavailable; fan state unverified"
    timeout -k 5 15 sudo -n DISPLAY=:0 nvidia-settings -q "[gpu:0]/GPUFanControlState" 2>/dev/null || \\
        echo "fan_verify: nvidia-settings fallback"
    timeout 30 sudo nvidia-settings -a "[gpu:0]/GPUFanControlState=1"
fi
"""
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "run_heldout.sh"
            target.write_text(sample, encoding="utf-8")

            proc = subprocess.run(
                [sys.executable, str(AUDITOR_SCRIPT), "--json", "--strict", str(target)],
                capture_output=True,
                text=True,
                timeout=10,
            )

        self.assertEqual(proc.returncode, 1)
        data = json.loads(proc.stdout)
        self.assertEqual(data["total_calls"], 3)
        self.assertEqual(data["ok_count"], 1)
        self.assertEqual(data["defect_count"], 2)
        statuses = [f["status"] for f in data["findings"]]
        self.assertEqual(statuses, ["UNBOUNDED_TIMEOUT", "OK", "NO_FALLBACK"])

    def test_auditor_passes_fan_verify_bounded_script_cleanly(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(AUDITOR_SCRIPT), "--json", "--strict", str(FAN_VERIFY_SCRIPT)],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(data["defect_count"], 0)


if __name__ == "__main__":
    unittest.main()
