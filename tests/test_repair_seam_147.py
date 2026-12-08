"""BACKLOG #147: Task C repair-seam fix (diagnosis at e96a252, runs 3+4).

Four fixes, each with a falsifiable unit-level replay of the
observed run 3 / run 4 shapes:

1. Seam guard: local repair declines a test-file target, above all
   when the traceback lands in an implementation file.
2. Delta validator: (a) the system-facts split keeps an anchor
   clause must-implement per shared-verifier group, so the run-4
   one-node verify-only plan (implements [] everywhere) is
   rejected by clause_delta_errors; (b) pytest / absolute-path
   verify commands are rejected instead of spending budget.
3. Brief diagnostics: the implementation traceback (frames + first
   exception line) rides the brief, not just the unittest tail.
4. Clause granularity: a shared monolithic verify node that fails
   with some tests passing leaves its clauses unverified, not
   failed; a sole-clause verifier still fails its clause.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from freetalon.orchestrator import planner as planner_module
from freetalon.orchestrator.contract_clauses import (
    clause_delta_errors,
    clause_states,
)
from freetalon.orchestrator.judge import Judge, implementation_traceback
from freetalon.orchestrator.models import (
    ExecutionPlan,
    GoalContract,
    PlanNode,
    PlanStatus,
    RunBudget,
    TaskIntent,
)

SERVER_SRC = '''\
class Handler:
    def do_GET(self):
        count = len(store.records)
        return count
'''

TEST_SRC = '''\
import unittest


class TestHealth(unittest.TestCase):
    def test_health_empty(self):
        self.assertEqual(1, 2)
'''

DIAG = (
    'Traceback (most recent call last):\n'
    '  File "server.py", line 3, in do_GET\n'
    "AttributeError: 'LogStreamStore' object has no attribute 'records'\n"
    '  File "tests/test_logstream_server.py", line 6, in test_health_empty\n'
    'AssertionError: 1 != 2\n'
    'Ran 25 tests in 1.0s\nFAILED (errors=2)\n'
)


def _write_node(node_id, target, content, clauses=None):
    inputs = {"file_path": target, "content": content}
    if clauses is not None:
        inputs["clauses"] = clauses
    return PlanNode(
        id=node_id, objective=f"write {target}", assigned_claw="scaffold",
        inputs=inputs, status=PlanStatus.COMPLETED,
        criteria=[{"type": "file_exists"}],
    )


def _failed_node(node_id="node-9", command="./.venv/bin/python -m unittest tests.test_logstream_server"):
    return PlanNode(
        id=node_id, objective="run server tests", assigned_claw="bash",
        inputs={"command": command, "stderr": DIAG},
        status=PlanStatus.FAILED,
        measurement={"verdict": "FAIL", "results": [
            {"measured": True, "passed": False,
             "criterion": {"type": "exit_code", "equals": 0}}]},
        criteria=[{"type": "exit_code", "equals": 0}],
    )


class TestSeamGuard(unittest.TestCase):
    def _plan_and_brief(self, root: Path):
        (root / "server.py").write_text(SERVER_SRC)
        (root / "tests").mkdir(exist_ok=True)
        (root / "tests" / "test_logstream_server.py").write_text(TEST_SRC)
        nodes = [
            _write_node("node-3", "server.py", SERVER_SRC),
            _write_node("node-7", "tests/test_logstream_server.py", TEST_SRC),
            _failed_node(),
        ]
        plan = ExecutionPlan(
            plan_id="p147", intent=TaskIntent(goal="build it"),
            nodes=nodes, metadata={"repo_root": str(root)},
        )
        brief = {"failed_nodes": [{
            "id": "node-9",
            "measurement": nodes[2].measurement,
            "diagnostics": DIAG,
            "inputs": dict(nodes[2].inputs),
        }]}
        return plan, brief

    def test_test_target_with_impl_traceback_is_declined(self):
        with tempfile.TemporaryDirectory() as tmp:
            plan, brief = self._plan_and_brief(Path(tmp))
            target, decline = planner_module._local_repair_target(
                plan, brief, Path(tmp))
            self.assertIsNone(target)
            self.assertIsNotNone(decline)
            self.assertIn(decline[0], (
                "test_target_impl_traceback", "test_file_target"))

    def test_is_test_file_path(self):
        f = planner_module._is_test_file_path
        self.assertTrue(f("tests/test_logstream_server.py"))
        self.assertTrue(f("/x/test_health.py"))
        self.assertTrue(f("foo_test.py"))
        self.assertFalse(f("freetalon/orchestrator/planner.py"))
        self.assertFalse(f("server.py"))


CLAUSES = [
    {"id": "C08", "heading": "http api"},
    {"id": "C09", "heading": "server construction"},
    {"id": "C10", "heading": "configuration"},
]


class TestDeltaValidator(unittest.TestCase):
    def test_system_facts_split_keeps_anchor(self):
        brief = {
            "uncovered_clauses": [
                {"id": c["id"], "reasons": ["every verification node failed"],
                 "state": "failed", "verify_nodes": ["node-9"]}
                for c in CLAUSES],
            "clause_system_facts": {
                c["id"]: {
                    "implement_passed": True, "probe_failed": False,
                    "failed_verify_nodes": ["node-9"],
                    "verify_nodes": ["node-9"],
                } for c in CLAUSES},
        }
        must, verify_only = planner_module._replan_required_clause_split(
            brief, CLAUSES)
        self.assertTrue(must, "anchor clause must stay must-implement")
        self.assertEqual(sorted(must + verify_only), ["C08", "C09", "C10"])

    def test_run4_degenerate_plan_rejected(self):
        # run 4 v4 shape: one node, verifies all, implements nothing
        node = PlanNode(
            id="node-1", objective="verify only", assigned_claw="bash",
            inputs={"command": "./.venv/bin/python -m unittest tests.test_logstream_server",
                    "clauses": {"implements": [], "verifies": ["C08", "C09", "C10"]}},
            criteria=[{"type": "exit_code", "equals": 0}],
        )
        errors = clause_delta_errors([node], CLAUSES, ["C08", "C09", "C10"])
        self.assertTrue(errors)
        self.assertTrue(any("not implemented" in e for e in errors))

    def test_verify_command_errors(self):
        def node(cmd):
            return PlanNode(id="n1", objective="v", assigned_claw="bash",
                            inputs={"command": cmd},
                            criteria=[{"type": "exit_code", "equals": 0}])
        bad1 = planner_module._delta_verify_command_errors(
            [node("/home/seeker/projects/FreeTalon/.venv/bin/python -m pytest tests/test_logstream_server.py -v")])
        self.assertTrue(bad1)
        bad2 = planner_module._delta_verify_command_errors(
            [node("./.venv/bin/python -m pytest tests/x.py")])
        self.assertTrue(bad2)
        bad3 = planner_module._delta_verify_command_errors(
            [node("/usr/bin/python3 -m unittest tests.x")])
        self.assertTrue(bad3)
        good = planner_module._delta_verify_command_errors(
            [node("./.venv/bin/python -m unittest tests.test_logstream_server")])
        self.assertEqual(good, [])


class TestBriefTraceback(unittest.TestCase):
    def test_implementation_traceback_extracted(self):
        node = _failed_node()
        text = implementation_traceback(node)
        self.assertIn("server.py", text)
        self.assertIn("AttributeError", text)
        self.assertNotIn("test_logstream_server.py\", line 6", text)

    def test_brief_carries_traceback(self):
        node = _failed_node()
        judge = Judge(RunBudget())
        contract = GoalContract(objective="build it")
        plan = ExecutionPlan(plan_id="p", intent=TaskIntent(goal="build it"),
                             nodes=[node])
        brief = judge.build_replan_brief(contract, plan, [], [], 1)
        entry = brief["failed_nodes"][0]
        self.assertIn("server.py", entry["implementation_traceback"])
        self.assertIn("AttributeError", entry["diagnostics"])


class TestClauseGranularity(unittest.TestCase):
    def _verify_node(self, clauses, ran=25, failed=2):
        out = (f"Ran {ran} tests in 1.0s\n"
               f"FAILED (errors={failed})\n")
        return PlanNode(
            id="node-9", objective="run module", assigned_claw="bash",
            inputs={"command": "./.venv/bin/python -m unittest tests.test_logstream_server",
                    "stderr": out,
                    "clauses": {"implements": [], "verifies": clauses}},
            status=PlanStatus.FAILED,
            criteria=[{"type": "exit_code", "equals": 0}],
        )

    def _impl_node(self, clause):
        return PlanNode(
            id=f"impl-{clause}", objective="impl", assigned_claw="scaffold",
            inputs={"clauses": {"implements": [clause], "verifies": []}},
            status=PlanStatus.COMPLETED,
            criteria=[{"type": "file_exists"}],
        )

    def test_shared_partial_failure_is_unverified_not_failed(self):
        nodes = [self._impl_node(c["id"]) for c in CLAUSES]
        nodes.append(self._verify_node(["C08", "C09", "C10"]))
        states = clause_states(CLAUSES, nodes, [])
        for c in CLAUSES:
            self.assertEqual(states[c["id"]]["state"], "unverified",
                             states[c["id"]])

    def test_sole_verifier_failure_still_failed(self):
        nodes = [self._impl_node("C08"), self._verify_node(["C08"])]
        states = clause_states(CLAUSES[:1], nodes, [])
        self.assertEqual(states["C08"]["state"], "failed")


if __name__ == "__main__":
    unittest.main()
