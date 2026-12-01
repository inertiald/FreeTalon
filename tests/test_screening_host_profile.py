from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path

from freetalon.screening.host_profile import (
    ScreeningHostProfile,
    load_host_profile,
    parse_profile_text,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
SHELL_PROFILE = REPO_ROOT / "scripts" / "screening_host_profile.sh"
SEEKER7_TEMPLATE = REPO_ROOT / "scripts" / "screening_profiles" / "seeker7.env.example"

# The exact values the held-out launchers resolved before slice S1
# (run_heldout.sh:12-24 / run_heldout_f100.sh:12-24 on seeker7).
LEGACY_DEFAULTS = {
    "FREETALON_HOST_ID": "seeker7",
    "FREETALON_WS": "/home/seeker/freetalon-workspace",
    "FREETALON_REPO_ROOT": "/home/seeker/projects/FreeTalon",
    "FREETALON_HELDOUT_DIR": "/home/seeker/freetalon-workspace/tools/heldout",
    "FREETALON_CRITIC_ENV": "/home/seeker/freetalon-workspace/critic.env",
    "FREETALON_OLLAMA_BASE_URL": "http://localhost:11434",
    "FREETALON_OLLAMA_MODEL": "qwen3.8:27b",
    "FREETALON_FAN_CMD": "/home/seeker/freetalon-workspace/tools/set-gpu-fans.sh",
    "FREETALON_GPU_PROBE_CMD": "nvidia-smi",
}


class DefaultsTests(unittest.TestCase):
    def test_no_config_is_byte_identical_to_legacy(self) -> None:
        profile = load_host_profile(environ={})
        self.assertEqual(profile.as_env(), LEGACY_DEFAULTS)

    def test_dataclass_defaults_match_legacy(self) -> None:
        self.assertEqual(ScreeningHostProfile().as_env(), LEGACY_DEFAULTS)

    def test_derived_paths(self) -> None:
        profile = load_host_profile(environ={})
        self.assertEqual(
            profile.venv_python,
            Path("/home/seeker/projects/FreeTalon/.venv/bin/python"),
        )
        self.assertEqual(profile.logs_dir, Path("/home/seeker/freetalon-workspace/logs"))

    def test_seeker7_template_resolves_to_legacy(self) -> None:
        profile = load_host_profile(profile_path=SEEKER7_TEMPLATE, environ={})
        self.assertEqual(profile.as_env(), LEGACY_DEFAULTS)


class OverrideTests(unittest.TestCase):
    def test_model_is_overrideable(self) -> None:
        # The audit's S1 headline fix: run_heldout.sh:24 hard-exported
        # the model; a caller value must now win.
        profile = load_host_profile(environ={"FREETALON_OLLAMA_MODEL": "other:7b"})
        self.assertEqual(profile.ollama_model, "other:7b")

    def test_env_beats_profile_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "host.env"
            path.write_text(
                "FREETALON_HOST_ID=node1\nFREETALON_WS=/home/node/freetalon-workspace\n"
            )
            profile = load_host_profile(
                profile_path=path, environ={"FREETALON_WS": "/caller/ws"}
            )
        self.assertEqual(profile.host_id, "node1")
        self.assertEqual(profile.workspace, Path("/caller/ws"))
        # Derived paths follow the winning workspace value.
        self.assertEqual(
            profile.resolved_heldout_dir, Path("/caller/ws/tools/heldout")
        )
        self.assertEqual(profile.resolved_critic_env, Path("/caller/ws/critic.env"))

    def test_profile_path_from_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "host.env"
            path.write_text("FREETALON_HOST_ID=node3\n")
            profile = load_host_profile(
                environ={"FREETALON_HOST_PROFILE": str(path)}
            )
        self.assertEqual(profile.host_id, "node3")


class ParseTests(unittest.TestCase):
    def test_comments_blanks_export_and_quotes(self) -> None:
        values = parse_profile_text(
            "# comment\n\nexport FREETALON_HOST_ID='node1'\n"
            'FREETALON_GPU_PROBE_CMD="nvidia-smi"\n'
        )
        self.assertEqual(
            values,
            {"FREETALON_HOST_ID": "node1", "FREETALON_GPU_PROBE_CMD": "nvidia-smi"},
        )

    def test_unknown_key_rejected(self) -> None:
        with self.assertRaises(ValueError):
            parse_profile_text("FREETALON_OLLAMA_MODELL=qwen3.8:27b\n")

    def test_malformed_line_rejected(self) -> None:
        with self.assertRaises(ValueError):
            parse_profile_text("not-a-key-value-line\n")

    def test_empty_value_rejected(self) -> None:
        with self.assertRaises(ValueError):
            parse_profile_text("FREETALON_HOST_ID=\n")


class ShellProfileTests(unittest.TestCase):
    def _print(self, env: dict[str, str]) -> dict[str, str]:
        full_env = {"PATH": "/usr/bin:/bin", **env}
        proc = subprocess.run(
            ["bash", str(SHELL_PROFILE), "--print"],
            capture_output=True,
            text=True,
            env=full_env,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return dict(
            line.split("=", 1) for line in proc.stdout.strip().splitlines()
        )

    def test_shell_defaults_match_legacy(self) -> None:
        self.assertEqual(self._print({}), LEGACY_DEFAULTS)

    def test_shell_model_override_wins(self) -> None:
        out = self._print({"FREETALON_OLLAMA_MODEL": "other:7b"})
        self.assertEqual(out["FREETALON_OLLAMA_MODEL"], "other:7b")

    def test_shell_profile_file_and_env_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "host.env"
            path.write_text(
                "FREETALON_HOST_ID=node1\nFREETALON_WS=/home/node/freetalon-workspace\n"
            )
            out = self._print(
                {
                    "FREETALON_HOST_PROFILE": str(path),
                    "FREETALON_WS": "/caller/ws",
                }
            )
        self.assertEqual(out["FREETALON_HOST_ID"], "node1")
        self.assertEqual(out["FREETALON_WS"], "/caller/ws")
        self.assertEqual(out["FREETALON_HELDOUT_DIR"], "/caller/ws/tools/heldout")


if __name__ == "__main__":
    unittest.main()
