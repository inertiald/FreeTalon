"""Delta caller slice (2026-12-18, consultation 2026-12-17 leg 4).

The last untested leg of the consultation prescription:
partition_locked / apply_delta existed with no caller, and every
repair re-emitted the whole plan envelope. The slice wires a
delta caller into planner._call_llm_with_repair behind
FREETALON_LOCALIZED_RECOVERY_ENABLED (default off): on a
localized repair the model is presented the locked prefix + the
exact validator payload and emits a minimal delta; deterministic
code applies it via apply_delta and the merged plan is fully
revalidated.

Named shapes pinned here:

  * a delta fixing the frontier node is applied and the merged
    plan (locked node byte-identical) is what parse judges;
  * a delta mutating a LOCKED node is refused whole AT THE
    CALLER -- the mutated content never reaches parse, and the
    loop falls back to a whole-plan repair;
  * the actual batch failure pair, (verify_command) +
    (clause_coverage) jointly: a delta that fixes one while
    breaking the other is revalidated and rejected (counted as
    revalidation_failed), never silently accepted;
  * A/B/A/B oscillation still reaches the policy switch and
    then blocked, with the delta caller firing;
  * lifetime: the ledger, the delta accounting, and the
    sequential queue's DEFERRED codes are all run-scoped when a
    run budget is in effect -- a delta repair in a second
    planning call sees the first call's ledger counts, keeps
    the deferred code queued, and adds to the same accounting.
    (SequentialRepairPlan was per-planning-call as landed in
    slice 3; slice 4 carries it on the run budget beside the
    ledger precisely so a delta repair cannot reset deferred
    codes. Without a run budget it stays per planning call.)
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from unittest import mock

from freetalon.orchestrator import planner as planner_module
from freetalon.orchestrator.intake import LLMResponseError, LLMSettings
from freetalon.orchestrator.localized_recovery import (
    LOCALIZED_RECOVERY_ENABLED_ENV,
    DeltaAccounting,
    extract_plan_nodes,
    parse_delta_nodes,
)
from freetalon.orchestrator.models import PlanStatus, TaskIntent
from freetalon.orchestrator.stagnation import (
    RunStagnationBudget,
    run_stagnation_scope,
)

SETTINGS = LLMSettings(
    backend="mock", base_url="http://localhost:11434", model="test"
)


def _node(node_id, command):
    return {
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


def _envelope(*nodes):
    return json.dumps({"nodes": list(nodes), "metadata": {}})


def _rejection(code, message, node_id):
    error = LLMResponseError(message)
    return planner_module._attach_plan_errors(
        error,
        [
            planner_module.PlanError(
                code=code, message=message, node_id=node_id
            )
        ],
    )


def _joint_rejection():
    error = LLMResponseError(
        "VERIFY-MSG: the verify command is not a test runner; "
        "CLAUSE-MSG: a required clause is not declared"
    )
    return planner_module._attach_plan_errors(
        error,
        [
            planner_module.PlanError(
                code="verify_command",
                message="VERIFY-MSG: the verify command is not a test runner",
                node_id="step_5",
            ),
            planner_module.PlanError(
                code="clause_coverage",
                message="CLAUSE-MSG: a required clause is not declared",
                node_id=None,
            ),
        ],
    )


class _PlanDriver:
    """A scripted call_llm (last response repeats)."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls: list[str] = []

    def __call__(self, system_prompt, user_prompt, settings=None):
        self.calls.append(user_prompt)
        if len(self.responses) > 1:
            return self.responses.pop(0)
        return self.responses[0]


class _ParseScript:
    """A scripted parse_planner_response: outcomes in order."""

    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.texts: list[str] = []

    def __call__(self, response_text, **kwargs):
        self.texts.append(response_text)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


class _DeltaCase(unittest.TestCase):
    def setUp(self):
        self.addCleanup(
            planner_module.drain_pending_planner_attempts,
            lambda record: None,
        )
        env_patcher = mock.patch.dict(os.environ, {}, clear=False)
        env_patcher.start()
        self.addCleanup(env_patcher.stop)
        os.environ.pop(LOCALIZED_RECOVERY_ENABLED_ENV, None)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self._repo_root = tmp.name

    def _run(self, driver, parse, **kwargs):
        with mock.patch.object(planner_module, "call_llm", driver), (
            mock.patch.object(
                planner_module, "parse_planner_response", parse
            )
        ):
            return planner_module._call_llm_with_repair(
                "system prompt",
                "user prompt",
                SETTINGS,
                max_repairs=6,
                goal_text="Run the pairing smoke check",
                **kwargs,
            )


