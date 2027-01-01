"""Hermetic unit tests for scripts/stage_clean_install_round_f.py."""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from scripts import stage_clean_install_round_f as round_f

SAMPLE_README = """# FreeTalon

## Install (front door)
Run `install.sh` on Linux/macOS or `install.ps1` on Windows.

## Obtaining the release
```bash
git checkout <commit>
git rev-parse HEAD
git archive HEAD | sha256sum
```

## Network allow-list
- `github.com`
- `pypi.org`

## 5-minute local UI
```bash
python3 installer.py --yes
```
"""

SAMPLE_INSTALL_SH = """#!/bin/sh
set -eu
echo "ok"
"""

SAMPLE_INSTALLER_PY = """#!/usr/bin/env python3
import argparse

def main():
    p = argparse.ArgumentParser(description="FreeTalon sample installer")
    p.add_argument("--yes", action="store_true")
    p.parse_args()

if __name__ == "__main__":
    main()
"""

SAMPLE_REQUIREMENTS = """# pinned deps
examplepkg==1.2.3 --hash=sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
"""


def _init_sample_repo(root: Path, *, readme: str = SAMPLE_README) -> tuple[str, str]:
    """Create a real temporary git repo with a baseline commit and a newer HEAD."""
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=str(root), check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(root), check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(root), check=True)

    (root / "README.md").write_text(readme, encoding="utf-8")
    (root / "install.sh").write_text(SAMPLE_INSTALL_SH, encoding="utf-8")
    (root / "install.ps1").write_text("Write-Host 'ok'\n", encoding="utf-8")
    (root / "installer.py").write_text(SAMPLE_INSTALLER_PY, encoding="utf-8")
    (root / "requirements.txt").write_text(SAMPLE_REQUIREMENTS, encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(root), check=True)
    subprocess.run(["git", "commit", "-q", "-m", "baseline"], cwd=str(root), check=True)
    baseline_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=str(root), capture_output=True, text=True, check=True
    ).stdout.strip()

    (root / "NOTES.txt").write_text("newer commit\n", encoding="utf-8")
    subprocess.run(["git", "add", "NOTES.txt"], cwd=str(root), check=True)
    subprocess.run(["git", "commit", "-q", "-m", "advance head"], cwd=str(root), check=True)
    head_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=str(root), capture_output=True, text=True, check=True
    ).stdout.strip()
    return baseline_sha, head_sha


