"""Tests for the install pathway's front-door artifacts.

The bootstraps are thin by design (docs/install-pathway-design.md
§2); these tests pin the properties that make them safe to hand a
stranger: the shell script parses and delegates, the PowerShell
script checks before it touches anything and never silently
elevates, and the design doc the QR copy points at exists.
"""

from __future__ import annotations

import shutil
import subprocess
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


class InstallShTests(unittest.TestCase):
    def test_exists_and_parses(self):
        script = REPO_ROOT / "install.sh"
        self.assertTrue(script.is_file())
        sh = shutil.which("sh")
        if sh is None:
            self.skipTest("no POSIX shell on this host")
        result = subprocess.run(
            [sh, "-n", str(script)], capture_output=True, text=True
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_checks_env_and_delegates(self):
        text = (REPO_ROOT / "install.sh").read_text(encoding="utf-8")
        self.assertIn("command -v git", text)
        self.assertIn("(3, 11)", text)  # python floor
        self.assertIn("installer.py --yes", text)  # delegates, does not reimplement
        self.assertIn("FREETALON_RELEASE_ARCHIVE_SHA256", text)  # verify hook

    def test_never_pipes_remote_code(self):
        # The front door clones and pins; its executable body must not
        # curl|sh anything. (The header comment documents how the USER
        # invokes this script, which is a different thing.)
        import re

        lines = (REPO_ROOT / "install.sh").read_text(encoding="utf-8").splitlines()
        body = "\n".join(
            line for line in lines if not line.lstrip().startswith("#")
        )
        # A pipe into a shell interpreter (but not into e.g. shasum):
        self.assertIsNone(re.search(r"\|\s*(sudo\s+)?(ba|da|z)?sh(\s|$)", body))
        self.assertNotIn("curl", body)
        self.assertNotIn("wget", body)


class InstallPs1Tests(unittest.TestCase):
    def setUp(self) -> None:
        self.text = (REPO_ROOT / "install.ps1").read_text(encoding="utf-8")

    def test_winr_one_liner_documented(self):
        self.assertIn("Win+R", self.text)
        self.assertIn("install.ps1 | iex", self.text)

    def test_wsl_door_and_honest_stop(self):
        self.assertIn("wsl --install -d Ubuntu", self.text)
        self.assertIn("Nothing was changed on this machine.", self.text)

    def test_no_silent_elevation_or_reboot(self):
        lowered = self.text.lower()
        self.assertNotIn("start-process -verb runas", lowered)
        self.assertNotIn("restart-computer", lowered)


class DesignDocTests(unittest.TestCase):
    def test_design_doc_present_with_key_decisions(self):
        doc = REPO_ROOT / "docs" / "install-pathway-design.md"
        self.assertTrue(doc.is_file())
        text = doc.read_text(encoding="utf-8")
        self.assertIn("ONLY WORKS ON LOCAL NETWORK/WIFI", text)
        self.assertIn("Wubi", text)
        self.assertIn("PWA", text)


if __name__ == "__main__":
    unittest.main()
