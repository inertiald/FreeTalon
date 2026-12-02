"""S2 adoption tests: drivers/launchers resolve through the S1 profile.

Slice S2 of the 2026-11-30 screening-portability audit adopts the S1
ScreeningHostProfile in the live launchers and de-hardwires the driver
layer. The adoption contract, pinned here:

* a driver-shaped shell script that sources
  scripts/screening_driver_common.sh resolves, with NO profile/config
  present, byte-identically to the legacy hardwired values (the same
  LEGACY_DEFAULTS the S1 tests pin, plus the derived tools/venv paths
  the drivers used to hardwire);
* a profile file (FREETALON_HOST_PROFILE) re-points workspace, repo,
  held-out dir, critic.env, fan command and the Ollama URL/model, and
  every derived path follows the winning workspace value;
* caller environment beats the profile file (S1 resolution order);
* the Ollama model is an override-able default, not a hard export
  (the audit flagged the hard export at run_heldout.sh:24 and the
  identical line in run_heldout_screen27.sh);
* S0 decided (2026-12-02): the fleet-node template points at
  the seeker7 fleet-segment Ollama (10.50.0.1:11434).
"""
from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
COMMON = REPO_ROOT / "scripts" / "screening_driver_common.sh"
FLEET_TEMPLATE = REPO_ROOT / "scripts" / "screening_profiles" / "fleet-node.env.example"

LEGACY_DUMP = {
    "FREETALON_HOST_ID": "seeker7",
    "FREETALON_WS": "/home/seeker/freetalon-workspace",
    "FREETALON_REPO_ROOT": "/home/seeker/projects/FreeTalon",
    "FREETALON_HELDOUT_DIR": "/home/seeker/freetalon-workspace/tools/heldout",
    "FREETALON_CRITIC_ENV": "/home/seeker/freetalon-workspace/critic.env",
    "FREETALON_OLLAMA_BASE_URL": "http://localhost:11434",
    "FREETALON_OLLAMA_MODEL": "qwen3.8:27b",
    "FREETALON_FAN_CMD": "/home/seeker/freetalon-workspace/tools/set-gpu-fans.sh",
    "FREETALON_GPU_PROBE_CMD": "nvidia-smi",
    "FREETALON_TOOLS_DIR": "/home/seeker/freetalon-workspace/tools",
    "FREETALON_VENV_PYTHON": "/home/seeker/projects/FreeTalon/.venv/bin/python",
}

# A driver-shaped script following the S2 adoption pattern: source the
# common header, honour FREETALON_DRY_RUN=1 with a resolution dump.
DRIVER_FIXTURE = """#!/bin/bash
set -u
. "{common}"
if [ "${{FREETALON_DRY_RUN:-0}}" = "1" ]; then screening_resolution_dump; exit 0; fi
echo SHOULD_NOT_RUN
"""


def run_dump(env_extra: dict[str, str]) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("FREETALON_")}
    env.update(env_extra)
    with tempfile.TemporaryDirectory() as tmp:
        fixture = Path(tmp) / "driver-fixture.sh"
        fixture.write_text(DRIVER_FIXTURE.format(common=COMMON))
        out = subprocess.run(
            ["bash", str(fixture)],
            capture_output=True, text=True, env=env, timeout=30,
        )
    assert out.returncode == 0, out.stderr
    assert "SHOULD_NOT_RUN" not in out.stdout
    return dict(
        line.split("=", 1) for line in out.stdout.strip().splitlines() if "=" in line
    )


class NoConfigTests(unittest.TestCase):
    def test_no_config_dump_is_byte_identical_to_legacy(self) -> None:
        self.assertEqual(run_dump({"FREETALON_DRY_RUN": "1"}), LEGACY_DUMP)

    def test_sourcing_twice_is_harmless(self) -> None:
        env = {k: v for k, v in os.environ.items() if not k.startswith("FREETALON_")}
        script = f'. "{COMMON}"; . "{COMMON}"; screening_resolution_dump'
        out = subprocess.run(
            ["bash", "-c", script], capture_output=True, text=True, env=env, timeout=30
        )
        self.assertEqual(out.returncode, 0, out.stderr)
        got = dict(
            line.split("=", 1) for line in out.stdout.strip().splitlines() if "=" in line
        )
        self.assertEqual(got, LEGACY_DUMP)


class ProfileOverrideTests(unittest.TestCase):
    def test_profile_file_repoints_everything(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp) / "node.env"
            profile.write_text(
                "FREETALON_HOST_ID=node1\n"
                "FREETALON_WS=/home/node/freetalon-workspace\n"
                "FREETALON_REPO_ROOT=/home/node/FreeTalon\n"
                "FREETALON_OLLAMA_BASE_URL=http://10.50.0.1:11434\n"
            )
            got = run_dump(
                {"FREETALON_DRY_RUN": "1", "FREETALON_HOST_PROFILE": str(profile)}
            )
        self.assertEqual(got["FREETALON_HOST_ID"], "node1")
        self.assertEqual(got["FREETALON_WS"], "/home/node/freetalon-workspace")
        self.assertEqual(
            got["FREETALON_HELDOUT_DIR"], "/home/node/freetalon-workspace/tools/heldout"
        )
        self.assertEqual(
            got["FREETALON_CRITIC_ENV"], "/home/node/freetalon-workspace/critic.env"
        )
        self.assertEqual(
            got["FREETALON_FAN_CMD"],
            "/home/node/freetalon-workspace/tools/set-gpu-fans.sh",
        )
        self.assertEqual(got["FREETALON_VENV_PYTHON"], "/home/node/FreeTalon/.venv/bin/python")
        # The profile value passes through resolution verbatim.
        self.assertEqual(got["FREETALON_OLLAMA_BASE_URL"], "http://10.50.0.1:11434")

    def test_caller_env_beats_profile_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp) / "node.env"
            profile.write_text("FREETALON_WS=/home/node/freetalon-workspace\n")
            got = run_dump(
                {
                    "FREETALON_DRY_RUN": "1",
                    "FREETALON_HOST_PROFILE": str(profile),
                    "FREETALON_WS": "/caller/ws",
                }
            )
        self.assertEqual(got["FREETALON_WS"], "/caller/ws")
        self.assertEqual(got["FREETALON_HELDOUT_DIR"], "/caller/ws/tools/heldout")

    def test_model_is_overrideable_not_hard_exported(self) -> None:
        got = run_dump({"FREETALON_DRY_RUN": "1", "FREETALON_OLLAMA_MODEL": "other:7b"})
        self.assertEqual(got["FREETALON_OLLAMA_MODEL"], "other:7b")


class S0DecisionTests(unittest.TestCase):
    def test_fleet_template_points_at_seeker7_fleet_ollama(self) -> None:
        text = FLEET_TEMPLATE.read_text()
        self.assertIn("FREETALON_OLLAMA_BASE_URL=http://10.50.0.1:11434", text)
        self.assertNotIn("REPLACE-MODEL-HOST", text)
        self.assertIn("DECIDED (S0", text)


if __name__ == "__main__":
    unittest.main()
