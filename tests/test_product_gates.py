"""Unit tests for runnable clean-install and survival-proof product gates."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from freetalon.recovery.product_gates import (
    main,
    run_clean_install_gate,
    run_survival_proof_gate,
)


class ProductGatesTest(unittest.TestCase):
    def _make_valid_repo(self, root: Path) -> None:
        (root / "freetalon").mkdir(parents=True, exist_ok=True)
        (root / "freetalon" / "__init__.py").write_text('"""FreeTalon test stub."""\n', encoding="utf-8")
        (root / "install.sh").write_text("#!/usr/bin/env bash\n", encoding="utf-8")
        (root / "install.ps1").write_text("# powershell\n", encoding="utf-8")
        (root / "installer.py").write_text("print('ok')\n", encoding="utf-8")
        (root / "requirements.txt").write_text("pydantic==2.0.0 --hash=sha256:abc123\n", encoding="utf-8")

    def test_clean_install_gate_passes_on_valid_repo(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._make_valid_repo(root)
            verdict = run_clean_install_gate(root)
            self.assertTrue(verdict.passed, verdict.to_markdown())

    def test_clean_install_gate_fails_on_missing_asset_and_unpinned_requirements(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._make_valid_repo(root)
            (root / "install.ps1").unlink()
            (root / "requirements.txt").write_text("pydantic==2.0.0\n", encoding="utf-8")
            verdict = run_clean_install_gate(root)
            self.assertFalse(verdict.passed)
            failed = {c.name for c in verdict.checks if not c.passed}
            self.assertIn("front_door_assets", failed)
            self.assertIn("requirements_hash_pinned", failed)

    def test_survival_proof_gate_and_cli_artifacts(self) -> None:
        verdict = run_survival_proof_gate()
        self.assertTrue(verdict.passed, verdict.to_markdown())
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._make_valid_repo(root)
            out_json = root / "out" / "gate.json"
            out_md = root / "out" / "gate.md"
            rc = main(["--gate", "all", "--repo-root", str(root), "--out-json", str(out_json), "--out-md", str(out_md)])
            self.assertEqual(rc, 0)
            data = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertTrue(data["passed"])
            self.assertEqual(len(data["verdicts"]), 2)
            self.assertIn("PASS", out_md.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
