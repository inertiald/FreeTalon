"""Tracker #184 P3: run-scoped non-resetting stagnation budget.

Named shape: the fc338e1 Task B batch (terminal 0/6 completions,
102/102 checks). Runs 1,2,3,4,6 died on a repair-loop oscillation
between rejection A = (clause_coverage, verify_command) and
rejection B = (verify_command), loops 1,920-2,711s per run. The
period-2 detector (#160 F4) already existed -- but its
signature_history was local to one _call_llm_with_repair
invocation, and the loop's re-brief path re-invokes the re-planner
with fresh per-call state, so an A/B cycle split across
invocations never accumulated A/B/A/B in any single call.

P3 makes the history run-scoped: one RunStagnationBudget per run
(opened by LoopRunner.run_plan), shared by every planning call in
the run, never reset by a re-brief or a fresh invocation. The
fill tracker likewise is no longer re-minted on a strategy switch.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from unittest import mock

from freetalon.orchestrator import planner as planner_module
from freetalon.orchestrator.intake import LLMSettings
from freetalon.orchestrator.models import PlanStatus, TaskIntent
from freetalon.orchestrator.stagnation import (
    RunStagnationBudget,
    current_run_budget,
    run_stagnation_scope,
)

SETTINGS = LLMSettings(
    backend="mock", base_url="http://localhost:11434", model="test"
)

# The fc338e1 oscillation pair, as rejection signatures.
SIG_A = frozenset(
    {
        ("clause_coverage", None, "clause:C04:verifies"),
        ("verify_command", "step_1", "verify-payload"),
    }
)
SIG_B = frozenset({("verify_command", "step_1", "verify-payload")})

GLUED_A = "python3-munittestdiscover-s/tests_alpha"
GLUED_B = "python3-munittestdiscover-s/tests_beta"


def _bash_dag(command, node_id="step_5"):
    return json.dumps(
        {
            "nodes": [
                {
                    "id": node_id,
                    "objective": f"Step {node_id}",
                    "depends_on": [],
                    "assigned_claw": "bash",
                    "inputs": {"command": command},
                    "outputs": [],
                    "acceptance": ["The step's effect holds."],
                    "criteria": [{"type": "exit_code", "equals": 0}],
                    "error": None,
                }
            ],
            "metadata": {},
        }
    )


class _PlanDriver:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls: list[str] = []

    def __call__(self, system_prompt, user_prompt, settings=None):
        self.calls.append(user_prompt)
        if len(self.responses) > 1:
            return self.responses.pop(0)
        return self.responses[0]


class TestRunBudgetScope(unittest.TestCase):
    def test_budget_history_is_shared_and_never_reset_in_scope(self):
        budget = RunStagnationBudget()
        with run_stagnation_scope(budget) as active:
            self.assertIs(active, budget)
            self.assertIs(current_run_budget(), budget)
            budget.observe_signature(SIG_A)
            budget.observe_signature(SIG_B)
            # A nested scope (a re-brief / resumed segment) reuses
            # the same budget instead of minting a fresh one.
            with run_stagnation_scope() as nested:
                self.assertIs(nested, budget)
            self.assertEqual(budget.signature_history, [SIG_A, SIG_B])
        self.assertIsNone(current_run_budget())
        self.assertEqual(budget.signature_history, [SIG_A, SIG_B])

    def test_fc338e1_pair_detected_when_split_across_calls(self):
        # Call 1 contributes A, B; call 2 contributes A, B. No
        # single call holds four signatures, yet the run-scoped
        # history is A/B/A/B and the #160 detector fires on it.
        budget = RunStagnationBudget()
        for sig in (SIG_A, SIG_B):
            budget.observe_signature(sig)
        self.assertIsNone(
            planner_module._signature_oscillation(budget.signature_history)
        )
        for sig in (SIG_A, SIG_B):
            budget.observe_signature(sig)
        self.assertEqual(
            planner_module._signature_oscillation(budget.signature_history),
            (SIG_A, SIG_B),
        )


class TestCrossCallOscillation(unittest.TestCase):
    def setUp(self):
        self.addCleanup(
            planner_module.drain_pending_planner_attempts,
            lambda record: None,
        )
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self._repo_root = tmp.name

    def _intent(self):
        return TaskIntent(
            goal="Run the pairing smoke check", project_type="general"
        )

    def test_abab_split_across_two_calls_escalates(self):
        driver = _PlanDriver(
            [
                _bash_dag(GLUED_A),
                _bash_dag(GLUED_B),
                _bash_dag(GLUED_A),
                _bash_dag(GLUED_B),
                _bash_dag("true"),
            ]
        )
        with mock.patch.object(planner_module, "call_llm", driver):
            with run_stagnation_scope():
                first = planner_module.plan_task_intent(
                    self._intent(), settings=SETTINGS, max_repairs=1,
                    repo_root=self._repo_root,
                )
                second = planner_module.plan_task_intent(
                    self._intent(), settings=SETTINGS, max_repairs=1,
                    repo_root=self._repo_root,
                )
        # First call: A, B counted, ordinary budget exhaustion.
        self.assertEqual(first.status, PlanStatus.FAILED)
        self.assertNotIn(
            "oscillating", first.metadata["planning_failure"]["error"]
        )
        # Second call: the shared history completes A/B/A/B and
        # the oscillation escalation fires instead of a 5th call.
        self.assertEqual(len(driver.calls), 4)
        self.assertEqual(second.status, PlanStatus.FAILED)
        stamp = second.metadata["planning_failure"]
        self.assertEqual(stamp["error_type"], "StuckRepairError")
        self.assertIn("oscillating", stamp["error"])

    def test_abab_split_without_scope_does_not_escalate(self):
        # Control: the pre-P3 shape. Without a run scope each call
        # re-mints its history, so the same four attempts never
        # trip the detector.
        driver = _PlanDriver(
            [
                _bash_dag(GLUED_A),
                _bash_dag(GLUED_B),
                _bash_dag(GLUED_A),
                _bash_dag(GLUED_B),
            ]
        )
        with mock.patch.object(planner_module, "call_llm", driver):
            first = planner_module.plan_task_intent(
                self._intent(), settings=SETTINGS, max_repairs=1,
                repo_root=self._repo_root,
            )
            second = planner_module.plan_task_intent(
                self._intent(), settings=SETTINGS, max_repairs=1,
                repo_root=self._repo_root,
            )
        self.assertEqual(len(driver.calls), 4)
        for plan in (first, second):
            self.assertNotIn(
                "oscillating", plan.metadata["planning_failure"]["error"]
            )


if __name__ == "__main__":
    unittest.main()
