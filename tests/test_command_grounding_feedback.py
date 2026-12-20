"""Command-grounding feedback (2026-12-20, commandgrounding smoke
diagnosis, runs 28/29 at dd5ab23).

Grounding was exercised on all 4 terminal #163 rejections and its
reject branch engaged 4/4 -- every kept unittest command targeted
the invented module freetalon.notes.tests.test_change_request,
which resolves in no standing tree, so the salvage returned None
and #163 stood. But a grounding refusal left NO trace (bare None):
the 4/4 count was a reconstruction, not a counter, and the planner
never learned where its own test file actually lives.

This slice (one seam, at the loop.py salvage call site; NO
acceptance-behavior change): when a command-repair salvage is
refused by tree-grounding, the loop emits ONE audit event
loop.replan.command_repair_grounding_rejected carrying the
unresolved target and the kept command, and feeds the refusal back
into the rebrief -- the brief carries
command_repair_grounding_feedback with the refusal AND the
tree-resolved candidate derived from the delta's own test-write
path -- so the model's next replan can target a module that
exists. What the salvage accepts or rejects is unchanged, and a
refusal still leaves the original #163 rejection standing.
"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from freetalon.orchestrator.judge import Judge, RunBudget
from freetalon.orchestrator.loop import LoopRunner
from freetalon.orchestrator.memory import ExperimentStore
from freetalon.orchestrator.models import (
    ExecutionPlan,
    GoalContract,
    PlanNode,
    TaskIntent,
)
from freetalon.orchestrator.planner import _format_brief_for_prompt
from freetalon.orchestrator.run_store import RunStore
from freetalon.orchestrator.state_store import ExecutionPlanStateStore
from freetalon.orchestrator.tool_registry import (
    ToolRegistry,
    register_default_claws,
)

SERVER_PATH = "freetalon/notes/server.py"
STORE_PATH = "freetalon/notes/store.py"
TEST_PATH = "tests/test_notes_change_request.py"

SERVER = "class Server:\n    pass\n"
STORE = "class Store:\n    pass\n"
TEST_V1 = "import unittest\n\n\nclass T(unittest.TestCase):\n    pass\n"
TEST_V2 = TEST_V1 + "\n# extra\n"

OLD_COMMAND = "./.venv/bin/python -m unittest tests.test_notes_change_request"
INVENTED_COMMAND = (
    "./.venv/bin/python -m unittest "
    "freetalon.notes.tests.test_change_request -v"
)
INVENTED_TARGET = "freetalon.notes.tests.test_change_request"
CANDIDATE_TARGET = "tests.test_notes_change_request"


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


def _delta(command=INVENTED_COMMAND, test_path=TEST_PATH):
    return [
        _scaffold(
            "node-2", SERVER_PATH, SERVER,
            {"implements": ["C01"], "verifies": []},
        ),
        _scaffold(
            "node-3", STORE_PATH, STORE,
            {"implements": ["C01"], "verifies": []},
        ),
        _scaffold(
            "node-4", test_path, TEST_V2,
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


class TestGroundingRejectionProbe(_TreeCase):
    def test_i_grounding_refusal_record_carries_target_command_candidate(self):
        nodes = _delta()
        self.assertIsNone(
            self.judge.command_repair_delta(
                _brief(), nodes, repo_root=self.root
            )
        )
        record = self.judge.command_repair_grounding_rejection(
            _brief(), nodes, repo_root=self.root
        )
        self.assertIsNotNone(record)
        self.assertEqual(record["unresolved_target"], INVENTED_TARGET)
        self.assertEqual(record["kept_command"], INVENTED_COMMAND)
        self.assertEqual(record["node"], "node-5")
        # The delta wrote tests/test_notes_change_request.py, which
        # stands in the tree -> the candidate is its dotted module.
        self.assertEqual(record["candidate_target"], CANDIDATE_TARGET)
        self.assertEqual(record["candidate_path"], TEST_PATH)

    def test_ii_no_candidate_when_delta_test_write_does_not_resolve(self):
        nodes = _delta(
            test_path="freetalon/notes/tests/test_change_request.py"
        )
        record = self.judge.command_repair_grounding_rejection(
            _brief(), nodes, repo_root=self.root
        )
        self.assertIsNotNone(record)
        self.assertEqual(record["unresolved_target"], INVENTED_TARGET)
        self.assertEqual(record["candidate_target"], "")
        self.assertEqual(record["candidate_path"], "")

    def test_iii_probe_silent_for_non_grounding_salvage_refusals(self):
        # No command change: the salvage returns None for a
        # kept-empty reason, NOT grounding -- the probe must not
        # mislabel it as a grounding refusal.
        nodes = _delta(command=OLD_COMMAND)
        self.assertIsNone(
            self.judge.command_repair_delta(
                _brief(), nodes, repo_root=self.root
            )
        )
        self.assertIsNone(
            self.judge.command_repair_grounding_rejection(
                _brief(), nodes, repo_root=self.root
            )
        )

    def test_iv_probe_silent_when_salvage_accepted(self):
        command = (
            "./.venv/bin/python -m unittest "
            "tests.test_notes_change_request -v"
        )
        nodes = _delta(command=command)
        self.assertIsNotNone(
            self.judge.command_repair_delta(
                _brief(), nodes, repo_root=self.root
            )
        )
        self.assertIsNone(
            self.judge.command_repair_grounding_rejection(
                _brief(), nodes, repo_root=self.root
            )
        )


class TestCandidateFromDeltaWrite(_TreeCase):
    def test_viii_candidate_when_delta_test_file_not_yet_standing(self):
        # Feedback-smoke shape (runs 32/33 at 346a73a): the delta
        # writes tests/test_notes_change_request.py, but the delta
        # was rejected before materialization, so that file does
        # NOT stand in the pre-delta tree. The candidate must still
        # be the delta's own write; the salvage refusal stands.
        (self.root / TEST_PATH).unlink()
        nodes = _delta()
        self.assertIsNone(
            self.judge.command_repair_delta(
                _brief(), nodes, repo_root=self.root
            )
        )
        record = self.judge.command_repair_grounding_rejection(
            _brief(), nodes, repo_root=self.root
        )
        self.assertIsNotNone(record)
        self.assertEqual(record["unresolved_target"], INVENTED_TARGET)
        self.assertEqual(record["candidate_target"], CANDIDATE_TARGET)
        self.assertEqual(record["candidate_path"], TEST_PATH)

    def test_ix_no_candidate_when_delta_write_parent_not_standing(self):
        # A delta write under a directory that does not stand in
        # the tree is not carried as a candidate, even though its
        # dotted form differs from the unresolved target: nothing
        # is invented beyond a write anchored in the standing tree.
        nodes = _delta(test_path="other/tests/test_change_request.py")
        record = self.judge.command_repair_grounding_rejection(
            _brief(), nodes, repo_root=self.root
        )
        self.assertIsNotNone(record)
        self.assertEqual(record["unresolved_target"], INVENTED_TARGET)
        self.assertEqual(record["candidate_target"], "")
        self.assertEqual(record["candidate_path"], "")


class TestRebriefRendering(unittest.TestCase):
    def test_v_grounding_feedback_renders_in_replan_prompt(self):
        feedback = (
            "command-repair salvage was refused by tree-grounding: "
            f"the kept command '{INVENTED_COMMAND}' targets "
            f"unittest module '{INVENTED_TARGET}', which does not "
            "resolve against the standing tree; the delta's own "
            f"test write {TEST_PATH} resolves against the standing "
            f"tree as unittest target '{CANDIDATE_TARGET}' -- "
            "target that module instead"
        )
        text = _format_brief_for_prompt(
            {
                "goal": {"objective": "build it"},
                "command_repair_grounding_feedback": feedback,
            }
        )
        self.assertIn("Command-grounding feedback (system)", text)
        self.assertIn(INVENTED_TARGET, text)
        self.assertIn(CANDIDATE_TARGET, text)
        self.assertNotIn(
            "Command-grounding feedback",
            _format_brief_for_prompt({"goal": {"objective": "x"}}),
        )


class _AuditCapture:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []

    def log(self, event: str, **fields) -> None:
        self.events.append((event, fields))


def _loop_runner(tmp: str, audit: _AuditCapture) -> LoopRunner:
    store = ExecutionPlanStateStore(db_path=Path(tmp) / "state.db")
    registry = ToolRegistry(strict=True)
    register_default_claws(registry)
    return LoopRunner(
        store,
        registry,
        run_store=RunStore(Path(tmp) / "runs"),
        memory_store=ExperimentStore(Path(tmp) / "memory.db"),
        audit_logger=audit,
    )


class TestLoopGroundingFeedback(unittest.TestCase):
    def _setup_run(self, tmp):
        audit = _AuditCapture()
        runner = _loop_runner(tmp, audit)
        tree = Path(tmp) / "tree"
        for path, text in (
            (SERVER_PATH, SERVER),
            (STORE_PATH, STORE),
            (TEST_PATH, TEST_V1),
        ):
            full = tree / path
            full.parent.mkdir(parents=True, exist_ok=True)
            full.write_text(text, encoding="utf-8")
        plan = ExecutionPlan(
            plan_id="plan-grounding-feedback",
            intent=TaskIntent(goal="grounding goal"),
            nodes=[_command_node("node-5", OLD_COMMAND)],
            metadata={"repo_root": str(tree)},
        )
        runner._store.save(plan)
        contract = GoalContract(
            objective="grounding goal",
            budget=RunBudget(max_replans=3),
        )
        return audit, runner, plan, contract

    def test_vi_refusal_audited_fed_back_and_rejection_still_stands(self):
        with tempfile.TemporaryDirectory() as tmp:
            audit, runner, plan, contract = self._setup_run(tmp)
            briefs: list[dict] = []

            def replan_fn(brief):
                briefs.append(dict(brief))
                return _delta()

            with patch.dict(
                os.environ,
                {"FREETALON_LOCALIZED_RECOVERY_ENABLED": "1"},
            ):
                result = runner.run_plan(
                    plan, contract, replan_fn=replan_fn
                )
            # The refusal still stands: no version was salvaged
            # from either grounded delta, and the run fails.
            self.assertEqual(result.plan_versions, 1)
            self.assertEqual(result.goal_verdict, "FAIL")
            grounding_events = [
                fields
                for event, fields in audit.events
                if event
                == "loop.replan.command_repair_grounding_rejected"
            ]
            # One audit event per refusal (initial delta + the
            # rebrief retry's identical delta), each carrying the
            # unresolved target and the kept command.
            self.assertEqual(len(grounding_events), 2)
            for fields in grounding_events:
                self.assertEqual(
                    fields["unresolved_target"], INVENTED_TARGET
                )
                self.assertEqual(
                    fields["kept_command"], INVENTED_COMMAND
                )
                self.assertEqual(
                    fields["candidate_target"], CANDIDATE_TARGET
                )
                self.assertEqual(
                    fields["candidate_path"], TEST_PATH
                )
            # The rebrief (second replan call) carried the refusal
            # and the tree-resolved candidate.
            self.assertEqual(len(briefs), 2)
            self.assertNotIn(
                "command_repair_grounding_feedback", briefs[0]
            )
            feedback = briefs[1][
                "command_repair_grounding_feedback"
            ]
            self.assertIn(INVENTED_TARGET, feedback)
            self.assertIn(INVENTED_COMMAND, feedback)
            self.assertIn(CANDIDATE_TARGET, feedback)
            self.assertIn(TEST_PATH, feedback)

    def test_vii_rebrief_retry_can_answer_with_a_valid_delta(self):
        with tempfile.TemporaryDirectory() as tmp:
            audit, runner, plan, contract = self._setup_run(tmp)
            calls = {"n": 0}

            def replan_fn(brief):
                calls["n"] += 1
                if calls["n"] == 1:
                    return _delta()
                return [
                    _scaffold(
                        "node-2", SERVER_PATH,
                        SERVER.replace("pass", "pass  # repaired"),
                        {"implements": ["C01"], "verifies": []},
                    ),
                    _command_node("node-5", "true"),
                ]

            with patch.dict(
                os.environ,
                {"FREETALON_LOCALIZED_RECOVERY_ENABLED": "1"},
            ):
                result = runner.run_plan(
                    plan, contract, replan_fn=replan_fn
                )
            self.assertEqual(calls["n"], 2)
            self.assertEqual(result.plan_versions, 2)
            self.assertEqual(result.goal_verdict, "PASS")
            grounding_events = [
                fields
                for event, fields in audit.events
                if event
                == "loop.replan.command_repair_grounding_rejected"
            ]
            self.assertEqual(len(grounding_events), 1)
            self.assertEqual(
                grounding_events[0]["unresolved_target"],
                INVENTED_TARGET,
            )


if __name__ == "__main__":
    unittest.main()