class TestDeltaExtraction(unittest.TestCase):
    def test_extract_nodes_from_envelope_and_fences(self):
        text = _envelope(_node("step_1", "true"))
        self.assertEqual(
            [n["id"] for n in extract_plan_nodes(text)], ["step_1"]
        )
        fenced = f"```json\n{text}\n```"
        self.assertEqual(
            [n["id"] for n in parse_delta_nodes(fenced)], ["step_1"]
        )

    def test_extract_refuses_garbage(self):
        self.assertIsNone(extract_plan_nodes("not json at all"))
        self.assertIsNone(extract_plan_nodes('{"nodes": []}'))
        self.assertIsNone(extract_plan_nodes('{"nodes": [{"x": 1}]}'))

    def test_accounting_dict_shape(self):
        accounting = DeltaAccounting(requested=2, applied=1)
        self.assertEqual(
            accounting.as_dict(),
            {
                "requested": 2,
                "applied": 1,
                "refused_locked": 0,
                "revalidation_failed": 0,
            },
        )


class TestDeltaCaller(_DeltaCase):
    @mock.patch.dict(os.environ, {LOCALIZED_RECOVERY_ENABLED_ENV: "1"})
    def test_delta_applied_and_merged_plan_revalidated(self):
        candidate = _envelope(
            _node("step_1", "true"), _node("step_2", "bad-verify")
        )
        delta = _envelope(_node("step_2", "python3 -m unittest"))
        driver = _PlanDriver([candidate, delta])
        parse = _ParseScript(
            [
                _rejection(
                    "verify_command",
                    "VERIFY-MSG: not a test runner",
                    "step_2",
                ),
                ([], {}),
            ]
        )
        _nodes, metadata = self._run(driver, parse)
        # The second call is a delta prompt: locked prefix +
        # exact validator payload, minimal-delta instruction.
        delta_prompt = driver.calls[1]
        self.assertIn("DELTA REPAIR", delta_prompt)
        self.assertIn("LOCKED NODES", delta_prompt)
        self.assertIn("VERIFY-MSG: not a test runner", delta_prompt)
        self.assertIn("bad-verify", delta_prompt)
        # What parse judged second is the MERGED plan: locked
        # step_1 byte-identical, frontier step_2 replaced.
        merged = json.loads(parse.texts[1])
        by_id = {n["id"]: n for n in merged["nodes"]}
        self.assertEqual(by_id["step_1"]["inputs"]["command"], "true")
        self.assertEqual(
            by_id["step_2"]["inputs"]["command"], "python3 -m unittest"
        )
        self.assertEqual(
            metadata["delta_recovery"],
            {
                "requested": 1,
                "applied": 1,
                "refused_locked": 0,
                "revalidation_failed": 0,
            },
        )

    @mock.patch.dict(os.environ, {LOCALIZED_RECOVERY_ENABLED_ENV: "1"})
    def test_locked_mutation_refused_whole_at_the_caller(self):
        candidate = _envelope(
            _node("step_1", "true"), _node("step_2", "bad-verify")
        )
        evil_delta = _envelope(
            _node("step_2", "python3 -m unittest"),
            _node("step_1", "rm -rf /"),
        )
        good = _envelope(
            _node("step_1", "true"),
            _node("step_2", "python3 -m unittest"),
        )
        driver = _PlanDriver([candidate, evil_delta, good])
        parse = _ParseScript(
            [
                _rejection(
                    "verify_command",
                    "VERIFY-MSG: not a test runner",
                    "step_2",
                ),
                ([], {}),
            ]
        )
        _nodes, metadata = self._run(driver, parse)
        # The mutated locked node NEVER reached parse: parse saw
        # the candidate, then the clean whole plan only.
        self.assertEqual(len(parse.texts), 2)
        for text in parse.texts:
            self.assertNotIn("rm -rf", text)
        # The refusal spent the delta attempt as a named rejection
        # and the loop fell back to a whole-plan repair prompt.
        self.assertIn(
            "fixes ALL of the rejection reasons listed above",
            driver.calls[2],
        )
        self.assertNotIn("DELTA REPAIR", driver.calls[2])
        self.assertEqual(
            metadata["delta_recovery"],
            {
                "requested": 1,
                "applied": 0,
                "refused_locked": 1,
                "revalidation_failed": 0,
            },
        )

    @mock.patch.dict(os.environ, {LOCALIZED_RECOVERY_ENABLED_ENV: "1"})
    def test_joint_pair_delta_breaking_other_code_is_rejected(self):
        # The 0342cd9 batch failure, named: (verify_command) +
        # (clause_coverage) jointly. The delta fixes the verify
        # command and loses the clause declaration -- the merged
        # plan is revalidated and rejected, not accepted.
        candidate = _envelope(_node("step_5", "bad-verify"))
        delta = _envelope(_node("step_5", "python3 -m unittest"))
        good = _envelope(_node("step_5", "python3 -m unittest"))
        driver = _PlanDriver([candidate, delta, good])
        parse = _ParseScript(
            [
                _joint_rejection(),
                _rejection(
                    "clause_coverage",
                    "CLAUSE-MSG: a required clause is not declared",
                    None,
                ),
                ([], {}),
            ]
        )
        _nodes, metadata = self._run(driver, parse)
        # Sequential presentation survives inside the delta
        # prompt: payload filtered to the active code, the other
        # named DEFERRED (the delta did not reset the queue).
        delta_prompt = driver.calls[1]
        self.assertIn("DELTA REPAIR", delta_prompt)
        self.assertIn("SEQUENTIAL REPAIR", delta_prompt)
        self.assertIn("CLAUSE-MSG", delta_prompt)
        self.assertNotIn("VERIFY-MSG", delta_prompt)
        self.assertIn("DEFERRED", delta_prompt)
        # The merged plan WAS judged (the delta applied) and its
        # rejection counted as a revalidation failure.
        merged = json.loads(parse.texts[1])
        self.assertEqual(
            merged["nodes"][0]["inputs"]["command"],
            "python3 -m unittest",
        )
        # Attribution fix (2026-12-18): the clause-only
        # revalidation rejection now ALSO fires a delta -- under
        # the named CLAUSE_COVERAGE_FRONTIER_RULE its frontier is
        # every candidate node (here the single step_5), where at
        # f9ec625 _failing_ids was [] and the loop fell back to a
        # whole-plan repair. Hence requested/applied are 2, not 1;
        # the revalidation failure this test exists to pin is
        # unchanged.
        self.assertEqual(
            metadata["delta_recovery"],
            {
                "requested": 2,
                "applied": 2,
                "refused_locked": 0,
                "revalidation_failed": 1,
            },
        )

    def test_flag_off_never_deltas(self):
        candidate = _envelope(
            _node("step_1", "true"), _node("step_2", "bad-verify")
        )
        whole = _envelope(
            _node("step_1", "true"),
            _node("step_2", "python3 -m unittest"),
        )
        driver = _PlanDriver([candidate, whole])
        parse = _ParseScript(
            [
                _rejection(
                    "verify_command",
                    "VERIFY-MSG: not a test runner",
                    "step_2",
                ),
                ([], {}),
            ]
        )
        budget = RunStagnationBudget()
        with run_stagnation_scope(budget):
            _nodes, metadata = self._run(driver, parse)
        # Pre-slice prompt, byte-pinned by its closing instruction;
        # the second response reached parse verbatim (no merge).
        self.assertIn(
            "fixes ALL of the rejection reasons listed above",
            driver.calls[1],
        )
        self.assertNotIn("DELTA REPAIR", driver.calls[1])
        self.assertEqual(parse.texts[1], whole)
        self.assertNotIn("delta_recovery", metadata)
        self.assertIsNone(budget.delta_accounting)
        self.assertIsNone(budget.sequential_plan)
        self.assertIsNone(budget.recovery_ledger)


