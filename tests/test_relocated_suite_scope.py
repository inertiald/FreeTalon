"""Relocated-suite scope loss fix (2026-12-28, run 224 diagnosis).

Run 224 node-5 carried a scoped command
``discover -s tests -p 'test_notes*.py'`` that planner relocation
turned into an unscoped tests_pass criterion, burning a 900s
full-suite timeout. These tests pin: (a) relocation preserves the
-p pattern on the criterion, (b) _eval_tests_pass builds the scoped
discover command when a pattern is present and the unscoped one
when absent, (c) run 224's node-5 shape end-to-end.
"""
from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from freetalon.orchestrator import measure, planner as planner_module
from freetalon.orchestrator.models import PlanNode

RUN224_COMMAND = (
    "cd /tmp/wt && ./.venv/bin/python -m unittest discover "
    "-s tests -p 'test_notes*.py' -v"
)


def _write_node(node_id, root, depends_on=None):
    path = root / "pkg" / f"{node_id}.py"
    return PlanNode(
        id=node_id, objective=f"Write {node_id}",
        hypothesis="h", assigned_claw="scaffold",
        inputs={"file_path": str(path), "content": "x = 1\n"},
        outputs=[str(path)], acceptance=["exists"],
        criteria=[{"type": "file_exists", "path": str(path)}],
        depends_on=depends_on or [],
    )


def _bash_node(node_id, command, depends_on=None):
    return PlanNode(
        id=node_id, objective=f"Run {node_id}", hypothesis="h",
        assigned_claw="bash", inputs={"command": command},
        outputs=[], acceptance=["passes"],
        criteria=[{"type": "exit_code", "expected": 0}],
        depends_on=depends_on or [],
    )


class TestRelocationPreservesPattern(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _relocate(self, command):
        check = _bash_node("node-5", command)
        nodes = [_write_node("w1", self.root), check,
                 _write_node("w2", self.root, depends_on=["node-5"])]
        records = planner_module._relocate_full_suite_commands(nodes)
        return check, records

    def test_pattern_preserved_on_criterion(self):
        check, records = self._relocate(RUN224_COMMAND)
        self.assertEqual(len(records), 1, records)
        crits = [c for c in check.criteria if c.get("type") == "tests_pass"]
        self.assertEqual(len(crits), 1, check.criteria)
        self.assertEqual(crits[0].get("suite"), "tests")
        self.assertEqual(crits[0].get("pattern"), "test_notes*.py")
        self.assertEqual(records[0].get("pattern"), "test_notes*.py")

    def test_unscoped_relocation_has_no_pattern(self):
        check, records = self._relocate(
            "cd /tmp/wt && python -m unittest discover -s tests -v")
        self.assertEqual(len(records), 1, records)
        crits = [c for c in check.criteria if c.get("type") == "tests_pass"]
        self.assertEqual(len(crits), 1)
        self.assertNotIn("pattern", crits[0])


class TestEvalTestsPassPattern(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.workdir = Path(tmp.name)
        (self.workdir / "tests").mkdir()
        (self.workdir / "tests" / "test_notes_a.py").write_text("x=1\n")

    def _captured_cmd(self, criterion):
        captured = {}
        def fake_run(cmd, **kwargs):
            captured["cmd"] = cmd
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="OK")
        with mock.patch.object(measure.subprocess, "run", fake_run):
            result = measure._eval_tests_pass(criterion, self.workdir)
        self.assertTrue(result["passed"], result)
        return captured["cmd"]

    def test_scoped_command_when_pattern_present(self):
        cmd = self._captured_cmd(
            {"suite": "tests", "pattern": "test_notes*.py"})
        self.assertIn("-p", cmd)
        self.assertEqual(cmd[cmd.index("-p") + 1], "test_notes*.py")
        self.assertEqual(cmd[cmd.index("-s") + 1], str(self.workdir / "tests"))

    def test_unscoped_command_when_pattern_absent(self):
        cmd = self._captured_cmd({"suite": "tests"})
        self.assertNotIn("-p", cmd)


class TestRun224Replay(unittest.TestCase):
    def test_scoped_pattern_survives_relocation_end_to_end(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            check = _bash_node("node-5", RUN224_COMMAND)
            nodes = [_write_node("w1", root), check,
                     _write_node("w2", root, depends_on=["node-5"])]
            records = planner_module._relocate_full_suite_commands(nodes)
            self.assertEqual(len(records), 1, records)
            crit = [c for c in check.criteria
                    if c.get("type") == "tests_pass"][0]
            workdir = root
            (workdir / "tests").mkdir()
            captured = {}
            def fake_run(cmd, **kwargs):
                captured["cmd"] = cmd
                return subprocess.CompletedProcess(
                    cmd, 0, stdout="", stderr="OK")
            with mock.patch.object(measure.subprocess, "run", fake_run):
                result = measure._eval_tests_pass(crit, workdir)
            self.assertTrue(result["passed"], result)
            cmd = captured["cmd"]
            self.assertIn("-p", cmd)
            self.assertEqual(cmd[cmd.index("-p") + 1], "test_notes*.py")


if __name__ == "__main__":
    unittest.main()
