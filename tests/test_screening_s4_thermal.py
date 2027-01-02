"""S4 tests: the thermal/GPU abstraction (portability slice S4).

Pinned contract:

* with no thermal configuration, the policy is exactly the legacy
  seeker7 discipline (pause 85C, resume <78C, kill 90C x3 samples,
  GPU-loss x3 empty reads, pre-flight <70C, power limit 300.00W) and
  the S1 profile surface (as_env / shell --print) is unchanged;
* a host declaring no GPU and no fan control resolves cleanly: the
  probe returns the first-class NO_GPU state, the monitor never acts,
  and the fan discipline is recorded as waived only when the profile
  waives it explicitly -- never silently assumed;
* the monitor state machine is the ONE policy replacing the four
  divergent monitor loops (audit A3);
* the shell twin declares the same defaults, fan_verify replaces the
  legacy direct nvidia-settings line, and a no-GPU profile's shell
  helpers resolve cleanly;
* S0 decided (2026-12-02): the fleet template points at the
  seeker7 fleet-segment Ollama (10.50.0.1:11434).
"""
from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from freetalon.screening.host_profile import load_host_profile, parse_profile_text
from freetalon.screening.thermal import (
    FanAction,
    GpuReading,
    GpuState,
    ThermalAction,
    ThermalMonitor,
    ThermalPolicy,
    fan_action,
    load_thermal_profile,
    policy_from_profile,
    preflight_ok,
    probe_gpu,
    run_record_fragment,
    verify_power_limit,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
THERMAL_SH = REPO_ROOT / "scripts" / "screening_thermal.sh"
SEEKER7_TEMPLATE = REPO_ROOT / "scripts" / "screening_profiles" / "seeker7.env.example"
FLEET_TEMPLATE = REPO_ROOT / "scripts" / "screening_profiles" / "fleet-node.env.example"

LEGACY_POLICY = ThermalPolicy(
    pause_c=85, resume_c=78, kill_c=90, kill_samples=3,
    blind_samples=3, preflight_max_c=70, expected_power_limit_w=300.0,
)


def _completed(stdout: str = "", rc: int = 0):
    return subprocess.CompletedProcess(args=[], returncode=rc, stdout=stdout, stderr="")


def _ok(temp: float) -> GpuReading:
    return GpuReading(GpuState.OK, temp_c=temp, power_limit_w=300.0)


class LegacyDefaultsTests(unittest.TestCase):
    def test_no_config_policy_is_the_legacy_discipline(self) -> None:
        profile, policy = load_thermal_profile(environ={})
        self.assertEqual(policy, LEGACY_POLICY)
        self.assertEqual(profile.gpu_capability, "nvidia")
        self.assertEqual(profile.fan_capability, "nvidia-settings")
        self.assertFalse(profile.fan_waived)

    def test_seeker7_template_carries_the_legacy_policy(self) -> None:
        profile = load_host_profile(profile_path=SEEKER7_TEMPLATE, environ={})
        self.assertEqual(policy_from_profile(profile), LEGACY_POLICY)

    def test_policy_validation(self) -> None:
        with self.assertRaises(ValueError):
            ThermalPolicy(pause_c=90, kill_c=85)
        with self.assertRaises(ValueError):
            ThermalPolicy(kill_samples=0)
        with self.assertRaises(ValueError):
            ThermalPolicy(preflight_max_c=85)

    def test_unknown_capability_fails_loudly(self) -> None:
        with self.assertRaises(ValueError):
            load_thermal_profile(environ={"FREETALON_GPU_CAPABILITY": "amd"})
        with self.assertRaises(ValueError):
            load_thermal_profile(environ={"FREETALON_FAN_CAPABILITY": "magic"})
        with self.assertRaises(ValueError):
            parse_profile_text("FREETALON_NOPE=1\n")


class NoGpuHostTests(unittest.TestCase):
    ENV = {
        "FREETALON_GPU_CAPABILITY": "none",
        "FREETALON_FAN_CAPABILITY": "none",
        "FREETALON_FAN_WAIVED": "1",
        "FREETALON_EXPECTED_POWER_LIMIT_W": "none",
    }

    def test_probe_resolves_cleanly_without_running_anything(self) -> None:
        profile, _ = load_thermal_profile(environ=dict(self.ENV))

        def boom(argv):  # pragma: no cover - must never be called
            raise AssertionError("probe ran on a no-GPU host")

        reading = probe_gpu(profile, runner=boom)
        self.assertEqual(reading.state, GpuState.NO_GPU)
        self.assertIsNone(verify_power_limit(reading, LEGACY_POLICY))
        self.assertIsNone(preflight_ok(reading, LEGACY_POLICY))

    def test_monitor_never_acts_on_a_gpu_less_host(self) -> None:
        monitor = ThermalMonitor(LEGACY_POLICY)
        for _ in range(10):
            self.assertEqual(monitor.feed(GpuReading(GpuState.NO_GPU)), ThermalAction.NONE)

    def test_waived_fan_discipline_is_recorded_not_assumed(self) -> None:
        profile, _ = load_thermal_profile(environ=dict(self.ENV))
        action = fan_action(profile, "100")
        self.assertEqual(action.kind, "waived")
        fragment = run_record_fragment(profile)
        self.assertEqual(fragment["fan_discipline"], "waived")
        self.assertEqual(fragment["gpu_capability"], "none")
        self.assertIsNone(fragment["thermal_policy"]["expected_power_limit_w"])  # type: ignore[index]

    def test_unwaived_absence_is_surfaced(self) -> None:
        env = dict(self.ENV)
        del env["FREETALON_FAN_WAIVED"]
        profile, _ = load_thermal_profile(environ=env)
        self.assertEqual(fan_action(profile, "100").kind, "unavailable")
        self.assertEqual(run_record_fragment(profile)["fan_discipline"], "unavailable")

    def test_fleet_template_declares_no_gpu_and_waived_fans(self) -> None:
        profile = load_host_profile(profile_path=FLEET_TEMPLATE, environ={})
        self.assertEqual(profile.gpu_capability, "none")
        self.assertEqual(profile.fan_capability, "none")
        self.assertTrue(profile.fan_waived)
        self.assertIsNone(profile.expected_power_limit_w)


class ProbeTests(unittest.TestCase):
    def test_nvidia_reading_parses(self) -> None:
        profile, policy = load_thermal_profile(environ={})
        reading = probe_gpu(profile, runner=lambda argv: _completed("52, 300.00, 41.5\n"))
        self.assertEqual(reading.state, GpuState.OK)
        self.assertEqual(reading.temp_c, 52.0)
        self.assertTrue(verify_power_limit(reading, policy))
        self.assertTrue(preflight_ok(reading, policy))

    def test_power_limit_mismatch_is_false_not_none(self) -> None:
        profile, policy = load_thermal_profile(environ={})
        reading = probe_gpu(profile, runner=lambda argv: _completed("52, 250.00, 41.5\n"))
        self.assertFalse(verify_power_limit(reading, policy))

    def test_empty_read_is_unavailable_not_no_gpu(self) -> None:
        profile, _ = load_thermal_profile(environ={})
        reading = probe_gpu(profile, runner=lambda argv: _completed("", rc=9))
        self.assertEqual(reading.state, GpuState.UNAVAILABLE)

    def test_missing_probe_tool_is_no_gpu(self) -> None:
        profile, _ = load_thermal_profile(
            environ={"FREETALON_GPU_PROBE_CMD": "no-such-probe-binary-s4"}
        )

        def missing(argv):
            raise FileNotFoundError(argv[0])

        self.assertEqual(probe_gpu(profile, runner=missing).state, GpuState.NO_GPU)


class MonitorTests(unittest.TestCase):
    def test_pause_resume_kill_cycle(self) -> None:
        m = ThermalMonitor(LEGACY_POLICY)
        self.assertEqual(m.feed(_ok(80)), ThermalAction.NONE)
        self.assertEqual(m.feed(_ok(85)), ThermalAction.PAUSE)
        self.assertEqual(m.feed(_ok(84)), ThermalAction.NONE)
        self.assertEqual(m.feed(_ok(77)), ThermalAction.RESUME)
        # At 90 the pause leg fires first (legacy monitors SIGSTOP at
        # >=85 too); the kill lands on the 3rd sustained hot sample.
        self.assertEqual(m.feed(_ok(90)), ThermalAction.PAUSE)
        self.assertEqual(m.feed(_ok(91)), ThermalAction.NONE)
        self.assertEqual(m.feed(_ok(90)), ThermalAction.KILL)
        self.assertEqual(m.peak_c, 91.0)
        self.assertEqual(m.pause_cycles, 2)

    def test_hot_counter_resets_below_kill(self) -> None:
        m = ThermalMonitor(LEGACY_POLICY)
        m.feed(_ok(90)); m.feed(_ok(90)); m.feed(_ok(89))
        self.assertEqual(m.feed(_ok(90)), ThermalAction.NONE)

    def test_gpu_loss_after_blind_samples(self) -> None:
        m = ThermalMonitor(LEGACY_POLICY)
        blind = GpuReading(GpuState.UNAVAILABLE)
        self.assertEqual(m.feed(blind), ThermalAction.NONE)
        self.assertEqual(m.feed(blind), ThermalAction.NONE)
        self.assertEqual(m.feed(blind), ThermalAction.GPU_LOSS)


class ShellTwinTests(unittest.TestCase):
    def _run(self, script: str, env_extra: dict[str, str]) -> subprocess.CompletedProcess:
        env = {k: v for k, v in os.environ.items() if not k.startswith("FREETALON_")}
        env.update(env_extra)
        return subprocess.run(
            ["bash", "-c", script], capture_output=True, text=True, env=env, timeout=30
        )

    def test_print_dump_is_the_legacy_discipline(self) -> None:
        out = subprocess.run(
            ["bash", str(THERMAL_SH), "--print"], capture_output=True, text=True, timeout=30,
            env={k: v for k, v in os.environ.items() if not k.startswith("FREETALON_")},
        )
        self.assertEqual(out.returncode, 0, out.stderr)
        got = dict(l.split("=", 1) for l in out.stdout.strip().splitlines() if "=" in l)
        self.assertEqual(got["FREETALON_THERMAL_PAUSE_C"], "85")
        self.assertEqual(got["FREETALON_THERMAL_RESUME_C"], "78")
        self.assertEqual(got["FREETALON_THERMAL_KILL_C"], "90")
        self.assertEqual(got["FREETALON_EXPECTED_POWER_LIMIT_W"], "300.00")
        self.assertEqual(got["FREETALON_FAN_DISCIPLINE"], "applied")

    def test_no_gpu_shell_helpers_resolve_cleanly(self) -> None:
        script = (
            f'. "{THERMAL_SH}"; '
            'echo "temp=[$(gpu_temp)]"; echo "power=[$(gpu_power_limit)]"; '
            "fan_apply 100; fan_verify; echo rc=$?"
        )
        out = self._run(script, {
            "FREETALON_GPU_CAPABILITY": "none",
            "FREETALON_FAN_CAPABILITY": "none",
            "FREETALON_FAN_WAIVED": "1",
            "FREETALON_HOST_ID": "node1",
        })
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("temp=[]", out.stdout)
        self.assertIn("power=[]", out.stdout)
        self.assertIn("fan discipline waived", out.stdout)
        self.assertIn("rc=0", out.stdout)

    def test_common_header_exposes_the_thermal_layer(self) -> None:
        common = REPO_ROOT / "scripts" / "screening_driver_common.sh"
        script = f'. "{common}"; type fan_verify >/dev/null && type gpu_temp >/dev/null && echo THERMAL_OK'
        out = self._run(script, {})
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("THERMAL_OK", out.stdout)

    def test_fan_apply_delegates_to_bounded_helper_and_reaps_hung_wrapper(self) -> None:
        import time

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            args_log = td_path / "applied.txt"
            ok_wrapper = td_path / "ok-fans.sh"
            ok_wrapper.write_text(
                f"#!/usr/bin/env bash\necho \"$1\" > {str(args_log)!r}\nexit 0\n",
                encoding="utf-8",
            )
            ok_wrapper.chmod(0o755)

            out_ok = self._run(
                f'. "{THERMAL_SH}"; fan_apply 100',
                {
                    "FREETALON_HOST_ID": "test-seeker",
                    "FREETALON_FAN_CAPABILITY": "nvidia-settings",
                    "FREETALON_FAN_CMD": str(ok_wrapper),
                },
            )
            self.assertEqual(out_ok.returncode, 0, out_ok.stderr)
            self.assertEqual(args_log.read_text(encoding="utf-8").strip(), "100")

            hung_wrapper = td_path / "hung-fans.sh"
            hung_wrapper.write_text("#!/usr/bin/env bash\nsleep 30\n", encoding="utf-8")
            hung_wrapper.chmod(0o755)

            t0 = time.monotonic()
            out_hang = self._run(
                f'. "{THERMAL_SH}"; fan_apply auto',
                {
                    "FREETALON_HOST_ID": "test-seeker",
                    "FREETALON_FAN_CAPABILITY": "nvidia-settings",
                    "FREETALON_FAN_CMD": str(hung_wrapper),
                    "FREETALON_FAN_APPLY_TIMEOUT_S": "0.4",
                    "FREETALON_FAN_APPLY_KILL_S": "0.2",
                },
            )
            elapsed = time.monotonic() - t0
            self.assertEqual(out_hang.returncode, 0, out_hang.stderr)
            self.assertIn("timed out", out_hang.stdout)
            self.assertIn("proceed=true", out_hang.stdout)
            self.assertLess(elapsed, 4.0)

    def test_fan_verify_delegates_to_bounded_helper_and_never_hangs(self) -> None:
        import time

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            ok_nv = td_path / "ok-nvidia-settings"
            ok_nv.write_text(
                "#!/usr/bin/env bash\necho \"Attribute 'GPUFanControlState' (seeker7:0[gpu:0]): 1.\"\n",
                encoding="utf-8",
            )
            ok_nv.chmod(0o755)

            out_ok = self._run(
                f'. "{THERMAL_SH}"; fan_verify',
                {
                    "FREETALON_HOST_ID": "test-seeker",
                    "FREETALON_FAN_CAPABILITY": "nvidia-settings",
                    "FREETALON_FAN_USE_SUDO": "0",
                    "FREETALON_FAN_QUERY_TIMEOUT_S": "5",
                    "FREETALON_NVIDIA_SETTINGS_BIN": str(ok_nv),
                },
            )
            self.assertEqual(out_ok.returncode, 0, out_ok.stderr)
            self.assertIn("GPUFanControlState", out_ok.stdout)
            self.assertIn("1.", out_ok.stdout)

            hung_nv = td_path / "hung-nvidia-settings"
            hung_nv.write_text("#!/usr/bin/env bash\nsleep 30\n", encoding="utf-8")
            hung_nv.chmod(0o755)

            t0 = time.monotonic()
            out_hang = self._run(
                f'. "{THERMAL_SH}"; fan_verify',
                {
                    "FREETALON_HOST_ID": "test-seeker",
                    "FREETALON_FAN_CAPABILITY": "nvidia-settings",
                    "FREETALON_FAN_USE_SUDO": "0",
                    "FREETALON_FAN_QUERY_TIMEOUT_S": "1",
                    "FREETALON_FAN_QUERY_KILL_S": "1",
                    "FREETALON_NVIDIA_SETTINGS_BIN": str(hung_nv),
                },
            )
            elapsed = time.monotonic() - t0
            self.assertEqual(out_hang.returncode, 0, out_hang.stderr)
            self.assertIn("timed out", out_hang.stdout)
            self.assertIn("proceeding", out_hang.stdout)
            self.assertLess(elapsed, 4.0)

    def test_thermal_sh_passes_strict_nvidia_settings_timeout_audit(self) -> None:
        import json
        import sys

        auditor = REPO_ROOT / "scripts" / "audit_nvidia_settings_timeouts.py"
        proc = subprocess.run(
            [sys.executable, str(auditor), "--json", "--strict", str(THERMAL_SH)],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["defect_count"], 0)


class S0DecisionTests(unittest.TestCase):
    def test_fleet_template_points_at_seeker7_fleet_ollama(self) -> None:
        text = FLEET_TEMPLATE.read_text()
        self.assertIn("FREETALON_OLLAMA_BASE_URL=http://10.50.0.1:11434", text)
        self.assertNotIn("REPLACE-MODEL-HOST", text)
        self.assertIn("DECIDED (S0", text)


if __name__ == "__main__":
    unittest.main()