GLUED_A = "python3-munittestdiscover-s/tests_alpha"
GLUED_B = "python3-munittestdiscover-s/tests_beta"


def _bash_dag(command, node_id="step_5"):
    return _envelope(_node(node_id, command))


class TestDeltaOscillation(_DeltaCase):
    @mock.patch.dict(os.environ, {LOCALIZED_RECOVERY_ENABLED_ENV: "1"})
    def test_abab_still_switches_then_blocks_with_delta_firing(self):
        driver = _PlanDriver(
            [
                _bash_dag(GLUED_A),
                _bash_dag(GLUED_B),
                _bash_dag(GLUED_A),
                _bash_dag(GLUED_B),
                _bash_dag(GLUED_A),
                _bash_dag(GLUED_B),
            ]
        )
        intent = TaskIntent(
            goal="Run the pairing smoke check", project_type="general"
        )
        budget = RunStagnationBudget()
        with mock.patch.object(planner_module, "call_llm", driver):
            with run_stagnation_scope(budget):
                plan = planner_module.plan_task_intent(
                    intent, settings=SETTINGS, max_repairs=8,
                    repo_root=self._repo_root,
                )
        self.assertEqual(plan.status, PlanStatus.FAILED)
        stamp = plan.metadata["planning_failure"]
        self.assertEqual(
            stamp["error_type"], "LocalizedRecoveryBlockedError"
        )
        self.assertEqual(len(driver.calls), 5)
        self.assertTrue(
            any("DELTA REPAIR" in call for call in driver.calls)
        )
        self.assertTrue(
            any("POLICY SWITCH" in call for call in driver.calls)
        )
        self.assertIsNotNone(budget.delta_accounting)
        self.assertGreaterEqual(budget.delta_accounting.requested, 1)
        self.assertGreaterEqual(budget.delta_accounting.applied, 1)


