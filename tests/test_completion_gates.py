"""Hermetic unit tests for Survival-Proof & Clean-Install Completion Gates."""
from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_script(name: str):
    path = REPO_ROOT / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    prev = sys.modules.get(name)
    try:
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
    finally:
        if prev is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = prev
    return mod


survival_proof_gate = _load_script("survival_proof_gate")
clean_install_gate = _load_script("clean_install_gate")


class SurvivalProofGateTests(unittest.TestCase):
    def test_full_local_survival_suite_passes_and_writes_artifact(self) -> None:
        report = survival_proof_gate.run_survival_gate(mode="local", repo_root=REPO_ROOT)
        self.assertTrue(report.passed, [p for p in report.proofs if not p.passed])
        self.assertEqual(len(report.proofs), 5)
        self.assertEqual([p.proof_id for p in report.proofs], ["SP-01", "SP-02", "SP-03", "SP-04", "SP-05"])

        md = survival_proof_gate.format_markdown(report)
        self.assertIn("Survival-Proof Gate — PASS", md)
        self.assertIn("5/5", md)

        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "survival-record.json"
            rc = survival_proof_gate.main(["--format", "json", "--output", str(out)])
            self.assertEqual(rc, 0)
            data = json.loads(out.read_text(encoding="utf-8"))
            self.assertTrue(data["passed"])
            self.assertEqual(data["passed_count"], 5)

    def test_failing_proof_marks_gate_failed(self) -> None:
        def _boom(_workdir: Path):
            raise RuntimeError("injected survival failure")

        report = survival_proof_gate.run_survival_gate(proofs=(_boom,), mode="local")
        self.assertFalse(report.passed)
        self.assertEqual(len(report.proofs), 1)
        self.assertFalse(report.proofs[0].passed)
        self.assertIn("injected survival failure", report.proofs[0].detail)


class CleanInstallGateTests(unittest.TestCase):
    def _make_fixture_repo(self, base: Path, broken_sh: bool = False) -> Path:
        repo = base / "repo"
        repo.mkdir(parents=True, exist_ok=True)
        sh_body = (
            "#!/bin/sh\nif [ broken\n"
            if broken_sh
            else '#!/bin/sh\nREPO_URL="https://github.com/inertiald/FreeTalon.git"\n# requires python3 >= 3.11\nexit 0\n'
        )
        (repo / "install.sh").write_text(sh_body, encoding="utf-8")
        (repo / "installer.py").write_text(
            "import argparse\np = argparse.ArgumentParser()\np.parse_args()\n",
            encoding="utf-8",
        )
        (repo / "orchestrator.py").write_text(
            "import argparse\np = argparse.ArgumentParser()\np.parse_args()\n",
            encoding="utf-8",
        )
        (repo / "requirements.txt").write_text("pyyaml>=6.0\n", encoding="utf-8")
        return repo

    def test_offline_clean_install_gate_passes_and_writes_artifact(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = self._make_fixture_repo(Path(td))
            out = Path(td) / "clean-install-record.json"
            rc = clean_install_gate.main(["--repo-root", str(repo), "--format", "json", "--output", str(out)])
            self.assertEqual(rc, 0)
            data = json.loads(out.read_text(encoding="utf-8"))
            self.assertTrue(data["passed"])
            self.assertEqual(data["passed_count"], 6)
            self.assertEqual(data["total_count"], 6)
            self.assertEqual(
                [s["step_id"] for s in data["steps"]],
                ["CI-01", "CI-02", "CI-03", "CI-04", "CI-05", "CI-06"],
            )

    def test_broken_install_sh_fails_ci01(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = self._make_fixture_repo(Path(td), broken_sh=True)
            report = clean_install_gate.run_clean_install_gate(repo_root=repo, install_deps=False)
            self.assertFalse(report.passed)
            self.assertFalse(report.steps[0].passed)
            self.assertEqual(report.steps[0].step_id, "CI-01")
            md = clean_install_gate.format_markdown(report)
            self.assertIn("Clean-Install Gate — FAIL", md)


if __name__ == "__main__":
    unittest.main()