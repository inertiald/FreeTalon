"""Junction-guard tests (2026-12-01): the GDDR6X junction pause/resume
layer added to the S4 thermal policy, with simulated sensor input.

Pinned contract:

* the approved thresholds are the defaults: pause at junction
  >=100C, resume below 90C, alongside (never replacing) the core
  guard -- pause 85C / resume <78C / kill 90C x3;
* the two holds compose: the run stays paused while EITHER the core
  or the junction hold is set, and resumes only when BOTH clear;
* a sample with no junction value changes nothing -- no blind act,
  no hold change, no peak update;
* with no junction readings at all, monitor behaviour is bit-for-bit
  the legacy S4 behaviour;
* the junction probe is one-shot and declared: empty command = no
  source = None; gputemps JSON and bare-number outputs parse; any
  failure resolves to None, never an exception and never a zero.
"""
from __future__ import annotations

import subprocess
import unittest
from pathlib import Path

from freetalon.screening.host_profile import ScreeningHostProfile, load_host_profile
from freetalon.screening.thermal import (
    GpuReading,
    GpuState,
    ThermalAction,
    ThermalMonitor,
    ThermalPolicy,
    policy_from_profile,
    probe_junction,
    run_record_fragment,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
THERMAL_SH = REPO_ROOT / "scripts" / "screening_thermal.sh"
SEEKER7_TEMPLATE = REPO_ROOT / "scripts" / "screening_profiles" / "seeker7.env.example"


def _reading(core: float, junction: float | None = None) -> GpuReading:
    return GpuReading(GpuState.OK, temp_c=core, junction_c=junction)


def _completed(stdout: str = "", rc: int = 0):
    return subprocess.CompletedProcess(args=[], returncode=rc, stdout=stdout, stderr="")


class JunctionPolicyTests(unittest.TestCase):
    def test_defaults_are_the_approved_thresholds(self):
        policy = ThermalPolicy()
        self.assertEqual(policy.junction_pause_c, 100)
        self.assertEqual(policy.junction_resume_c, 90)
        # Core discipline untouched.
        self.assertEqual((policy.pause_c, policy.resume_c, policy.kill_c), (85, 78, 90))

    def test_policy_from_profile_carries_junction_thresholds(self):
        profile = ScreeningHostProfile(
            thermal_junction_pause_c=101, thermal_junction_resume_c=91
        )
        policy = policy_from_profile(profile)
        self.assertEqual(policy.junction_pause_c, 101)
        self.assertEqual(policy.junction_resume_c, 91)

    def test_junction_hysteresis_validation(self):
        with self.assertRaises(ValueError):
            ThermalPolicy(junction_pause_c=90, junction_resume_c=90)
        with self.assertRaises(ValueError):
            ThermalPolicy(junction_pause_c=80, junction_resume_c=95)

    def test_profile_env_and_template_carry_junction_keys(self):
        profile = load_host_profile(
            environ={
                "FREETALON_THERMAL_JUNCTION_PAUSE_C": "102",
                "FREETALON_JUNCTION_PROBE_CMD": "someprobe --json --once",
            }
        )
        self.assertEqual(profile.thermal_junction_pause_c, 102)
        self.assertEqual(profile.junction_probe_cmd, "someprobe --json --once")
        env = profile.thermal_env()
        self.assertEqual(env["FREETALON_THERMAL_JUNCTION_PAUSE_C"], "102")
        self.assertEqual(env["FREETALON_THERMAL_JUNCTION_RESUME_C"], "90")
        template = load_host_profile(profile_path=SEEKER7_TEMPLATE, environ={})
        self.assertEqual(template.thermal_junction_pause_c, 100)
        self.assertIn("gputemps", template.junction_probe_cmd)
        self.assertIn("--json --once", template.junction_probe_cmd)


class JunctionMonitorTests(unittest.TestCase):
    def test_junction_only_pause_resume_hysteresis(self):
        mon = ThermalMonitor(ThermalPolicy())
        self.assertEqual(mon.feed(_reading(60, 95)), ThermalAction.NONE)
        self.assertEqual(mon.feed(_reading(60, 99)), ThermalAction.NONE)
        self.assertEqual(mon.feed(_reading(61, 100)), ThermalAction.PAUSE)
        self.assertTrue(mon.junction_hold)
        self.assertFalse(mon.core_hold)
        # Hysteresis band: 90..99 while paused changes nothing.
        self.assertEqual(mon.feed(_reading(60, 95)), ThermalAction.NONE)
        self.assertEqual(mon.feed(_reading(60, 90)), ThermalAction.NONE)
        self.assertTrue(mon.paused)
        self.assertEqual(mon.feed(_reading(60, 89)), ThermalAction.RESUME)
        self.assertFalse(mon.paused)
        self.assertEqual(mon.junction_peak_c, 100)
        self.assertEqual(mon.junction_pause_cycles, 1)
        self.assertEqual(mon.pause_cycles, 1)

    def test_core_cooling_does_not_resume_a_junction_hold(self):
        mon = ThermalMonitor(ThermalPolicy())
        self.assertEqual(mon.feed(_reading(86, 60)), ThermalAction.PAUSE)
        self.assertEqual(mon.feed(_reading(87, 101)), ThermalAction.NONE)
        self.assertTrue(mon.core_hold and mon.junction_hold)
        # Core fully cools; junction still hot: NO resume.
        self.assertEqual(mon.feed(_reading(70, 99)), ThermalAction.NONE)
        self.assertTrue(mon.paused)
        # Junction clears too: resume.
        self.assertEqual(mon.feed(_reading(70, 85)), ThermalAction.RESUME)

    def test_junction_cooling_does_not_resume_a_core_hold(self):
        mon = ThermalMonitor(ThermalPolicy())
        self.assertEqual(mon.feed(_reading(60, 104)), ThermalAction.PAUSE)
        self.assertEqual(mon.feed(_reading(88, 104)), ThermalAction.NONE)
        self.assertEqual(mon.feed(_reading(88, 80)), ThermalAction.NONE)
        self.assertTrue(mon.paused)
        self.assertEqual(mon.feed(_reading(77, 80)), ThermalAction.RESUME)

    def test_missing_junction_value_changes_nothing(self):
        mon = ThermalMonitor(ThermalPolicy())
        self.assertEqual(mon.feed(_reading(60, 100)), ThermalAction.PAUSE)
        for _ in range(5):
            self.assertEqual(mon.feed(_reading(60, None)), ThermalAction.NONE)
        self.assertTrue(mon.paused)
        self.assertTrue(mon.junction_hold)
        self.assertEqual(mon.feed(_reading(60, 80)), ThermalAction.RESUME)

    def test_no_junction_readings_is_legacy_behaviour(self):
        mon = ThermalMonitor(ThermalPolicy())
        self.assertEqual(mon.feed(_reading(84)), ThermalAction.NONE)
        self.assertEqual(mon.feed(_reading(85)), ThermalAction.PAUSE)
        self.assertEqual(mon.feed(_reading(80)), ThermalAction.NONE)
        self.assertEqual(mon.feed(_reading(77)), ThermalAction.RESUME)
        self.assertEqual(mon.feed(_reading(90)), ThermalAction.PAUSE)
        self.assertEqual(mon.feed(_reading(91)), ThermalAction.NONE)
        self.assertEqual(mon.feed(_reading(92)), ThermalAction.KILL)
        self.assertIsNone(mon.junction_peak_c)

    def test_kill_precedes_junction_pause(self):
        mon = ThermalMonitor(ThermalPolicy())
        self.assertEqual(mon.feed(_reading(90, 105)), ThermalAction.PAUSE)
        self.assertEqual(mon.feed(_reading(90, 105)), ThermalAction.NONE)
        self.assertEqual(mon.feed(_reading(90, 105)), ThermalAction.KILL)

    def test_no_gpu_never_acts_even_with_junction(self):
        mon = ThermalMonitor(ThermalPolicy())
        reading = GpuReading(GpuState.NO_GPU, junction_c=120)
        self.assertEqual(mon.feed(reading), ThermalAction.NONE)
        self.assertFalse(mon.paused)


class JunctionProbeTests(unittest.TestCase):
    def test_empty_command_declares_no_source(self):
        profile = ScreeningHostProfile(junction_probe_cmd="")
        self.assertIsNone(probe_junction(profile))

    def test_no_gpu_capability_never_probes(self):
        profile = ScreeningHostProfile(
            gpu_capability="none", junction_probe_cmd="someprobe --json --once"
        )
        self.assertIsNone(probe_junction(profile, runner=lambda argv: _completed("58")))

    def test_gputemps_json_parses(self):
        profile = ScreeningHostProfile(junction_probe_cmd="gputemps --json --once")
        out = '{"timestamp":1,"gpus":[{"index":0,"core":49,"junction":58,"vram":56}]}'
        seen = []

        def runner(argv):
            seen.append(argv)
            return _completed(out)

        self.assertEqual(probe_junction(profile, runner=runner), 58.0)
        self.assertEqual(seen[0][1:], ["--json", "--once"])

    def test_bare_number_parses(self):
        profile = ScreeningHostProfile(junction_probe_cmd="probe")
        self.assertEqual(
            probe_junction(profile, runner=lambda argv: _completed("97\n")), 97.0
        )

    def test_failures_resolve_to_none(self):
        profile = ScreeningHostProfile(junction_probe_cmd="probe")
        self.assertIsNone(probe_junction(profile, runner=lambda argv: _completed("", rc=1)))
        self.assertIsNone(probe_junction(profile, runner=lambda argv: _completed("junk")))
        self.assertIsNone(probe_junction(profile, runner=lambda argv: _completed("{}")))

        def boom(argv):
            raise OSError("no such file")

        self.assertIsNone(probe_junction(profile, runner=boom))


class JunctionRecordTests(unittest.TestCase):
    def test_fragment_declares_junction_source_and_policy(self):
        profile = ScreeningHostProfile(junction_probe_cmd="gputemps --json --once")
        fragment = run_record_fragment(profile, _reading(50, 58))
        self.assertEqual(fragment["junction_source"], "declared")
        self.assertEqual(fragment["gpu_junction_c"], 58)
        policy = fragment["thermal_policy"]
        self.assertEqual(policy["junction_pause_c"], 100)
        self.assertEqual(policy["junction_resume_c"], 90)

    def test_fragment_without_source_says_none(self):
        fragment = run_record_fragment(ScreeningHostProfile())
        self.assertEqual(fragment["junction_source"], "none")


class JunctionShellTests(unittest.TestCase):
    def _run_shell(self, body: str) -> str:
        script = f'. "{THERMAL_SH}"\n{body}\n'
        out = subprocess.run(
            ["bash", "-c", script], capture_output=True, text=True, timeout=30
        )
        self.assertEqual(out.returncode, 0, out.stderr)
        return out.stdout.strip()

    def test_shell_thresholds_and_dump(self):
        out = self._run_shell("thermal_dump")
        self.assertIn("FREETALON_THERMAL_JUNCTION_PAUSE_C=100", out)
        self.assertIn("FREETALON_THERMAL_JUNCTION_RESUME_C=90", out)

    def test_shell_junction_temp_from_fake_probe(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            probe = Path(tmp) / "fake-junction-probe"
            probe.write_text(
                "#!/bin/sh\nprintf '%s' '{\"gpus\":[{\"junction\":93}]}'\n"
            )
            probe.chmod(0o755)
            out = self._run_shell(
                f"FREETALON_JUNCTION_PROBE_CMD={probe} gpu_junction_temp"
            )
        self.assertEqual(out, "93")

    def test_shell_junction_temp_no_source_is_empty(self):
        self.assertEqual(self._run_shell("gpu_junction_temp"), "")


if __name__ == "__main__":
    unittest.main()