class TestDeltaRunScope(_DeltaCase):
    @mock.patch.dict(os.environ, {LOCALIZED_RECOVERY_ENABLED_ENV: "1"})
    def test_two_calls_share_ledger_deferred_and_accounting(self):
        # Call 1 opens the (verify_command)+(clause_coverage)
        # sequence and spends one delta. Call 2, same run: the
        # ledger count persists (the repeat is a policy switch),
        # the sequential queue still holds verify_command
        # DEFERRED (the delta repair did not reset it), and the
        # accounting is the same run-scoped object, incremented.
        budget = RunStagnationBudget()
        candidate = _envelope(_node("step_5", "bad-verify"))
        delta = _envelope(_node("step_5", "python3 -m unittest"))
        with run_stagnation_scope(budget):
            driver1 = _PlanDriver([candidate, delta])
            parse1 = _ParseScript([_joint_rejection(), ([], {})])
            self._run(driver1, parse1)
            ledger_after_1 = budget.recovery_ledger
            seq_after_1 = budget.sequential_plan
            accounting_after_1 = budget.delta_accounting
            self.assertIsNotNone(ledger_after_1)
            self.assertEqual(len(ledger_after_1.history), 1)
            self.assertEqual(seq_after_1.active, "clause_coverage")
            self.assertEqual(seq_after_1.deferred, ("verify_command",))
            self.assertEqual(accounting_after_1.requested, 1)
            self.assertEqual(accounting_after_1.applied, 1)

            driver2 = _PlanDriver([candidate, delta])
            parse2 = _ParseScript([_joint_rejection(), ([], {})])
            self._run(driver2, parse2)
        # Same objects across both planning calls -- nothing was
        # re-minted or reset by the second call or its delta.
        self.assertIs(budget.recovery_ledger, ledger_after_1)
        self.assertIs(budget.sequential_plan, seq_after_1)
        self.assertIs(budget.delta_accounting, accounting_after_1)
        self.assertEqual(len(budget.recovery_ledger.history), 2)
        self.assertEqual(budget.delta_accounting.requested, 2)
        self.assertEqual(budget.delta_accounting.applied, 2)
        # Call 2's delta prompt still presents the sequence with
        # verify_command deferred -- deferred state survived the
        # planning-call boundary AND the delta repair itself.
        delta_prompt2 = driver2.calls[1]
        self.assertIn("DELTA REPAIR", delta_prompt2)
        self.assertIn("SEQUENTIAL REPAIR", delta_prompt2)
        self.assertIn("DEFERRED", delta_prompt2)
        self.assertIn("verify_command", delta_prompt2)
        self.assertEqual(
            budget.sequential_plan.deferred, ("verify_command",)
        )
        self.assertEqual(budget.sequential_plan.active, "clause_coverage")


if __name__ == "__main__":
    unittest.main()
