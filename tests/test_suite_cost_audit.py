"""Hermetic unit tests for scripts/audit_test_suite_cost.py."""

from __future__ import annotations

import importlib.util
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

_SCRIPT_PATH = Path(__file__).resolve().parent.parent / "scripts" / "audit_test_suite_cost.py"


def _load_audit_module():
    spec = importlib.util.spec_from_file_location("audit_test_suite_cost", _SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    prev = sys.modules.get(spec.name)
    try:
        sys.modules[spec.name] = mod
        spec.loader.exec_module(mod)
    finally:
        if prev is None:
            sys.modules.pop(spec.name, None)
        else:
            sys.modules[spec.name] = prev
    return mod


audit = _load_audit_module()


class TestSuiteCostAudit(unittest.TestCase):
    def test_classify_all_five_categories(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tests_dir = root / "tests"
            tests_dir.mkdir()

            # 1. MACHINERY_SUBJECT (real GPU/nvidia-smi + subprocess)
            (tests_dir / "test_gpu_thermal_probe.py").write_text(
                "import subprocess, unittest\n"
                "class TestGpu(unittest.TestCase):\n"
                "    def test_probe(self):\n"
                "        subprocess.run(['nvidia-smi', '--query-gpu=temp'], check=False)\n"
                "        self.assertTrue(True)\n",
                encoding="utf-8",
            )

            # 2. INTEGRATION_IN_UNIT_CLOTHES (sleep-padded sqlite + tempdir)
            (tests_dir / "test_slow_poll_unit.py").write_text(
                "import sqlite3, tempfile, time, unittest\n"
                "class TestSlow(unittest.TestCase):\n"
                "    def test_poll(self):\n"
                "        with tempfile.TemporaryDirectory() as d:\n"
                "            conn = sqlite3.connect(':memory:')\n"
                "            time.sleep(0.01)\n"
                "            time.sleep(0.01)\n"
                "            conn.close()\n"
                "            self.assertIsNotNone(d)\n",
                encoding="utf-8",
            )

            # 3. DUPLICATED_CANDIDATE (historical campaign regression file)
            (tests_dir / "test_campaign_build27.py").write_text(
                "import unittest\n"
                "class TestBuild27(unittest.TestCase):\n"
                "    def test_old(self):\n"
                "        self.assertEqual(1, 1)\n",
                encoding="utf-8",
            )

            # 4. CEREMONY_SCHEMA_ONLY (mock-call assertions dominate)
            (tests_dir / "test_prompt_ceremony.py").write_text(
                "from unittest import TestCase, mock\n"
                "class TestCeremony(TestCase):\n"
                "    def test_mock_calls(self):\n"
                "        m1 = mock.MagicMock()\n"
                "        m2 = mock.Mock()\n"
                "        m3 = mock.MagicMock()\n"
                "        m1()\n"
                "        m2()\n"
                "        m3()\n"
                "        m1.assert_called_once()\n"
                "        m2.assert_called_once()\n"
                "        m3.assert_called_once()\n",
                encoding="utf-8",
            )

            # 5. FAST_HERMETIC_UNIT
            (tests_dir / "test_pure_math.py").write_text(
                "import unittest\n"
                "class TestMath(unittest.TestCase):\n"
                "    def test_add(self):\n"
                "        self.assertEqual(2 + 2, 4)\n",
                encoding="utf-8",
            )

            records = audit.static_scan_dir(tests_dir)
            by_short = {r.module.rsplit(".", 1)[-1]: r for r in records}

            self.assertEqual(by_short["test_gpu_thermal_probe"].category, audit.CATEGORY_MACHINERY_SUBJECT)
            self.assertEqual(by_short["test_slow_poll_unit"].category, audit.CATEGORY_INTEGRATION_IN_UNIT_CLOTHES)
            self.assertEqual(by_short["test_campaign_build27"].category, audit.CATEGORY_DUPLICATED_CANDIDATE)
            self.assertEqual(by_short["test_prompt_ceremony"].category, audit.CATEGORY_CEREMONY_SCHEMA_ONLY)
            self.assertEqual(by_short["test_pure_math"].category, audit.CATEGORY_FAST_HERMETIC_UNIT)

    def test_merge_shard_timing_jsons_from_pr70_shape(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p0 = Path(td) / "shard0.json"
            p1 = Path(td) / "shard1.json"
            p0.write_text(
                json.dumps(
                    {
                        "class_timings": [
                            {"class_id": "tests.test_orchestrator_llm.TestAlpha", "elapsed_s": 12.5},
                            {"class_id": "tests.test_fast.TestOne", "elapsed_s": 0.05},
                        ]
                    }
                ),
                encoding="utf-8",
            )
            p1.write_text(
                json.dumps(
                    {
                        "class_timings": [
                            {"class_id": "tests.test_orchestrator_llm.TestBeta", "elapsed_s": 7.5},
                        ]
                    }
                ),
                encoding="utf-8",
            )
            merged = audit.merge_shard_timing_jsons([p0, p1])
            self.assertAlmostEqual(merged["tests.test_orchestrator_llm"], 20.0, places=5)
            self.assertAlmostEqual(merged["tests.test_fast"], 0.05, places=5)

    def test_live_profile_tests_dir_and_overhead_accounting(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tests_dir = root / "sample_suite"
            tests_dir.mkdir()
            (tests_dir / "__init__.py").write_text("", encoding="utf-8")
            (tests_dir / "test_alpha_sample.py").write_text(
                "import unittest\n"
                "class TestAlphaSample(unittest.TestCase):\n"
                "    def test_ok(self):\n"
                "        self.assertEqual(3 * 3, 9)\n",
                encoding="utf-8",
            )

            durations, ran, fails = audit.profile_tests_dir(tests_dir)
            self.assertEqual(ran, 1)
            self.assertEqual(fails, 0)
            self.assertIn("sample_suite.test_alpha_sample", durations)
            self.assertGreaterEqual(durations["sample_suite.test_alpha_sample"], 0.0)

            oh = audit.HarnessOverhead(
                clone_s=10.0,
                deps_s=20.0,
                shard_dist_s=10.0,
                test_exec_s=60.0,
            )
            self.assertAlmostEqual(oh.fixed_overhead_s, 40.0)
            self.assertAlmostEqual(oh.total_gate_s, 100.0)
            self.assertAlmostEqual(oh.fixed_overhead_pct, 40.0)

    def test_validate_cut_ledger_accepts_complete_entries(self) -> None:
        ledger = {
            "cuts": [
                {
                    "target": "tests.test_campaign_build12",
                    "category": audit.CATEGORY_DUPLICATED_CANDIDATE,
                    "action": "delete",
                    "rationale": "Superseded by canonical planning validators test after T-005.",
                    "removed_coverage": "None beyond duplicate legacy campaign_build12 planner fixture.",
                    "canonical_coverage": "tests.test_planner_validators",
                    "planted_defect_verified": True,
                }
            ]
        }
        res = audit.validate_cut_ledger(ledger, require_planted_defect=True)
        self.assertTrue(res.valid, res.errors)
        self.assertEqual(res.total_cuts, 1)

    def test_validate_cut_ledger_rejects_silent_coverage_loss(self) -> None:
        ledger = {
            "cuts": [
                {
                    "target": "tests.test_backlog_155",
                    "category": audit.CATEGORY_DUPLICATED_CANDIDATE,
                    "action": "delete",
                    "rationale": "Slow test",
                    "removed_coverage": "",
                    "canonical_coverage": "",
                    "planted_defect_verified": False,
                },
                {
                    "target": "tests.test_gpu_probe",
                    "category": audit.CATEGORY_MACHINERY_SUBJECT,
                    "action": "delete",
                    "rationale": "Want faster CI",
                    "removed_coverage": "Real GPU health check",
                },
            ]
        }
        res = audit.validate_cut_ledger(ledger, require_planted_defect=True)
        self.assertFalse(res.valid)
        joined = "\n".join(res.errors)
        self.assertIn("no silent coverage loss", joined)
        self.assertIn("canonical_coverage", joined)
        self.assertIn("override_reason", joined)
        self.assertIn("planted_defect_verified", joined)

    def test_cli_static_scan_and_validate_cuts_exit_codes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tests_dir = root / "tests"
            tests_dir.mkdir()
            (tests_dir / "test_demo.py").write_text(
                "import unittest\n"
                "class TestDemo(unittest.TestCase):\n"
                "    def test_hi(self):\n"
                "        self.assertTrue(True)\n",
                encoding="utf-8",
            )
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = audit.main(
                    ["static-scan", "--tests-dir", str(tests_dir), "--format", "markdown"]
                )
            self.assertEqual(rc, 0)
            self.assertIn("# Test-Suite Cost & Classification Audit", buf.getvalue())
            self.assertIn("tests.test_demo", buf.getvalue())

            bad_ledger = root / "bad_cuts.json"
            bad_ledger.write_text(
                json.dumps({"cuts": [{"target": "tests.test_x", "category": "BAD", "action": "delete"}]}),
                encoding="utf-8",
            )
            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = audit.main(["validate-cuts", "--ledger", str(bad_ledger)])
            self.assertEqual(rc2, 2)
            parsed = json.loads(buf2.getvalue())
            self.assertFalse(parsed["valid"])

    def test_self_scan_is_fast_hermetic_unit(self) -> None:
        rec = audit.static_scan_file(Path(__file__).resolve(), tests_root=Path(__file__).resolve().parent)
        self.assertEqual(rec.category, audit.CATEGORY_FAST_HERMETIC_UNIT)
        self.assertGreaterEqual(rec.test_method_count, 7)


if __name__ == "__main__":
    unittest.main()