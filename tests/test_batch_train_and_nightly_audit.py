"""Hermetic unit tests for batch_merge_train.py and nightly_gate_audit.py."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from scripts.batch_merge_train import (
    PrEntry,
    classify_solo_gate_reasons,
    plan_batches,
    run_halve_bisect,
)
from scripts.nightly_gate_audit import (
    check_worktree_clean,
    diff_timings,
    load_timing_shards,
    run_order_independence_audit,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


class TestBatchMergeTrain(unittest.TestCase):
    def test_solo_gate_classification_three_classes(self) -> None:
        self.assertEqual(
            classify_solo_gate_reasons(["freetalon/orchestrator/planning/foo.py"]),
            ("CORE_EXECUTION_ENGINE",),
        )
        self.assertEqual(
            classify_solo_gate_reasons([".github/workflows/tests.yml"]),
            ("GATE_AND_TRAIN_MACHINERY",),
        )
        self.assertEqual(
            classify_solo_gate_reasons(["scripts/screening_thermal.sh"]),
            ("LIVE_HARDWARE_THERMAL_DRIVER",),
        )
        self.assertEqual(
            classify_solo_gate_reasons(["scripts/helper.py", "tests/test_helper.py"]),
            (),
        )

    def test_plan_batches_isolates_solo_and_defers_overlap(self) -> None:
        prs = [
            PrEntry(37, "dev/a", ("docs/a.md", "freetalon/a.py")),
            PrEntry(38, "dev/b", ("docs/b.md", "freetalon/b.py")),
            PrEntry(50, "dev/solo", ("freetalon/orchestrator/planning/core.py",)),
            PrEntry(39, "dev/c", ("docs/a.md", "freetalon/c.py")),  # overlaps #37
            PrEntry(40, "dev/d", ("docs/d.md", "freetalon/d.py")),
        ]
        units = plan_batches(prs, batch_size=3)
        self.assertEqual([u.kind for u in units], ["solo", "batch", "batch"])
        self.assertEqual([p.number for p in units[0].prs], [50])
        self.assertEqual(units[0].solo_reasons, ("CORE_EXECUTION_ENGINE",))
        self.assertEqual([p.number for p in units[1].prs], [37, 38, 40])
        self.assertEqual([p.number for p in units[2].prs], [39])

    def test_halve_bisect_isolates_single_and_multi_offenders(self) -> None:
        # Single offender (#39) in a 6-PR batch already known to have failed
        res_single = run_halve_bisect(
            [37, 38, 39, 40, 41, 70],
            gate_fn=lambda subset: 39 not in subset,
            initial_failed=True,
        )
        self.assertEqual(res_single.offenders, (39,))
        self.assertEqual(sorted(res_single.clean), [37, 38, 40, 41, 70])
        self.assertLessEqual(len(res_single.steps), 6)

        # Two offenders (#38 and #41)
        res_multi = run_halve_bisect(
            [37, 38, 39, 40, 41, 70],
            gate_fn=lambda subset: not ({38, 41} & set(subset)),
            initial_failed=True,
        )
        self.assertEqual(res_multi.offenders, (38, 41))
        self.assertEqual(sorted(res_multi.clean), [37, 39, 40, 70])

    def test_batch_merge_train_cli_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            inp = Path(tmp) / "prs.json"
            inp.write_text(
                json.dumps(
                    [
                        {"number": 37, "branch": "dev/37", "files": ["a.py"]},
                        {"number": 38, "branch": "dev/38", "files": ["b.py"]},
                        {"number": 70, "branch": "dev/70", "files": [".github/workflows/tests.yml"]},
                    ]
                ),
                encoding="utf-8",
            )
            p1 = subprocess.run(
                [sys.executable, str(REPO_ROOT / "scripts/batch_merge_train.py"), "plan", "--input", str(inp), "--json"],
                capture_output=True,
                text=True,
                check=True,
            )
            plan_out = json.loads(p1.stdout)
            self.assertEqual(plan_out["solo_units"], 1)
            self.assertEqual(plan_out["batch_units"], 1)

            p2 = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "scripts/batch_merge_train.py"),
                    "bisect",
                    "--batch",
                    "37,38,39,40,41,70",
                    "--verdict",
                    "FAIL",
                    "--json",
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            bisect_out = json.loads(p2.stdout)
            self.assertEqual(bisect_out["action"], "HALVE_BISECT")
            self.assertEqual(bisect_out["next_splits"], [[37, 38, 39], [40, 41, 70]])


class TestNightlyGateAudit(unittest.TestCase):
    def test_timing_shards_merge_and_regression_diff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            s0 = Path(tmp) / "shard0.json"
            s1 = Path(tmp) / "shard1.json"
            s0.write_text(
                json.dumps({"timings": [{"class": "tests.test_a.TestA", "seconds": 2.0}]}),
                encoding="utf-8",
            )
            s1.write_text(
                json.dumps({"classes": {"tests.test_b.TestB": 4.0, "tests.test_c.TestC": 0.4}}),
                encoding="utf-8",
            )
            merged = load_timing_shards([s0, s1])
            self.assertEqual(merged["tests.test_a.TestA"], 2.0)
            self.assertEqual(merged["tests.test_b.TestB"], 4.0)

            # Small jitter below min_delta_s passes; real regression fails
            ok_rep = diff_timings(
                merged,
                {
                    "tests.test_a.TestA": 2.3,
                    "tests.test_b.TestB": 4.4,
                    "tests.test_c.TestC": 0.9,
                },
                pct_threshold=0.25,
                min_delta_s=1.0,
            )
            self.assertTrue(ok_rep.ok)

            bad_rep = diff_timings(
                merged,
                {
                    "tests.test_a.TestA": 3.5,  # +1.5s, +75% -> regression
                    "tests.test_b.TestB": 4.0,
                    "tests.test_c.TestC": 0.4,
                },
                pct_threshold=0.25,
                min_delta_s=1.0,
            )
            self.assertFalse(bad_rep.ok)
            self.assertEqual(len(bad_rep.regressions), 1)
            self.assertEqual(bad_rep.regressions[0].test_class, "tests.test_a.TestA")

    def test_order_audit_passes_clean_and_catches_order_coupling(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Clean independent modules
            (root / "mod_a.py").write_text(
                "import unittest\nclass A(unittest.TestCase):\n    def test_ok(self): self.assertEqual(1, 1)\n",
                encoding="utf-8",
            )
            (root / "mod_b.py").write_text(
                "import unittest\nclass B(unittest.TestCase):\n    def test_ok(self): self.assertEqual(2, 2)\n",
                encoding="utf-8",
            )
            clean_rep = run_order_independence_audit(["mod_a", "mod_b"], seed=7, cwd=root)
            self.assertTrue(clean_rep.ok)
            self.assertEqual(clean_rep.runs[0].modules, ("mod_a", "mod_b"))
            self.assertEqual(clean_rep.runs[1].modules, ("mod_b", "mod_a"))

            # Order-coupled pair: mod_second fails unless mod_first runs first
            (root / "mod_first.py").write_text(
                "import os, unittest\n"
                "class F(unittest.TestCase):\n"
                "    def test_set(self): os.environ['FT_AUDIT_ORDER_TOKEN'] = 'ready'\n",
                encoding="utf-8",
            )
            (root / "mod_second.py").write_text(
                "import os, unittest\n"
                "class S(unittest.TestCase):\n"
                "    def test_need(self): self.assertEqual(os.environ.get('FT_AUDIT_ORDER_TOKEN'), 'ready')\n",
                encoding="utf-8",
            )
            coupled_rep = run_order_independence_audit(
                ["mod_first", "mod_second"], seed=7, cwd=root
            )
            self.assertFalse(coupled_rep.ok)
            self.assertTrue(coupled_rep.runs[0].ok)
            self.assertFalse(coupled_rep.runs[1].ok)

    def test_order_audit_catches_resource_warning_leak(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            leak_file = root / "sample.txt"
            leak_file.write_text("hello", encoding="utf-8")
            (root / "mod_leak.py").write_text(
                "import gc, unittest\n"
                f"P = {str(leak_file)!r}\n"
                "class L(unittest.TestCase):\n"
                "    def test_leak(self):\n"
                "        f = open(P, 'r', encoding='utf-8')\n"
                "        f.read()\n"
                "        del f\n"
                "        gc.collect()\n",
                encoding="utf-8",
            )
            rep = run_order_independence_audit(["mod_leak"], seed=1, cwd=root)
            self.assertFalse(rep.ok)

    def test_worktree_check_clean_and_dirty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
            (repo / "README.md").write_text("hi\n", encoding="utf-8")
            subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)

            clean = check_worktree_clean(repo)
            self.assertTrue(clean.ok)
            self.assertEqual(clean.dirty_entries, ())

            (repo / "stray.tmp").write_text("litter\n", encoding="utf-8")
            dirty = check_worktree_clean(repo)
            self.assertFalse(dirty.ok)
            self.assertEqual(len(dirty.dirty_entries), 1)


if __name__ == "__main__":
    unittest.main()
