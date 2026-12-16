"""QUEUE #178 slice 2: re-planner repetition degeneration is terminal.

Fixtures are shaped from the actual degenerate records read in the
discovery (planner_attempts.jsonl, 2026-12-16 batches):

- a7ba05c run 1, replan_skeleton attempt 2 (69,159 chars, 99%
  shingles, worst x1023): the hypothesis prose loops
  "and for notes that carry tags and for notes that do not carry
  tags ..." inside the first node and the JSON never closes;
- 61a2f1e run 7, replan_skeleton attempt 1 (35,192 chars, 99%,
  worst x377): the prose loops the clause-id enumeration
  "C01-1-tags-on-notes, C02-2-filtered-listing, C03-3-bulk-create,
  C04-4-what-does-not-change, ...";
- accepted re-plan skeletons in the same runs measure median
  4,426 chars / max 13,028 — the fixtures below are degenerate at
  the records' own scale, the VALID control at the healthy scale.

The slice's rule, at both layers that used to reset it:

- planner: a response_repetitive rejection in the replan_skeleton
  phase escalates on the FIRST occurrence (no compact retry);
  the plan_skeleton phase keeps its existing rule (one compact
  retry, escalation on the second degenerate reply);
- loop: _replan_with_rebrief does not re-brief a repetition
  failure — it returns the escalation immediately, spending no
  further judge re-plan unit on an identical re-ask.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from freetalon.orchestrator import planner as planner_module
from freetalon.orchestrator.intake import LLMResponseError, LLMSettings
from freetalon.orchestrator.judge import Judge  # noqa: F401  (parity import)
from freetalon.orchestrator.loop import LoopRunner, _replan_repetition_failure
from freetalon.orchestrator.models import (
    ExecutionPlan,
    GoalContract,
    PlanNode,
    RunBudget,
    TaskIntent,
)
from freetalon.orchestrator.planner import _response_repetition_detail
from freetalon.orchestrator.run_store import RunStore
from freetalon.orchestrator.state_store import ExecutionPlanStateStore
from freetalon.orchestrator.tool_registry import ToolRegistry, register_default_claws

SETTINGS = LLMSettings(
    backend="ollama", base_url="http://localhost:11434", model="test"
)

_HEAD = (
    '{"nodes": [{"id": "step_1", "objective": "Add tags, filtered '
    'listing, and bulk create to store.py", "hypothesis": "Scoped '
    'edits implement the change request in the existing store '
    'module without rewriting it, '
)

# a7ba05c run 1 attempt 2's loop, verbatim phrase.
DEGENERATE_TAGS = _HEAD + (
    "and for notes that carry tags and for notes that do not "
    "carry tags " * 700
)

# 61a2f1e run 7 attempt 1's loop, verbatim clause enumeration.
DEGENERATE_CLAUSES = _HEAD + (
    "C01-1-tags-on-notes, C02-2-filtered-listing, "
    "C03-3-bulk-create, C04-4-what-does-not-change, " * 350
)

VALID = json.dumps(
    {
        "nodes": [
            {
                "id": "step_1",
                "objective": "Check the tree state",
                "depends_on": [],
                "assigned_claw": "bash",
                "inputs": {"command": "true"},
                "outputs": [],
                "acceptance": ["The step's effect holds."],
                "criteria": [{"type": "exit_code", "equals": 0}],
                "error": None,
            }
        ],
        "metadata": {},
    }
)

REPETITION_ERROR_TEXT = (
    "Planner response was not valid JSON \u2014 the output degenerated "
    "into repetition: 99% of the response's 240-char shingles repeat "
    "at least 3 times (the worst shingle repeats 39 times), at "
    "84739 characters. The generation looped instead of stating "
    "the plan (response_repetitive)"
)


class DegenerateFixtureTests(unittest.TestCase):
    def test_tag_phrase_fixture_is_flagged(self) -> None:
        self.assertGreater(len(DEGENERATE_TAGS), 40_000)
        detail = _response_repetition_detail(DEGENERATE_TAGS)
        self.assertIsNotNone(detail)
        self.assertIn("shingles repeat", detail)

    def test_clause_enumeration_fixture_is_flagged(self) -> None:
        self.assertGreater(len(DEGENERATE_CLAUSES), 30_000)
        detail = _response_repetition_detail(DEGENERATE_CLAUSES)
        self.assertIsNotNone(detail)
        self.assertIn("shingles repeat", detail)

    def test_healthy_control_is_not_flagged(self) -> None:
        self.assertIsNone(_response_repetition_detail(VALID))


class _RepairLoopCase(unittest.TestCase):
    def setUp(self) -> None:
        planner_module.drain_pending_planner_attempts(lambda record: None)
        self.addCleanup(
            planner_module.drain_pending_planner_attempts,
            lambda record: None,
        )

    def _calls(self, responses, phase):
        calls: list[tuple[str, str]] = []

        def fake_call_llm(system_prompt, user_prompt, settings=None):
            calls.append((system_prompt, user_prompt))
            index = min(len(calls) - 1, len(responses) - 1)
            return responses[index]

        with mock.patch.object(planner_module, "call_llm", fake_call_llm):
            with planner_module.planner_attempt_sink(lambda record: None):
                try:
                    result = planner_module._call_llm_with_repair(
                        "system",
                        "user",
                        SETTINGS,
                        skeleton=True,
                        attempt_phase=phase,
                        max_repairs=4,
                    )
                    return calls, result, None
                except LLMResponseError as exc:
                    return calls, None, exc


class ReplanDegenerationTerminalTests(_RepairLoopCase):
    def test_first_repetitive_replan_reply_escalates_without_retry(self) -> None:
        calls, result, exc = self._calls(
            [DEGENERATE_TAGS, VALID], "replan_skeleton"
        )
        self.assertIsNone(result)
        self.assertIsNotNone(exc)
        self.assertEqual(len(calls), 1)
        self.assertIn("degenerated into repetition", str(exc))

    def test_clause_loop_fixture_also_terminal_on_first(self) -> None:
        calls, result, exc = self._calls(
            [DEGENERATE_CLAUSES, VALID], "replan_skeleton"
        )
        self.assertIsNone(result)
        self.assertIsNotNone(exc)
        self.assertEqual(len(calls), 1)

    def test_plan_skeleton_keeps_its_compact_retry(self) -> None:
        # Control: the initial planner's existing rule is unchanged —
        # one compact retry after a degenerate reply, then recovery.
        calls, result, exc = self._calls(
            [DEGENERATE_TAGS, VALID], "plan_skeleton"
        )
        self.assertIsNone(exc)
        self.assertIsNotNone(result)
        self.assertEqual(len(calls), 2)
        self.assertIn("REPETITION \u2014 READ THIS FIRST", calls[1][1])


class RebriefRepetitionTests(unittest.TestCase):
    def test_helper_matches_the_detector_text(self) -> None:
        self.assertTrue(
            _replan_repetition_failure(RuntimeError(REPETITION_ERROR_TEXT))
        )
        self.assertFalse(
            _replan_repetition_failure(
                RuntimeError("rejected: verify_command")
            )
        )

    def test_repetition_failure_is_not_rebriefed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = ExecutionPlanStateStore(db_path=Path(tmp) / "state.db")
            registry = ToolRegistry(strict=True)
            register_default_claws(registry)
            runner = LoopRunner(
                store, registry, run_store=RunStore(Path(tmp) / "runs")
            )
            node = PlanNode(
                id="node-1",
                objective="exit zero",
                assigned_claw="bash",
                inputs={"command": "exit 1"},
                criteria=[{"type": "exit_code", "equals": 0}],
                hypothesis="the command exits zero",
            )
            plan = ExecutionPlan(
                plan_id="plan-repetition-terminal",
                intent=TaskIntent(goal="test"),
                nodes=[node],
            )
            store.save(plan)
            calls = {"n": 0}

            def degenerate_replanner(brief):
                calls["n"] += 1
                raise RuntimeError(REPETITION_ERROR_TEXT)

            contract = GoalContract(
                objective="repetition terminal demo",
                budget=RunBudget(max_replans=3),
            )
            result = runner.run_plan(
                plan, contract, replan_fn=degenerate_replanner
            )
            # Pre-slice shape was 3 calls (initial + re-briefs while
            # budget remained); the degeneration now concludes on 1.
            self.assertEqual(calls["n"], 1)
            self.assertEqual(result.goal_verdict, "FAIL")
            self.assertIsNotNone(result.escalation)
            self.assertIn("re-planner failed", result.escalation)
            self.assertIn("degenerated into repetition", result.escalation)
            self.assertEqual(result.plan_versions, 1)


if __name__ == "__main__":
    unittest.main()
