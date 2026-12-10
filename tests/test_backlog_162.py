"""BACKLOG #162: clause credit without execution + the mixed-delta
test-edit gap (verification #6 follow-on).

Four fixes from the verify6 addendum + diagnoses at 2aa57a7
(stewbert/tracking/verify6-addendum-diagnosis-2026-12-10.md):

A1 -- executing-verifier requirement (clause_states.node_passed):
a clause was "verified" when any node in its declared verifies
list "passed", and a scaffold write/edit node's pass measures the
write itself. Run 17's server/full-suite verifiers never ran, yet
C08-C10 were credited from an authoring node's declared verifies.
Only an executing (bash / shell_exec) node can confer credit now.

A2 -- failed-executing-verifier veto (clause_states): "failed"
required EVERY in-scope verifier to fail, so one passing sibling
excused an executing verifier that ran and failed -- run 31's
server runner failed in all four versions while the test-edit
node's pass verified C08-C10. A clause-exclusive failed executing
verifier now fails the clause; a shared one caps it at
unverified (#147 attribution), regardless of sibling passes.

B2 -- per-node limb for #155: STOPPED at build time, not built.
Run 30 v4's node-3 shape is declaration-isomorphic to #155's
keeper-adjudicated split shape (test_split_shape_accepted_at_
planner): in both, a test-only implements-declaring node is
covered by a sibling whose implements declaration is a proper
subset of the node's, writing the implementation file. Every
effective per-node rule flags both or neither; the conflict is
reported to the keeper for adjudication instead of improvising
a rule that silently reverses #155.

B3 -- negative-determination brief steering (planner): when the
test-suspect machinery was evaluated and the evidence
affirmatively clears the test (frames in the exercised modules),
the re-plan diagnostics block says NOT TEST-SUSPECT explicitly.
Run 30's briefs were silent and the planner edited correct tests
in three consecutive versions.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from freetalon.orchestrator import planner as planner_module
from freetalon.orchestrator.contract_clauses import clause_states
from freetalon.orchestrator.loop import LoopRunner
from freetalon.orchestrator.models import (
    ExecutionPlan,
    GoalContract,
    PlanNode,
    PlanStatus,
    TaskIntent,
)
from freetalon.orchestrator.run_store import RunStore
from freetalon.orchestrator.state_store import ExecutionPlanStateStore
from freetalon.orchestrator.tool_registry import ToolRegistry, register_default_claws


# -- Shared clause fixtures (the Task C logstream contract shape) ---

C08 = "C08-http-api-server-py"
C09 = "C09-server-construction-server-py"
C10 = "C10-configuration-env-only"
CLAUSES = [
    {"id": C08, "heading": "http api"},
    {"id": C09, "heading": "server construction"},
    {"id": C10, "heading": "configuration"},
]
ALL = [C08, C09, C10]


def _probes_ok(clause_ids=ALL):
    return [
        {"clause_id": cid, "probe": "contract-flow", "ok": True,
         "detail": ""}
        for cid in clause_ids
    ]


def _impl_node(clause_id, node_id=None):
    return PlanNode(
        id=node_id or f"impl-{clause_id}",
        objective="implement", assigned_claw="scaffold",
        inputs={
            "file_path": "freetalon/logstream/server.py",
            "content": "# impl\n",
            "clauses": {"implements": [clause_id], "verifies": []},
        },
        status=PlanStatus.COMPLETED,
        criteria=[{"type": "file_exists"}],
    )


def _scaffold_verify_node(node_id, clause_ids, status=PlanStatus.COMPLETED):
    """A scaffold authoring/edit node in the verify list (run 17
    node-7 / run 31 node-1 shape): exit_code criteria, pass = the
    file was written."""
    return PlanNode(
        id=node_id, objective="author or edit the tests",
        assigned_claw="scaffold",
        inputs={
            "file_path": "tests/test_logstream_server.py",
            "content": "# tests\n",
            "clauses": {"implements": [], "verifies": list(clause_ids)},
        },
        status=status,
        criteria=[{"type": "exit_code", "equals": 0}],
        measurement={"verdict": "PASS"} if status == PlanStatus.COMPLETED else {},
    )


def _bash_verify_node(node_id, clause_ids, status, command, stderr=""):
    inputs = {
        "command": command,
        "clauses": {"implements": [], "verifies": list(clause_ids)},
    }
    if stderr:
        inputs["stderr"] = stderr
    return PlanNode(
        id=node_id, objective="run the tests", assigned_claw="bash",
        inputs=inputs, status=status,
        criteria=[{"type": "exit_code", "equals": 0}],
        measurement=(
            {"verdict": "FAIL"} if status == PlanStatus.FAILED
            else {"verdict": "PASS"} if status == PlanStatus.COMPLETED
            else {}
        ),
    )


# -- A1: executing-verifier requirement ------------------------------


class TestExecutingVerifierRequirement162(unittest.TestCase):
    def test_run17_never_ran_verifiers_cannot_verify(self):
        # Run 17 replay: C08-C10's verify list holds the scaffold
        # authoring node (COMPLETED -- it wrote the file) and the
        # server / full-suite bash nodes, which NEVER RAN (status
        # still DRAFT, no measurement). Probes are green. At base
        # the scaffold's pass verified all three clauses.
        nodes = [_impl_node(c) for c in ALL]
        nodes.append(_scaffold_verify_node("node-7", ALL))
        nodes.append(_bash_verify_node(
            "node-9", ALL, PlanStatus.DRAFT,
            "./.venv/bin/python -m unittest tests.test_logstream_server"))
        nodes.append(_bash_verify_node(
            "node-10", ALL, PlanStatus.DRAFT,
            "./.venv/bin/python -m unittest discover -s tests"))
        states = clause_states(CLAUSES, nodes, _probes_ok())
        for cid in ALL:
            self.assertEqual(states[cid]["state"], "unverified", states[cid])
            self.assertIn(
                "verification node has not passed", states[cid]["reasons"])

    def test_genuine_executing_verifier_still_verifies(self):
        # Preserved: a bash verifier that ran and passed confers
        # credit exactly as before, probes or no probes.
        nodes = [_impl_node(c) for c in ALL]
        nodes.append(_bash_verify_node(
            "node-9", ALL, PlanStatus.COMPLETED,
            "./.venv/bin/python -m unittest tests.test_logstream_server"))
        with_probes = clause_states(CLAUSES, nodes, _probes_ok())
        without_probes = clause_states(CLAUSES, nodes, [])
        for cid in ALL:
            self.assertEqual(with_probes[cid]["state"], "verified")
            self.assertEqual(without_probes[cid]["state"], "verified")

    def test_failed_write_node_does_not_veto(self):
        # Preserved / scoped: the A2 veto is for EXECUTING
        # verifiers. A failed scaffold node in the verify list
        # beside a passing executing verifier changes nothing.
        nodes = [_impl_node(C08)]
        nodes.append(_scaffold_verify_node(
            "node-7", [C08], status=PlanStatus.FAILED))
        nodes.append(_bash_verify_node(
            "node-9", [C08], PlanStatus.COMPLETED,
            "./.venv/bin/python -m unittest tests.test_logstream_server"))
        states = clause_states(CLAUSES[:1], nodes, _probes_ok([C08]))
        self.assertEqual(states[C08]["state"], "verified", states[C08])


# -- A2: failed-executing-verifier veto -------------------------------


class TestFailedExecutingVerifierVeto162(unittest.TestCase):
    def _run31_nodes(self):
        nodes = [_impl_node(c) for c in ALL]
        # node-1: the test-EDIT node -- PASS (the edit was written).
        nodes.append(_scaffold_verify_node("node-1", ALL))
        # node-2: the server runner -- FAILED in every version,
        # partial unittest counts in its captured output.
        nodes.append(_bash_verify_node(
            "node-2", ALL, PlanStatus.FAILED,
            "./.venv/bin/python -m unittest tests.test_logstream_server",
            stderr="Ran 31 tests in 2.0s\nFAILED (failures=3)\n"))
        # node-3: a genuine executing sibling that PASSED (the
        # store module) -- the passing sibling that excused node-2
        # at base.
        nodes.append(_bash_verify_node(
            "node-3", ALL, PlanStatus.COMPLETED,
            "./.venv/bin/python -m unittest tests.test_logstream_store"))
        return nodes

    def test_run31_shape_caps_at_unverified(self):
        states = clause_states(CLAUSES, self._run31_nodes(), _probes_ok())
        for cid in ALL:
            self.assertEqual(states[cid]["state"], "unverified", states[cid])
            self.assertTrue(
                any("node-2" in r and "BACKLOG #162" in r
                    for r in states[cid]["reasons"]),
                states[cid]["reasons"])

    def test_exclusive_failed_executing_verifier_fails_clause(self):
        c05 = "C05-windows"
        clauses = [{"id": c05, "heading": "windows"}]
        nodes = [_impl_node(c05)]
        nodes.append(_bash_verify_node(
            "node-x", [c05], PlanStatus.FAILED,
            "./.venv/bin/python -m unittest tests.test_windows",
            stderr="Ran 4 tests in 0.5s\nFAILED (failures=4)\n"))
        nodes.append(_bash_verify_node(
            "node-y", [c05], PlanStatus.COMPLETED,
            "./.venv/bin/python -m unittest tests.test_store"))
        states = clause_states(clauses, nodes, _probes_ok([c05]))
        self.assertEqual(states[c05]["state"], "failed", states[c05])

    def test_shared_failing_runner_alone_stays_unverified(self):
        # Preserved (#147 / #161 F-B shape): the shared runner is
        # the ONLY verifier and failed partially -- unverified,
        # not failed, exactly as before A2.
        nodes = [_impl_node(c) for c in ALL]
        nodes.append(_bash_verify_node(
            "node-9", ALL, PlanStatus.FAILED,
            "./.venv/bin/python -m unittest tests.test_logstream_server",
            stderr="Ran 25 tests in 1.0s\nFAILED (errors=2)\n"))
        states = clause_states(CLAUSES, nodes, [])
        for cid in ALL:
            self.assertEqual(states[cid]["state"], "unverified", states[cid])


# -- A1/A2 at the verdict seam (loop._evaluate_goal) ------------------


def _make_runner(tmpdir):
    store = ExecutionPlanStateStore(db_path=Path(tmpdir) / "state.db")
    registry = ToolRegistry(strict=True)
    register_default_claws(registry)
    run_store = RunStore(Path(tmpdir) / "runs")
    return LoopRunner(store, registry, run_store=run_store)


def _plan(nodes):
    return ExecutionPlan(
        plan_id="plan-162", intent=TaskIntent(goal="test"),
        nodes=nodes, metadata={"contract_clauses": CLAUSES},
    )


class TestVerdictSeam162(unittest.TestCase):
    def test_run31_shape_is_inconclusive_not_completed(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = _make_runner(tmp)
            case = TestFailedExecutingVerifierVeto162()
            plan = _plan(case._run31_nodes())
            plan.status = PlanStatus.FAILED
            verdict, detail = runner._evaluate_goal(
                GoalContract(objective="clause demo"), plan, [], 1.0,
                "re-plan budget spent (3 re-plans)",
                prior_verified_clause_ids=set(),
            )
            self.assertEqual(verdict, "INCONCLUSIVE")
            self.assertIn("unverified: C08", detail)

    def test_run17_shape_cannot_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = _make_runner(tmp)
            nodes = [_impl_node(c) for c in ALL]
            nodes.append(_scaffold_verify_node("node-7", ALL))
            nodes.append(_bash_verify_node(
                "node-9", ALL, PlanStatus.DRAFT,
                "./.venv/bin/python -m unittest tests.test_logstream_server"))
            plan = _plan(nodes)
            plan.status = PlanStatus.FAILED
            verdict, _detail = runner._evaluate_goal(
                GoalContract(objective="clause demo"), plan, [], 1.0,
                "re-plan budget spent (3 re-plans)",
                prior_verified_clause_ids=set(),
            )
            self.assertEqual(verdict, "INCONCLUSIVE")


# -- B3: negative-determination brief steering -------------------------

TEST_TEXT = '''import unittest

from pkg import server  # noqa: F401


class LogStreamTests(unittest.TestCase):
    def test_records_recent_limit(self):
        status = self._request("/records/recent?limit=2")
        self.assertEqual(status, 200)

    def _request(self, path):
        return server.handle(path)
'''

# Run 30's shape: the unittest traceback's frames live in the
# exercised module (server.py do_GET) -- the implementation raised.
TRACEBACK_THROUGH_MODULE = (
    "Traceback (most recent call last):\n"
    '  File "tests/test_logstream.py", line 10, in test_records_recent_limit\n'
    "    status = self._request(\"/records/recent?limit=2\")\n"
    '  File "tests/test_logstream.py", line 14, in _request\n'
    "    return server.handle(path)\n"
    '  File "pkg/server.py", line 182, in do_GET\n'
    "    self._handle_request()\n"
    '  File "pkg/server.py", line 91, in _handle_request\n'
    "    raise ValueError('boom')\n"
    "ValueError: boom\n"
)

# The suspect shape: frames only inside the test file.
TRACEBACK_TEST_ONLY = (
    "Traceback (most recent call last):\n"
    '  File "tests/test_logstream.py", line 10, in test_records_recent_limit\n'
    "    status = self._request(\"/records/recent?limit=2\")\n"
    '  File "tests/test_logstream.py", line 14, in _request\n'
    "    return 404\n"
    "AssertionError: 404 != 200\n"
)

FAILING_ID = "tests.test_logstream.LogStreamTests.test_records_recent_limit"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


class TestNegativeDeterminationSteering162(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        _write(self.root / "pkg" / "__init__.py", "")
        _write(self.root / "pkg" / "server.py", "def handle(p):\n    return 200\n")
        _write(self.root / "tests" / "test_logstream.py", TEST_TEXT)

    def _diagnostics(self, diagnostics):
        brief = {
            "failing_tests": [FAILING_ID],
            "produced_files": ["pkg/server.py"],
            "failed_nodes": [{"id": "node-4", "diagnostics": diagnostics}],
        }
        return planner_module._replan_diagnostics(
            brief, self.root, has_spec=False)

    def test_run30_shape_renders_not_test_suspect(self):
        block, suspect_map = self._diagnostics(TRACEBACK_THROUGH_MODULE)
        self.assertIn("NOT TEST-SUSPECT (system)", block)
        self.assertIn("tests/test_logstream.py", block)
        self.assertIn("repair the implementation, not the tests", block)
        entry = suspect_map[FAILING_ID]
        self.assertNotIn("test_suspect", entry)
        self.assertIn("not_test_suspect_reason", entry)
        self.assertIn("pkg/server.py", entry["not_test_suspect_reason"])

    def test_suspect_shape_has_no_negative_line(self):
        block, suspect_map = self._diagnostics(TRACEBACK_TEST_ONLY)
        self.assertIn("TEST SUSPECT (system)", block)
        self.assertNotIn("NOT TEST-SUSPECT", block)
        self.assertTrue(suspect_map[FAILING_ID]["test_suspect"])

    def test_no_evidence_no_determination_either_way(self):
        block, suspect_map = self._diagnostics("node died without output")
        self.assertNotIn("TEST SUSPECT (system)", block)
        self.assertNotIn("NOT TEST-SUSPECT", block)
        entry = suspect_map[FAILING_ID]
        self.assertNotIn("test_suspect", entry)
        self.assertNotIn("not_test_suspect_reason", entry)


if __name__ == "__main__":
    unittest.main()
