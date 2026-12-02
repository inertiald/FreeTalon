"""BACKLOG #84: clone source is separate from the grounding root.

CPU #72 unset FREETALON_REPO_ROOT for the exam child so the planner
grounds on the exam worktree, not the main checkout. That left
_heldout_common's clone source falling back to its seeker7 default
(/home/seeker/projects/FreeTalon) -- a path that does not exist on a
fleet host, so run_heldout.sh could not launch there at all.

The fix pinned here:

* FREETALON_CLONE_SOURCE is a first-class profile key. Unset, it
  resolves to the profile's repo root; explicitly set, it wins.
* With no config, the resolved clone source is exactly the legacy
  seeker7 repo (behaviour on seeker7 unchanged), and as_env() still
  yields exactly the nine S1-pinned keys (clone source travels in
  clone_env(), like the S4 thermal keys travel in thermal_env()).
* With a fleet-style profile (repo root = the node's own checkout),
  the clone source resolves to the node's repo, NOT the seeker7 path.
* The shell profile resolves the same way, and the S2 driver
  header's venv python follows the clone source.
"""
from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path

from freetalon.screening.host_profile import load_host_profile, parse_profile_text

REPO_ROOT = Path(__file__).resolve().parent.parent
SHELL_PROFILE = REPO_ROOT / "scripts" / "screening_host_profile.sh"
COMMON = REPO_ROOT / "scripts" / "screening_driver_common.sh"
FLEET_TEMPLATE = REPO_ROOT / "scripts" / "screening_profiles" / "fleet-node.env.example"
SEEKER7 = "/home/seeker/projects/FreeTalon"
NODE_REPO = "/home/node/FreeTalon"


class CloneSourceResolutionTests(unittest.TestCase):
    def test_no_config_clone_source_is_legacy_seeker7_repo(self) -> None:
        profile = load_host_profile(environ={})
        self.assertEqual(profile.resolved_clone_source, Path(SEEKER7))
        self.assertEqual(profile.clone_env(), {"FREETALON_CLONE_SOURCE": SEEKER7})
        # venv python unchanged on seeker7 (S1 derived-path contract).
        self.assertEqual(profile.venv_python, Path(SEEKER7) / ".venv" / "bin" / "python")
        # as_env stays the nine pinned S1 keys.
        self.assertEqual(len(profile.as_env()), 9)
        self.assertNotIn("FREETALON_CLONE_SOURCE", profile.as_env())

    def test_fleet_profile_clone_source_is_node_repo_not_seeker7(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "node.env"
            path.write_text(
                "FREETALON_HOST_ID=freetalon-8abf\n"
                "FREETALON_WS=/home/node/freetalon-workspace\n"
                f"FREETALON_REPO_ROOT={NODE_REPO}\n"
            )
            profile = load_host_profile(profile_path=path, environ={})
        self.assertEqual(profile.resolved_clone_source, Path(NODE_REPO))
        self.assertNotEqual(str(profile.resolved_clone_source), SEEKER7)
        self.assertEqual(profile.venv_python, Path(NODE_REPO) / ".venv" / "bin" / "python")

    def test_explicit_clone_source_wins_over_repo_root(self) -> None:
        profile = load_host_profile(
            environ={
                "FREETALON_REPO_ROOT": "/some/grounding",
                "FREETALON_CLONE_SOURCE": "/some/clone",
            }
        )
        self.assertEqual(profile.repo_root, Path("/some/grounding"))
        self.assertEqual(profile.resolved_clone_source, Path("/some/clone"))

    def test_caller_env_beats_profile_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "node.env"
            path.write_text(f"FREETALON_CLONE_SOURCE={NODE_REPO}\n")
            profile = load_host_profile(
                profile_path=path,
                environ={"FREETALON_CLONE_SOURCE": "/caller/clone"},
            )
        self.assertEqual(profile.resolved_clone_source, Path("/caller/clone"))

    def test_fleet_template_names_node_clone_source(self) -> None:
        text = FLEET_TEMPLATE.read_text()
        self.assertIn(f"FREETALON_CLONE_SOURCE={NODE_REPO}", text)
        self.assertIn(f"FREETALON_REPO_ROOT={NODE_REPO}", text)
        values = parse_profile_text(text)
        self.assertEqual(values["FREETALON_CLONE_SOURCE"], NODE_REPO)


def _shell_clone(env: dict[str, str], script: Path) -> str:
    full_env = {"PATH": "/usr/bin:/bin", **env}
    proc = subprocess.run(
        ["bash", "-c", f'. "{script}"; echo $FREETALON_CLONE_SOURCE'],
        capture_output=True, text=True, env=full_env, timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


class ShellCloneSourceTests(unittest.TestCase):
    def test_shell_no_config_is_legacy_seeker7(self) -> None:
        self.assertEqual(_shell_clone({}, SHELL_PROFILE), SEEKER7)

    def test_shell_fleet_profile_is_node_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "node.env"
            path.write_text(f"FREETALON_REPO_ROOT={NODE_REPO}\n")
            got = _shell_clone({"FREETALON_HOST_PROFILE": str(path)}, SHELL_PROFILE)
        self.assertEqual(got, NODE_REPO)

    def test_shell_explicit_clone_source_wins(self) -> None:
        got = _shell_clone(
            {"FREETALON_REPO_ROOT": NODE_REPO, "FREETALON_CLONE_SOURCE": "/x/clone"},
            SHELL_PROFILE,
        )
        self.assertEqual(got, "/x/clone")

    def test_driver_common_venv_follows_clone_source(self) -> None:
        full_env = {"PATH": "/usr/bin:/bin", "FREETALON_CLONE_SOURCE": NODE_REPO}
        proc = subprocess.run(
            ["bash", "-c", f'. "{COMMON}"; echo $FREETALON_VENV_PYTHON'],
            capture_output=True, text=True, env=full_env, timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), f"{NODE_REPO}/.venv/bin/python")


if __name__ == "__main__":
    unittest.main()
