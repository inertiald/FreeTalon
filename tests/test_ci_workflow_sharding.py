"""Hermetic unit & contract tests for parallelized GitHub Actions CI.

Pins the GITHUB CI PARALLELIZATION deliverables (Stewbert Response #45):
1. ``scripts/run_ci_test_shard.py`` partitions tests across N shards via
   deterministic class-level LPT packing with 100% coverage, zero overlap,
   multi-class mega-file splitting, and per-class timing JSON output.
2. ``.github/workflows/tests.yml`` runs an 8-shard matrix with
   ``fail-fast: false`` exclusively on GitHub-hosted ``ubuntu-latest``
   runners, caches pip, and drops ``dev/**`` from ``on.push.branches`` to
   eliminate duplicate PR+push runs and train cancel-streams.
3. ``.github/workflows/gpu-tests.yml`` stays ``[self-hosted, gpu]`` with
   ``workflow_dispatch`` + GPU/screening ``paths:`` filtering, never accepts
   ``pull_request`` events, and does not run the full hermetic unit suite on
   ``seeker7``.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml  # type: ignore

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"
SHARD_SCRIPT = REPO_ROOT / "scripts" / "run_ci_test_shard.py"


def _load_shard_module():
    spec = importlib.util.spec_from_file_location("run_ci_test_shard", SHARD_SCRIPT)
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


def _load_workflow(filename: str) -> tuple[str, dict]:
    path = WORKFLOWS_DIR / filename
    text = path.read_text(encoding="utf-8")
    doc = yaml.safe_load(text)
    assert isinstance(doc, dict)
    return text, doc


def _get_on_block(doc: dict) -> dict:
    # PyYAML 1.1 parses bare `on:` as boolean True.
    on_block = doc.get("on", doc.get(True, {}))
    assert isinstance(on_block, dict)
    return on_block


class CiTestShardRunnerTests(unittest.TestCase):
    def test_lpt_sharding_covers_all_tests_disjointly_and_splits_mega_file(self) -> None:
        mod = _load_shard_module()
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            # Simulate a mega-file with 10 classes (5 tests each = 50 tests)
            # plus 6 small files (2 tests each = 12 tests).
            mega_lines = ["import unittest\n"]
            for c in range(10):
                mega_lines.append(f"class MegaClass{c}(unittest.TestCase):\n")
                for m in range(5):
                    mega_lines.append(f"    def test_m{m}(self): self.assertTrue(True)\n")
            (tdir / "test_mega.py").write_text("".join(mega_lines), encoding="utf-8")

            for i in range(6):
                (tdir / f"test_small_{i}.py").write_text(
                    "import unittest\n"
                    f"class Small{i}(unittest.TestCase):\n"
                    "    def test_a(self): self.assertEqual(1, 1)\n"
                    "    def test_b(self): self.assertEqual(2, 2)\n",
                    encoding="utf-8",
                )

            buckets = mod.discover_class_buckets(start_dir=str(tdir), top_level_dir=str(tdir))
            self.assertEqual(len(buckets), 16)
            self.assertEqual(sum(b.count for b in buckets), 62)

            shards = mod.assign_shards_lpt(buckets, shard_count=8)
            self.assertEqual(len(shards), 8)

            # Union equals 100% of discovered tests, zero overlap.
            seen_ids: list[str] = []
            for s in shards:
                for b in s:
                    seen_ids.extend(t.id() for t in b.tests)
            self.assertEqual(len(seen_ids), 62)
            self.assertEqual(len(set(seen_ids)), 62)

            # Mega-file classes must be spread across multiple shards, not trapped on one.
            mega_shards = {
                idx
                for idx, s in enumerate(shards)
                if any(b.module == "test_mega" for b in s)
            }
            self.assertEqual(len(mega_shards), 8)

            # LPT balance: max shard load should be close to 62/8 = 7.75 (<= 10).
            loads = [sum(b.count for b in s) for s in shards]
            self.assertLessEqual(max(loads), 10)
            self.assertGreaterEqual(min(loads), 5)

            # Determinism: repeated assignment produces identical shard keys.
            shards2 = mod.assign_shards_lpt(buckets, shard_count=8)
            self.assertEqual(
                [[b.key for b in s] for s in shards],
                [[b.key for b in s] for s in shards2],
            )

    def test_cli_runs_shard_writes_timing_json_and_propagates_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp) / "suite"
            tdir.mkdir()
            (tdir / "test_ok.py").write_text(
                "import unittest\n"
                "class OkCase(unittest.TestCase):\n"
                "    def test_pass(self): self.assertEqual(2 + 2, 4)\n",
                encoding="utf-8",
            )
            timing_file = Path(tmp) / "timing.json"
            proc = subprocess.run(
                [
                    sys.executable,
                    str(SHARD_SCRIPT),
                    "--shard-index",
                    "0",
                    "--shard-count",
                    "2",
                    "--start-dir",
                    str(tdir),
                    "--top-level-dir",
                    str(tdir),
                    "--timing-json",
                    str(timing_file),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            self.assertTrue(timing_file.is_file())
            data = json.loads(timing_file.read_text(encoding="utf-8"))
            self.assertTrue(data["was_successful"])
            self.assertEqual(data["shard_tests"], 1)
            self.assertEqual(data["total_tests"], 1)

            # Now add a failing test and verify non-zero exit code.
            (tdir / "test_fail.py").write_text(
                "import unittest\n"
                "class FailCase(unittest.TestCase):\n"
                "    def test_boom(self): self.fail('expected failure')\n",
                encoding="utf-8",
            )
            fail_proc = subprocess.run(
                [
                    sys.executable,
                    str(SHARD_SCRIPT),
                    "--shard-index",
                    "0",
                    "--shard-count",
                    "1",
                    "--start-dir",
                    str(tdir),
                    "--top-level-dir",
                    str(tdir),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(fail_proc.returncode, 0)

    def test_cli_rejects_out_of_range_shard_index(self) -> None:
        proc = subprocess.run(
            [
                sys.executable,
                str(SHARD_SCRIPT),
                "--shard-index",
                "8",
                "--shard-count",
                "8",
                "--list-only",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(proc.returncode, 0)


class CiWorkflowParallelizationContractTests(unittest.TestCase):
    def test_tests_workflow_is_8_way_matrix_hermetic_and_no_dev_push_churn(self) -> None:
        text, doc = _load_workflow("tests.yml")
        on_block = _get_on_block(doc)

        # Triggers: PRs to main + pushes to main + workflow_dispatch; NO dev/** push churn.
        self.assertIn("pull_request", on_block)
        self.assertIn("push", on_block)
        self.assertIn("workflow_dispatch", on_block)
        push_branches = on_block["push"].get("branches", [])
        self.assertIn("main", push_branches)
        self.assertNotIn("dev/**", push_branches)

        job = doc["jobs"]["tests"]
        self.assertEqual(job["runs-on"], "ubuntu-latest")
        self.assertNotIn("self-hosted", str(job["runs-on"]))

        strategy = job["strategy"]
        self.assertIs(strategy["fail-fast"], False)
        self.assertEqual(strategy["matrix"]["shard"], list(range(8)))

        # Must invoke the sharded runner and cache pip.
        self.assertIn("scripts/run_ci_test_shard.py", text)
        self.assertIn("--shard-count 8", text)
        setup_steps = [
            s for s in job["steps"] if str(s.get("uses", "")).startswith("actions/setup-python")
        ]
        self.assertEqual(len(setup_steps), 1)
        self.assertEqual(setup_steps[0].get("with", {}).get("cache"), "pip")

    def test_gpu_tests_workflow_is_path_scoped_and_skips_full_unit_suite(self) -> None:
        text, doc = _load_workflow("gpu-tests.yml")
        on_block = _get_on_block(doc)

        self.assertIn("workflow_dispatch", on_block)
        self.assertNotIn("pull_request", on_block)
        self.assertNotIn("pull_request_target", on_block)

        push_cfg = on_block.get("push", {})
        paths = push_cfg.get("paths", [])
        self.assertTrue(paths, "gpu-tests.yml push trigger must be path-scoped")
        self.assertTrue(
            any("screening" in p for p in paths),
            "gpu-tests.yml paths filter must include screening paths",
        )

        job = doc["jobs"]["gpu-tests"]
        self.assertEqual(job["runs-on"], ["self-hosted", "gpu"])
        # Full mocked unit suite must not run on seeker7.
        self.assertNotIn("unittest discover -s tests", text)


if __name__ == "__main__":
    unittest.main()