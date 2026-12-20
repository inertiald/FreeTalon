"""Command-repair delta (2026-12-19, cdprefix-smoke diagnosis).

Runs 22/24 at c50280e: the v1 fills had already written correct
server.py/store.py (external checks 17/17 and 16/17); the failures
that triggered re-planning were command/module-path failures
(ModuleNotFoundError: tests.test_notes_change_request; "Ran 0
tests"). The re-plan re-emitted the impl files byte-identical to
the standing tree plus a test file, so the #163 gate correctly
rejected it as materialized_test_only_delta -- and the delta never
repaired the failing command.

The salvage (Judge.command_repair_delta, applied by the loop under
the localized-recovery flag after a #163 rejection): when every
declared impl write is content_equals_existing AND the delta
carries a changed command for a failing command node, the delta
proceeds on the command change alone -- the no-op impl writes and
the un-noted test writes are dropped, not materialized. Every
other shape keeps the #163 rejection exactly as before.

Secondary: suite_gate_completions stamps cumulatively on
run_state (loop accumulators + _persist_run_state), so replan
firings are counter-visible.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from freetalon.orchestrator.judge import Judge, RunBudget
from freetalon.orchestrator.loop import LoopRunner
from freetalon.orchestrator.memory import ExperimentStore
from freetalon.orchestrator.models import (
    ExecutionPlan,
    PlanNode,
    TaskIntent,
)
from freetalon.orchestrator.run_store import RunStore
from freetalon.orchestrator.state_store import ExecutionPlanStateStore
from freetalon.orchestrator.tool_registry import ToolRegistry

SERVER_PATH = "freetalon/notes/server.py"
STORE_PATH = "freetalon/notes/store.py"
TEST_PATH = "tests/test_notes_change_request.py"

SERVER = "class Server:\n    pass\n"
STORE = "class Store:\n    pass\n"
TEST_V1 = "import unittest\n\n\nclass T(unittest.TestCase):\n    pass\n"
TEST_V2 = TEST_V1 + "\n# extra\n"

OLD_COMMAND = "./.venv/bin/python -m unittest tests.test_notes_change_request"
NEW_COMMAND = (
    "./.venv/bin/python -m unittest discover -s tests "
    "-p 'test_notes_change_request*.py' -v"
)


def _scaffold(node_id, target, content, clauses):
    return PlanNode(
        id=node_id,
        objective=f"write {target}",
        assigned_claw="scaffold",
        inputs={
            "file_path": target,
            "content": content,
            "clauses": clauses,
        },
        criteria=[{"type": "file_exists"}],
    )


def _command_node(node_id, command):
    return PlanNode(
        id=node_id,
        objective="run the notes tests",
        assigned_claw="bash",
        inputs={
            "command": command,
            "clauses": {"implements": [], "verifies": ["C01"]},
        },
        criteria=[{"type": "exit_code", "equals": 0}],
    )


def _brief():
    return {
        "failed_nodes": [
            {
                "id": "node-5",
                "objective": "run the notes tests",
                "assigned_claw": "bash",
                "hypothesis": "",
                "inputs": {"command": OLD_COMMAND},
                "error": "ModuleNotFoundError: tests.test_notes_change_request",
            }
        ],
        "failing_tests": ["tests.test_notes_change_request.T.test_x"],
    }


def _delta(command=NEW_COMMAND, server_content=SERVER):
    return [
        _scaffold(
            "node-2", SERVER_PATH, server_content,
            {"implements": ["C01"], "verifies": []},
        ),
        _scaffold(
            "node-3", STORE_PATH, STORE,
            {"implements": ["C01"], "verifies": []},
        ),
        _scaffold(
            "node-4", TEST_PATH, TEST_V2,
            {"implements": ["C01"], "verifies": []},
        ),
        _command_node("node-5", command),
    ]


class _TreeCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        for path, text in (
            (SERVER_PATH, SERVER),
            (STORE_PATH, STORE),
            (TEST_PATH, TEST_V1),
        ):
            full = self.root / path
            full.parent.mkdir(parents=True, exist_ok=True)
            full.write_text(text, encoding="utf-8")
        self.judge = Judge(RunBudget())


class TestCommandRepairDelta(_TreeCase):
    def test_i_command_change_proceeds_on_command_alone(self):
        nodes = _delta()
        error = self.judge.validate_delta_plan(
            _brief(), nodes, repo_root=self.root
        )
        self.assertIsNotNone(error)
        self.assertIn("materialized_test_only_delta", error)
        salvage = self.judge.command_repair_delta(
            _brief(), nodes, repo_root=self.root
        )
        self.assertIsNotNone(salvage)
        stripped, record = salvage
        self.assertEqual([n.id for n in stripped], ["node-5"])
        self.assertEqual(
            stripped[0].inputs["command"], NEW_COMMAND
        )
        self.assertEqual(
            record["dropped_impl_paths"], [SERVER_PATH, STORE_PATH]
        )
        self.assertEqual(
            record["command_changes"][0]["from"], OLD_COMMAND
        )
        self.assertIsNone(
            self.judge.validate_delta_plan(
                _brief(), stripped, repo_root=self.root
            )
        )

    def test_ii_no_command_change_still_rejected(self):
        nodes = _delta(command=OLD_COMMAND)
        error = self.judge.validate_delta_plan(
            _brief(), nodes, repo_root=self.root
        )
        self.assertIsNotNone(error)
        self.assertIn("materialized_test_only_delta", error)
        self.assertIsNone(
            self.judge.command_repair_delta(
                _brief(), nodes, repo_root=self.root
            )
        )

    def test_iii_material_impl_write_unchanged_path(self):
        nodes = _delta(server_content=SERVER.replace("pass", "pass  # v2"))
        self.assertIsNone(
            self.judge.validate_delta_plan(
                _brief(), nodes, repo_root=self.root
            )
        )
        self.assertIsNone(
            self.judge.command_repair_delta(
                _brief(), nodes, repo_root=self.root
            )
        )


class TestCumulativeSuiteGateCounter(unittest.TestCase):
    def _persist(self, runner, run_store, run_id, plan, version, cumulative=None):
        kwargs = {}
        if cumulative is not None:
            kwargs["branch_context"] = {
                "suite_gate_completions": cumulative
            }
        runner._persist_run_state(
            run_id,
            judge=Judge(RunBudget(max_replans=3)),
            plan=plan,
            version=version,
            attempts=[],
            decision_history=[],
            version_outcomes={},
            version_probe_results={},
            declared_targets_all=set(),
            repair_candidate_versions=set(),
            branch_records={},
            branch_causes={},
            park_first_seen={},
            started_at="2026-12-19T00:00:00+00:00",
            finished=True,
            **kwargs,
        )
        return run_store.read_run_state(run_id)

    def test_iv_cumulative_stamp_across_replans(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            run_store = RunStore(root / "runs")
            runner = LoopRunner(
                ExecutionPlanStateStore(root / "state.db"),
                ToolRegistry(strict=True),
                run_store=run_store,
                memory_store=ExperimentStore(root / "memory.db"),
            )
            run_store.create_run("run-sgc", {"objective": "x"})
            node = PlanNode(
                id="node-1",
                objective="run true",
                assigned_claw="bash",
                inputs={"command": "true"},
                criteria=[{"type": "exit_code", "equals": 0}],
            )
            plan = ExecutionPlan(
                plan_id="plan-sgc",
                intent=TaskIntent(goal="test goal"),
                nodes=[node],
                metadata={
                    "suite_gate_completions": {"fired": 1, "not_fired": 0}
                },
            )
            # Initial plan stamp alone.
            state = self._persist(runner, run_store, "run-sgc", plan, 1)
            self.assertEqual(
                state["suite_gate_completions"],
                {"fired": 1, "not_fired": 0},
            )
            # A later persist carrying the loop's accumulated total
            # (initial 1 + two replan firings, one not_fired) wins:
            # the cumulative total, not the per-version stamp.
            state = self._persist(
                runner,
                run_store,
                "run-sgc",
                plan,
                2,
                cumulative={"fired": 3, "not_fired": 1},
            )
            self.assertEqual(
                state["suite_gate_completions"],
                {"fired": 3, "not_fired": 1},
            )


class TestCommandGrounding(_TreeCase):
    """Grounding slice (2026-12-19, command-repair smoke diagnosis):
    3 of 4 salvage firings carried a command naming a unittest module
    that does not exist in the tree (freetalon.notes.test_notes,
    freetalon.notes.tests) while the real tests sat at
    tests/test_*.py; every repaired command re-failed
    ModuleNotFoundError / "Ran 0 tests". A kept command whose
    unittest target does not resolve against the tree rejects the
    salvage, and the original #163 rejection stands."""

    def test_v_invented_module_on_repaired_node_rejected(self):
        nodes = _delta(
            command="./.venv/bin/python -m unittest freetalon.notes.test_notes"
        )
        error = self.judge.validate_delta_plan(
            _brief(), nodes, repo_root=self.root
        )
        self.assertIsNotNone(error)
        self.assertIn("materialized_test_only_delta", error)
        self.assertIsNone(
            self.judge.command_repair_delta(
                _brief(), nodes, repo_root=self.root
            )
        )

    def test_vi_invented_module_on_new_node_rejected(self):
        nodes = _delta()
        nodes.append(
            _command_node(
                "node-6",
                "cd /some/worktree && ./.venv/bin/python "
                "-m unittest freetalon.notes.tests",
            )
        )
        self.assertIsNone(
            self.judge.command_repair_delta(
                _brief(), nodes, repo_root=self.root
            )
        )

    def test_vii_real_module_passes_and_stamps_rejection(self):
        command = (
            "./.venv/bin/python -m unittest "
            "tests.test_notes_change_request -v"
        )
        nodes = _delta(command=command)
        salvage = self.judge.command_repair_delta(
            _brief(), nodes, repo_root=self.root
        )
        self.assertIsNotNone(salvage)
        stripped, record = salvage
        self.assertEqual([n.id for n in stripped], ["node-5"])
        self.assertEqual(stripped[0].inputs["command"], command)
        self.assertIn(
            "materialized_test_only_delta",
            record["salvaged_from_rejection"],
        )
        self.assertIsNone(
            self.judge.validate_delta_plan(
                _brief(), stripped, repo_root=self.root
            )
        )

    def test_viii_real_module_with_class_target_passes(self):
        nodes = _delta(
            command=(
                "./.venv/bin/python -m unittest "
                "tests.test_notes_change_request.T"
            )
        )
        salvage = self.judge.command_repair_delta(
            _brief(), nodes, repo_root=self.root
        )
        self.assertIsNotNone(salvage)

    def test_ix_non_unittest_command_untouched(self):
        # Run27 firing 2's shape: a kept cat command. Grounding does
        # not inspect non-unittest commands at all -- the named files
        # do not exist in this tree and the salvage still proceeds.
        command = (
            "cat freetalon/notes/CHANGE_REQUEST.md "
            "freetalon/notes/CONTRACT.md"
        )
        nodes = _delta(command=command)
        salvage = self.judge.command_repair_delta(
            _brief(), nodes, repo_root=self.root
        )
        self.assertIsNotNone(salvage)
        stripped, _record = salvage
        self.assertEqual(stripped[0].inputs["command"], command)


if __name__ == "__main__":
    unittest.main()
