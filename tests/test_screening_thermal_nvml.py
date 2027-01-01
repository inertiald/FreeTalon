"""Hermetic tests for scripts/screening_thermal.sh NVML-mismatch hardening.

Verifies the 2027-01-01 BOARD.md INTAKE sweep corollary:
- ``gpu_temp`` and ``gpu_power_limit`` never emit ``nvidia-smi`` failure
  banners (such as NVML driver/library version mismatch on stdout), ``[N/A]``,
  or non-finite tokens as sensor readings.
- ``gpu_wait_cooldown`` treats unknown temperatures with a bounded blind-poll
  cap (exit 2) instead of stalling to the full cooldown timeout, while still
  returning 0 on cooldown and 1 on a measurably hot timeout.
"""

from __future__ import annotations

import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parent.parent
THERMAL_SH = REPO_ROOT / "scripts" / "screening_thermal.sh"


def _write_exec(directory: Path, name: str, body: str) -> Path:
    path = directory / name
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _run_shell(snippet: str, env_extra: dict[str, str]) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.update(env_extra)
    cmd = f'. "{THERMAL_SH}" && {snippet}'
    return subprocess.run(
        ["bash", "-c", cmd],
        capture_output=True,
        text=True,
        env=env,
        timeout=15,
    )


class TestScreeningThermalNvmlHardening(unittest.TestCase):
    """Covers gpu_temp, gpu_power_limit, and gpu_wait_cooldown."""

    def test_gpu_temp_accepts_valid_integer_and_float(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            p_int = _write_exec(tmp_path, "smi_int", "#!/bin/bash\necho '  64  '\n")
            res_int = _run_shell("gpu_temp", {"FREETALON_GPU_PROBE_CMD": str(p_int)})
            self.assertEqual(res_int.returncode, 0)
            self.assertEqual(res_int.stdout.strip(), "64")

            p_flt = _write_exec(tmp_path, "smi_flt", "#!/bin/bash\necho '68.5'\n")
            res_flt = _run_shell("gpu_temp", {"FREETALON_GPU_PROBE_CMD": str(p_flt)})
            self.assertEqual(res_flt.returncode, 0)
            self.assertEqual(res_flt.stdout.strip(), "68.5")

    def test_gpu_temp_rejects_nvml_mismatch_nonzero_rc(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            probe = _write_exec(
                Path(tmp),
                "smi_nvml_fail",
                "#!/bin/bash\n"
                "echo 'Failed to initialize NVML: Driver/library version mismatch'\n"
                "exit 9\n",
            )
            res = _run_shell("gpu_temp", {"FREETALON_GPU_PROBE_CMD": str(probe)})
            self.assertEqual(res.returncode, 0)
            self.assertEqual(res.stdout, "")

    def test_gpu_temp_rejects_non_numeric_even_when_rc_zero(self) -> None:
        bad_outputs = [
            "Failed to initialize NVML: Driver/library version mismatch",
            "[N/A]",
            "N/A",
            "NaN",
            "inf",
            "-5",
        ]
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            for idx, payload in enumerate(bad_outputs):
                probe = _write_exec(
                    tmp_path,
                    f"smi_bad_{idx}",
                    f"#!/bin/bash\nprintf '%s\\n' {payload!r}\nexit 0\n",
                )
                res = _run_shell("gpu_temp", {"FREETALON_GPU_PROBE_CMD": str(probe)})
                self.assertEqual(res.returncode, 0, msg=payload)
                self.assertEqual(res.stdout, "", msg=f"leaked bad output for {payload!r}")

    def test_gpu_power_limit_valid_and_nvml_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            good = _write_exec(tmp_path, "smi_ok", "#!/bin/bash\necho '300.00'\n")
            res_ok = _run_shell("gpu_power_limit", {"FREETALON_GPU_PROBE_CMD": str(good)})
            self.assertEqual(res_ok.returncode, 0)
            self.assertEqual(res_ok.stdout.strip(), "300.00")

            bad = _write_exec(
                tmp_path,
                "smi_bad",
                "#!/bin/bash\n"
                "echo 'Failed to initialize NVML: Driver/library version mismatch'\n"
                "exit 0\n",
            )
            res_bad = _run_shell("gpu_power_limit", {"FREETALON_GPU_PROBE_CMD": str(bad)})
            self.assertEqual(res_bad.returncode, 0)
            self.assertEqual(res_bad.stdout, "")

    def test_gpu_wait_cooldown_cools_to_target(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            counter = tmp_path / "count"
            counter.write_text("0", encoding="utf-8")
            probe = _write_exec(
                tmp_path,
                "smi_cool",
                f"#!/bin/bash\n"
                f"c=$(cat '{counter}')\n"
                f"c=$((c + 1))\n"
                f"echo $c > '{counter}'\n"
                f"case $c in\n"
                f"  1) echo 82 ;;\n"
                f"  2) echo 75 ;;\n"
                f"  *) echo 68 ;;\n"
                f"esac\n",
            )
            res = _run_shell(
                "gpu_wait_cooldown 70 60 1 3",
                {
                    "FREETALON_GPU_PROBE_CMD": str(probe),
                    "FREETALON_THERMAL_SLEEP_CMD": "true",
                },
            )
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
            self.assertIn("ready (temp=68C <= 70C", res.stdout)
            self.assertEqual(counter.read_text(encoding="utf-8").strip(), "3")

    def test_gpu_wait_cooldown_bounded_blind_exit_on_nvml_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            counter = tmp_path / "count"
            counter.write_text("0", encoding="utf-8")
            probe = _write_exec(
                tmp_path,
                "smi_blind",
                f"#!/bin/bash\n"
                f"c=$(cat '{counter}')\n"
                f"c=$((c + 1))\n"
                f"echo $c > '{counter}'\n"
                f"echo 'Failed to initialize NVML: Driver/library version mismatch'\n"
                f"exit 9\n",
            )
            # Even with a 1800s max wait, bounded blind cap (3) stops immediately.
            res = _run_shell(
                "gpu_wait_cooldown 70 1800 10 3",
                {
                    "FREETALON_GPU_PROBE_CMD": str(probe),
                    "FREETALON_THERMAL_SLEEP_CMD": "true",
                },
            )
            self.assertEqual(res.returncode, 2, msg=res.stdout + res.stderr)
            self.assertIn("sensor blind after 3 consecutive unknown readings", res.stdout)
            self.assertEqual(counter.read_text(encoding="utf-8").strip(), "3")

    def test_gpu_wait_cooldown_hot_timeout_and_no_gpu(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            hot = _write_exec(tmp_path, "smi_hot", "#!/bin/bash\necho 85\n")
            res_hot = _run_shell(
                "gpu_wait_cooldown 70 2 1 3",
                {
                    "FREETALON_GPU_PROBE_CMD": str(hot),
                    "FREETALON_THERMAL_SLEEP_CMD": "true",
                },
            )
            self.assertEqual(res_hot.returncode, 1, msg=res_hot.stdout + res_hot.stderr)
            self.assertIn("timeout after 2s (last_temp=85C > 70C)", res_hot.stdout)

            res_none = _run_shell(
                "gpu_wait_cooldown 70 60 1 3",
                {"FREETALON_GPU_CAPABILITY": "none"},
            )
            self.assertEqual(res_none.returncode, 0)
            self.assertIn("no GPU declared", res_none.stdout)


if __name__ == "__main__":
    unittest.main()
