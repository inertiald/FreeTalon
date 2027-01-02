"""Attribution fix (2026-12-18): the delta caller never fired at f9ec625.

Diagnosis (stewbert/tracking/l1-delta-diagnosis-2026-12-18.md):
planner._node_id_from_message requires messages prefixed
"Planner node '<id>'", while verify_command errors start
"node '<id>'" and clause_coverage messages name no node at all --
so _failing_ids was [] for all 19 replan attempts in the delta
pricing batch and the delta caller was unreachable. Also
DeltaAccounting persisted only on the accepted path, so a fully
rejected episode left no counters.

Pinned here:
  * verify_command records carry node_id FROM THE VALIDATOR when
    the localized-recovery flag is on; flag off, the historical
    record shape is unchanged (test-pinned byte-identical
    attribution);
  * per-node clause_coverage records attribute to the node their
    message names (flag on only);
  * plan-level clause_coverage records take the named frontier
    rule CLAUSE_COVERAGE_FRONTIER_RULE == "all_candidate_nodes"
    at the delta caller -- every candidate node is frontier, none
    is locked against an uncovered clause;
  * the delta caller FIRES on the batch's real message shapes
    (verify string form with node_id=None; clause-only coverage
    form), where it previously could not;
  * DeltaAccounting persists on terminal/blocked paths as the
    exception's ``delta_recovery`` attribute, not only in accepted
    plan metadata.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from freetalon.orchestrator import planner as planner_module
from freetalon.orchestrator.intake import LLMResponseError, LLMSettings
from freetalon.orchestrator.localized_recovery import (
    CLAUSE_COVERAGE_FRONTIER_RULE,
    LOCALIZED_RECOVERY_ENABLED_ENV,
    DeltaAccounting,
    attach_delta_accounting,
    delta_failing_node_ids,
    validator_node_id_from_message,
)
from freetalon.orchestrator.models import PlanNode

SETTINGS = LLMSettings(
    backend="mock", base_url="http://localhost:11434", model="test"
)
CLAUSES = [{"id": "C01-x", "heading": "X"}]
VERIFY_MSG = (
    "node 'step_5' verify command invokes pytest "
    "('./.venv/bin/python -m pytest tests/') -- the worktree's "
    "established test runner is ./.venv/bin/python -m unittest"
)
CLAUSE_MSG = (
    "open contract clause C04-4-what-does-not-change "
    "(What does not change) is not implemented by any node in "
    "this re-plan"
)


def _bash(node_id, command, clauses):
    return PlanNode(
        id=node_id, objective="verify", assigned_claw="bash",
        inputs={"command": command, "clauses": clauses},
        criteria=[{"type": "exit_code", "equals": 0}],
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
        [planner_module.PlanError(code=code, message=message, node_id=node_id)],
    )


class _FlagCase(unittest.TestCase):
    def setUp(self):
        env_patcher = mock.patch.dict(os.environ, {}, clear=False)
        env_patcher.start()
        self.addCleanup(env_patcher.stop)
        os.environ.pop(LOCALIZED_RECOVERY_ENABLED_ENV, None)


class TestValidatorNodeIdFromMessage(unittest.TestCase):
    def test_both_prefix_forms(self):
        self.assertEqual(
            validator_node_id_from_message("Planner node 'step_1' is bad"),
            "step_1",
        )
        self.assertEqual(
            validator_node_id_from_message(VERIFY_MSG), "step_5"
        )
        self.assertEqual(
            validator_node_id_from_message("node 'step_2': inputs.clauses bad"),
            "step_2",
        )

    def test_no_node_named(self):
        self.assertIsNone(validator_node_id_from_message(CLAUSE_MSG))
        self.assertIsNone(validator_node_id_from_message(""))
        # The historical extractor is unchanged (flag-off pin).
        self.assertIsNone(planner_module._node_id_from_message(VERIFY_MSG))
        self.assertEqual(
            planner_module._node_id_from_message("Planner node 'step_1' x"),
            "step_1",
        )


class TestVerifyRecordsCarryNodeId(_FlagCase):
    def test_records_carry_validator_node(self):
        node = _bash(
            "step_5", "./.venv/bin/python -m pytest tests/",
            {"implements": [], "verifies": ["C01-x"]},
        )
        records = planner_module._delta_verify_command_error_records([node])
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].code, "verify_command")
        self.assertEqual(records[0].node_id, "step_5")
        # String view is byte-identical to the records' messages.
        self.assertEqual(
            planner_module._delta_verify_command_errors([node]),
            [records[0].message],
        )

    def test_collector_flag_gating(self):
        node = _bash(
            "step_5", "./.venv/bin/python -m pytest tests/",
            {"implements": [], "verifies": ["C01-x"]},
        )
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(
                os.environ, {LOCALIZED_RECOVERY_ENABLED_ENV: "1"}
            ):
                records_on, _ = planner_module._collect_plan_error_records(
                    [node], Path(tmp), clauses=CLAUSES, clause_mode="delta",
                    clause_required=[],
                )
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop(LOCALIZED_RECOVERY_ENABLED_ENV, None)
                records_off, _ = planner_module._collect_plan_error_records(
                    [node], Path(tmp), clauses=CLAUSES, clause_mode="delta",
                    clause_required=[],
                )
        verify_on = [r for r in records_on if r.code == "verify_command"]
        verify_off = [r for r in records_off if r.code == "verify_command"]
        self.assertEqual([r.node_id for r in verify_on], ["step_5"])
        # Flag off: historical shape, node_id None, messages equal.
        self.assertEqual([r.node_id for r in verify_off], [None])
        self.assertEqual(
            [r.message for r in verify_on], [r.message for r in verify_off]
        )


class TestClauseAttribution(_FlagCase):
    def test_per_node_clause_message_attributes(self):
        records = planner_module._error_records_with_validator_attribution(
            "clause_coverage",
            [
                "node 'step_2' declares no contract-clause mapping",
                CLAUSE_MSG,
            ],
        )
        self.assertEqual(records[0].node_id, "step_2")
        # Plan-level coverage record: no node guessed at record time.
        self.assertIsNone(records[1].node_id)

    def test_frontier_rule_is_named(self):
        self.assertEqual(CLAUSE_COVERAGE_FRONTIER_RULE, "all_candidate_nodes")


class TestDeltaFailingNodeIds(unittest.TestCase):
    def _candidate(self):
        return [_node("step_1", "true"), _node("step_5", "bad")]

    def test_verify_record_with_carried_id(self):
        records = [planner_module.PlanError(
            code="verify_command", message=VERIFY_MSG, node_id="step_5")]
        self.assertEqual(
            delta_failing_node_ids(records, self._candidate()), ["step_5"])

    def test_verify_string_form_without_carried_id(self):
        # The f9ec625 batch shape: node_id=None, message names it.
        records = [planner_module.PlanError(
            code="verify_command", message=VERIFY_MSG, node_id=None)]
        self.assertEqual(
            delta_failing_node_ids(records, self._candidate()), ["step_5"])

    def test_clause_only_frontier_is_all_candidates(self):
        records = [planner_module.PlanError(
            code="clause_coverage", message=CLAUSE_MSG, node_id=None)]
        self.assertEqual(
            delta_failing_node_ids(records, self._candidate()),
            ["step_1", "step_5"],
        )

    def test_per_node_clause_record_attributes_only_that_node(self):
        records = [planner_module.PlanError(
            code="clause_coverage",
            message="node 'step_5' declares no contract-clause mapping",
            node_id=None)]
        self.assertEqual(
            delta_failing_node_ids(records, self._candidate()), ["step_5"])

    def test_active_code_filters_attribution(self):
        records = [
            planner_module.PlanError(
                code="verify_command", message=VERIFY_MSG, node_id=None),
            planner_module.PlanError(
                code="clause_coverage", message=CLAUSE_MSG, node_id=None),
        ]
        # Sequential step on verify_command: the deferred clause
        # record must not widen the frontier to every node.
        self.assertEqual(
            delta_failing_node_ids(
                records, self._candidate(), active_code="verify_command"),
            ["step_5"],
        )


class _PlanDriver:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, system_prompt, user_prompt, settings=None):
        self.calls.append(user_prompt)
        if len(self.responses) > 1:
            return self.responses.pop(0)
        return self.responses[0]


class _ParseScript:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.texts = []

    def __call__(self, response_text, **kwargs):
        self.texts.append(response_text)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


class _AlwaysReject:
    def __init__(self, factory):
        self.factory = factory
        self.texts = []

    def __call__(self, response_text, **kwargs):
        self.texts.append(response_text)
        raise self.factory()


class TestDeltaCallerFiresOnBatchShapes(_FlagCase):
    def setUp(self):
        super().setUp()
        self.addCleanup(
            planner_module.drain_pending_planner_attempts, lambda record: None)

    def _run(self, driver, parse, **kwargs):
        with mock.patch.object(planner_module, "call_llm", driver), (
            mock.patch.object(planner_module, "parse_planner_response", parse)
        ):
            return planner_module._call_llm_with_repair(
                "system prompt", "user prompt", SETTINGS,
                max_repairs=kwargs.pop("max_repairs", 6),
                goal_text="Run the pairing smoke check", **kwargs)

    @mock.patch.dict(os.environ, {LOCALIZED_RECOVERY_ENABLED_ENV: "1"})
    def test_delta_fires_on_verify_string_form(self):
        candidate = _envelope(_node("step_1", "true"), _node("step_5", "bad"))
        delta = _envelope(_node("step_5", "./.venv/bin/python -m unittest"))
        driver = _PlanDriver([candidate, delta])
        parse = _ParseScript([
            _rejection("verify_command", VERIFY_MSG, None),
            ([], {}),
        ])
        _nodes, metadata = self._run(driver, parse)
        self.assertIn("DELTA REPAIR", driver.calls[1])
        self.assertEqual(metadata["delta_recovery"]["requested"], 1)
        self.assertEqual(metadata["delta_recovery"]["applied"], 1)

    @mock.patch.dict(os.environ, {LOCALIZED_RECOVERY_ENABLED_ENV: "1"})
    def test_delta_fires_on_clause_only_frontier(self):
        candidate = _envelope(_node("step_1", "true"), _node("step_2", "true"))
        delta = _envelope(_node("step_2", "true"))
        driver = _PlanDriver([candidate, delta])
        parse = _ParseScript([
            _rejection("clause_coverage", CLAUSE_MSG, None),
            ([], {}),
        ])
        _nodes, metadata = self._run(driver, parse)
        self.assertIn("DELTA REPAIR", driver.calls[1])
        self.assertEqual(metadata["delta_recovery"]["requested"], 1)

    @mock.patch.dict(os.environ, {LOCALIZED_RECOVERY_ENABLED_ENV: "1"})
    def test_terminal_path_persists_accounting(self):
        candidate = _envelope(_node("step_1", "true"), _node("step_5", "bad"))
        driver = _PlanDriver([candidate])
        parse = _AlwaysReject(
            lambda: _rejection("verify_command", VERIFY_MSG, None))
        with self.assertRaises(LLMResponseError) as caught:
            self._run(driver, parse, max_repairs=2)
        accounting = getattr(caught.exception, "delta_recovery", None)
        self.assertIsNotNone(accounting)
        self.assertGreaterEqual(accounting["requested"], 1)


class TestTerminalPersistenceUnits(unittest.TestCase):
    def test_attach_delta_accounting(self):
        exc = LLMResponseError("terminal")
        accounting = DeltaAccounting(requested=3, applied=1, refused_locked=1)
        attach_delta_accounting(exc, accounting)
        self.assertEqual(
            exc.delta_recovery,
            {"requested": 3, "applied": 1,
             "refused_locked": 1, "revalidation_failed": 0},
        )
        exc2 = LLMResponseError("no accounting")
        attach_delta_accounting(exc2, None)
        self.assertFalse(hasattr(exc2, "delta_recovery"))

    def test_blocked_error_carries_accounting(self):
        class _Decision:
            joint_codes = ("verify_command",)
            reason = "returned after policy switch"

        accounting = DeltaAccounting(requested=2)
        blocked = planner_module._localized_recovery_blocked_error(
            LLMResponseError("last"), _Decision(), accounting)
        self.assertEqual(blocked.delta_recovery["requested"], 2)


if __name__ == "__main__":
    unittest.main()