class CleanInstallRoundFTests(unittest.TestCase):
    def test_verify_pinned_baseline_passes_on_valid_git_repo(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            baseline_sha, _head = _init_sample_repo(repo)
            res = round_f.verify_pinned_baseline(repo, baseline_ref=baseline_sha[:7], run_venv=True)
            self.assertTrue(res.passed, msg=f"Unexpected blockers: {res.blockers}")
            self.assertEqual(res.resolved_sha, baseline_sha)
            self.assertIsNotNone(res.archive_sha256)
            self.assertEqual(len(res.archive_sha256 or ""), 64)
            self.assertTrue(all(res.checks.values()))
            self.assertEqual(res.blockers, [])

    def test_verify_pinned_baseline_records_named_blocker_when_commit_missing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            _init_sample_repo(repo)
            res = round_f.verify_pinned_baseline(repo, baseline_ref="deadbeef", run_venv=False)
            self.assertFalse(res.passed)
            self.assertIsNone(res.resolved_sha)
            self.assertEqual(len(res.blockers), 1)
            self.assertEqual(res.blockers[0].blocker_id, "ROUND_F_BASELINE_MISSING")
            self.assertEqual(res.blockers[0].category, "BASELINE_MISSING")

    def test_audit_install_docs_detects_missing_sections_and_internal_leaks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            bad_readme = "# FreeTalon\nRun `python3 installer.py` on seeker7 under /home/seeker.\n"
            _init_sample_repo(repo, readme=bad_readme)
            res = round_f.audit_install_docs(repo)
            self.assertFalse(res.passed)
            self.assertIn("DOCS_NETWORK_ALLOWLIST", res.missing_markers)
            self.assertIn("DOCS_ARCHIVE_HASH", res.missing_markers)
            self.assertGreaterEqual(len(res.internal_leaks), 2)
            categories = {b.category for b in res.blockers}
            self.assertIn("DOCS_GAP", categories)
            self.assertIn("INTERNAL_LEAK", categories)

    def test_acceptance_workload_probe_survives_restart_with_provenance(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            probe_dir = Path(td) / "probe"
            res = round_f.run_acceptance_workload_probe(probe_dir)
            self.assertTrue(res.passed, msg=res.detail)
            self.assertEqual(res.cycles_completed, 2)
            self.assertEqual(res.rows_collected, 6)
            self.assertTrue(res.restart_state_preserved)
            self.assertTrue(res.provenance_verified)
            self.assertEqual(res.blockers, [])

    def test_stage_round_f_creates_two_independent_installer_packets_and_reports(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            stage_dir = Path(td) / "stage"
            baseline_sha, head_sha = _init_sample_repo(repo)
            report = round_f.stage_round_f(
                repo_dir=repo,
                stage_dir=stage_dir,
                baseline_ref=baseline_sha[:7],
                run_venv=True,
            )
            self.assertEqual(report.verdict, "READY_FOR_TRANSFER")
            self.assertEqual(report.target_sha, head_sha)
            self.assertEqual(len(report.packets), 2)
            self.assertEqual(report.blockers, [])
            self.assertTrue((stage_dir / "round_f_staging_report.json").is_file())
            self.assertTrue((stage_dir / "round_f_staging_report.md").is_file())
            for name in ("installer-a", "installer-b"):
                pkt = stage_dir / name
                self.assertTrue((pkt / "TRANSFER_BRIEF.md").is_file())
                manifest = json.loads((pkt / "run_manifest.json").read_text(encoding="utf-8"))
                self.assertEqual(manifest["pinned_baseline_sha"], baseline_sha)
                self.assertEqual(manifest["target_sha"], head_sha)
                self.assertTrue((pkt / "verdict_template.json").is_file())

    def test_evaluate_two_installer_verdicts_pass_and_fail_cases(self) -> None:
        ok_a = {
            "installer_id": "installer-a",
            "install_succeeded": True,
            "docs_only_no_tribal_help": True,
            "baseline_hash_verified": True,
            "acceptance_workload_passed": True,
            "blocking_issues": [],
        }
        ok_b = dict(ok_a, installer_id="installer-b")
        passed = round_f.evaluate_two_installer_verdicts(ok_a, ok_b)
        self.assertTrue(passed.passed)
        self.assertEqual(passed.verdict, "PASSED")
        self.assertEqual(passed.reasons, [])

        bad_b = dict(ok_b, docs_only_no_tribal_help=False, blocking_issues=["missing venv note"])
        failed = round_f.evaluate_two_installer_verdicts(ok_a, bad_b)
        self.assertFalse(failed.passed)
        self.assertEqual(failed.verdict, "FAILED")
        self.assertTrue(failed.installer_a_passed)
        self.assertFalse(failed.installer_b_passed)
        self.assertEqual(len(failed.reasons), 2)

    def test_cli_stage_and_score_subcommands_end_to_end(self) -> None:
        script_path = Path(round_f.__file__).resolve()
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            stage_dir = Path(td) / "stage"
            baseline_sha, _head = _init_sample_repo(repo)

            stage_proc = subprocess.run(
                [
                    sys.executable,
                    str(script_path),
                    "stage",
                    "--repo",
                    str(repo),
                    "--stage-dir",
                    str(stage_dir),
                    "--baseline-ref",
                    baseline_sha[:7],
                    "--skip-venv",
                    "--json",
                ],
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(stage_proc.returncode, 0, msg=stage_proc.stderr)
            staged = json.loads(stage_proc.stdout)
            self.assertEqual(staged["verdict"], "READY_FOR_TRANSFER")

            va_path = stage_dir / "installer-a" / "verdict_template.json"
            vb_path = stage_dir / "installer-b" / "verdict_template.json"
            # Unfilled templates must fail scoring with rc=1.
            score_fail = subprocess.run(
                [sys.executable, str(script_path), "score", "--verdict-a", str(va_path), "--verdict-b", str(vb_path), "--json"],
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(score_fail.returncode, 1)
            self.assertEqual(json.loads(score_fail.stdout)["verdict"], "FAILED")

            # Mark both verdicts complete and passing -> rc=0.
            for p in (va_path, vb_path):
                data = json.loads(p.read_text(encoding="utf-8"))
                data.update(
                    {
                        "install_succeeded": True,
                        "docs_only_no_tribal_help": True,
                        "baseline_hash_verified": True,
                        "acceptance_workload_passed": True,
                        "blocking_issues": [],
                    }
                )
                p.write_text(json.dumps(data), encoding="utf-8")

            score_pass = subprocess.run(
                [sys.executable, str(script_path), "score", "--verdict-a", str(va_path), "--verdict-b", str(vb_path), "--json"],
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(score_pass.returncode, 0, msg=score_pass.stderr)
            self.assertEqual(json.loads(score_pass.stdout)["verdict"], "PASSED")


if __name__ == "__main__":
    unittest.main()
