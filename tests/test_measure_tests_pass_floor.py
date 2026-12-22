"""S2 (Track M, 2026-12-22): tests_pass criterion timeout floor.

Track L's diagnosis (Head 1 mechanism 2): every oracle v1 plan
carried a tests_pass criterion with no timeout_s, so
measure._eval_tests_pass ran the ~13-minute suite under its 120s
default — "test suite timed out after 120.0s" in every run, a
manufactured failure. The executor already floors suite COMMAND
nodes at 900s (_SUITE_NODE_TIMEOUT_S); S2 mirrors that floor into
the criterion path.

Boundary tests pin the effective timeout handed to subprocess.run;
the behavioural test runs a suite slower than the declared
timeout_s and requires a real verdict, not a timeout.
"""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from freetalon.orchestrator import measure
from freetalon.orchestrator.measure import evaluate_criterion

FAST_SUITE = "import unittest\n\n\nclass T(unittest.TestCase):\n    def test_ok(self):\n        self.assertTrue(True)\n"

SLOW_SUITE = (
    "import time, unittest\n\n\nclass T(unittest.TestCase):\n"
    "    def test_slow(self):\n        time.sleep(2.5)\n"
)


class TestsPassFloorCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.workdir = Path(tmp.name)
        (self.workdir / "tests").mkdir()
        (self.workdir / "tests" / "test_fast.py").write_text(FAST_SUITE)

    def captured_timeout(self, criterion):
        captured = {}

        def fake_run(cmd, **kwargs):
            captured.update(kwargs)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="OK")

        with mock.patch.object(measure.subprocess, "run", fake_run):
            result = measure._eval_tests_pass(criterion, self.workdir)
        self.assertTrue(result["passed"], result)
        return captured["timeout"]


class TestFloorBoundary(TestsPassFloorCase):
    def test_default_timeout_floored_to_900(self):
        self.assertEqual(self.captured_timeout({"suite": "tests"}), 900.0)

    def test_small_explicit_timeouts_floored(self):
        self.assertEqual(
            self.captured_timeout({"suite": "tests", "timeout_s": 120}), 900.0
        )
        self.assertEqual(
            self.captured_timeout({"suite": "tests", "timeout_s": 30}), 900.0
        )

    def test_large_explicit_timeout_honoured(self):
        self.assertEqual(
            self.captured_timeout({"suite": "tests", "timeout_s": 1800}), 1800.0
        )


class TestFloorBehavioural(TestsPassFloorCase):
    def test_suite_slower_than_declared_timeout_gets_real_verdict(self):
        (self.workdir / "tests" / "test_fast.py").write_text(SLOW_SUITE)
        result = evaluate_criterion(
            {"type": "tests_pass", "suite": "tests", "timeout_s": 1},
            {},
            self.workdir,
        )
        self.assertTrue(result["passed"], result)
        self.assertNotIn("timed out", result["detail"])


if __name__ == "__main__":
    unittest.main()
