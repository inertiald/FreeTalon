"""Delta pass-2 build (2026-12-19): the two slices named by the
delta re-price diagnosis at 95e1acd.

Slice 1: delta replies run through per-node pass-2 completion
before apply_delta / revalidation, behind
FREETALON_LOCALIZED_RECOVERY_ENABLED (default off). At 95e1acd
every applied delta failed revalidation (32/32), dominated by the
claw-conditional fields pass 2 fills (command / file_path /
content_intent), because a delta attempt skipped the formatter
and two-pass passes. Flag off, the delta path is byte-identical.

Slice 2: delta_recovery (DeltaAccounting) is serialized into
run_state / audit / planning-failure records on terminal paths,
instead of existing only as an exception attribute no consumer
serialized (0 occurrences in the 95e1acd batch's records).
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
from freetalon.orchestrator.judge import Judge
from freetalon.orchestrator.localized_recovery import (
    LOCALIZED_RECOVERY_ENABLED_ENV,
    DeltaAccounting,
    attach_delta_accounting,
)
from freetalon.orchestrator.loop import LoopRunner
from freetalon.orchestrator.memory import ExperimentStore
from freetalon.orchestrator.models import (
    ExecutionPlan,
    PlanNode,
    PlanStatus,
    RunBudget,
    TaskIntent,
)
from freetalon.orchestrator.run_store import RunStore
from freetalon.orchestrator.state_store import ExecutionPlanStateStore
from freetalon.orchestrator.tool_registry import (
    ToolRegistry,
    register_default_claws,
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
        "inputs": {"command": command} if command is not None else {},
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


class _PlanDriver:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls: list[str] = []

    def __call__(self, system_prompt, user_prompt, settings=None):
        self.calls.append(user_prompt)
        if len(self.responses) > 1:
            return self.responses.pop(0)
        return self.responses[0]


class _ParseScript:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.texts: list[str] = []

    def __call__(self, response_text, **kwargs):
        self.texts.append(response_text)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


def _fill_command_pass2(text, **kwargs):
    """A pass-2 stand-in: fill a hollow bash node's command."""
    payload = json.loads(text)
    for node in payload["nodes"]:
        if not node.get("inputs", {}).get("command"):
            node.setdefault("inputs", {})["command"] = "filled-by-pass2"
    return json.dumps(payload), {
        "calls": 1,
        "fields_filled": 1,
        "nodes_completed": 1,
    }


class _DeltaCase(unittest.TestCase):
    def setUp(self):
        self.addCleanup(
            planner_module.drain_pending_planner_attempts,
            lambda record: None,
        )
        self._saved = os.environ.pop(LOCALIZED_RECOVERY_ENABLED_ENV, None)
        self.addCleanup(self._restore_env)

    def _restore_env(self):
        os.environ.pop(LOCALIZED_RECOVERY_ENABLED_ENV, None)
        if self._saved is not None:
            os.environ[LOCALIZED_RECOVERY_ENABLED_ENV] = self._saved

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


class TestDeltaPass2Completion(_DeltaCase):
    def test_flag_on_delta_nodes_completed_before_apply(self):
        os.environ[LOCALIZED_RECOVERY_ENABLED_ENV] = "1"
        candidate = _envelope(
            _node("step_1", "true"), _node("step_2", "bad-verify")
        )
        # The delta reply's frontier node is hollow: no command --
        # the 95e1acd revalidation failure shape.
        delta = _envelope(_node("step_2", None))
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
        pass2 = mock.MagicMock(wraps=_fill_command_pass2)
        with mock.patch.object(
            planner_module, "_two_pass_complete", pass2
        ):
            _nodes, metadata = self._run(driver, parse)
        self.assertEqual(pass2.call_count, 1)
        # Pass 2 saw ONLY the delta reply's nodes, with no clauses.
        seen = json.loads(pass2.call_args.args[0])
        self.assertEqual([n["id"] for n in seen["nodes"]], ["step_2"])
        self.assertIsNone(pass2.call_args.kwargs["clauses"])
        # The merged plan parse judged carries the filled command
        # on the frontier node and the locked node byte-identical.
        merged = json.loads(parse.texts[1])
        by_id = {n["id"]: n for n in merged["nodes"]}
        self.assertEqual(by_id["step_1"]["inputs"]["command"], "true")
        self.assertEqual(
            by_id["step_2"]["inputs"]["command"], "filled-by-pass2"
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
        self.assertEqual(
            metadata["two_pass"],
            {"calls": 1, "fields_filled": 1, "nodes_completed": 1},
        )

    def test_flag_on_unparseable_completion_keeps_raw_delta(self):
        os.environ[LOCALIZED_RECOVERY_ENABLED_ENV] = "1"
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

        def _garbage_pass2(text, **kwargs):
            return "not json at all", {
                "calls": 0,
                "fields_filled": 0,
                "nodes_completed": 0,
            }

        with mock.patch.object(
            planner_module, "_two_pass_complete", _garbage_pass2
        ):
            _nodes, metadata = self._run(driver, parse)
        merged = json.loads(parse.texts[1])
        by_id = {n["id"]: n for n in merged["nodes"]}
        self.assertEqual(
            by_id["step_2"]["inputs"]["command"], "python3 -m unittest"
        )
        self.assertEqual(metadata["delta_recovery"]["applied"], 1)

    def test_flag_off_delta_path_never_calls_pass2(self):
        # Flag off (default): no delta caller exists, repairs are
        # whole-plan, and pass-2 completion is never invoked on
        # this path -- parse judges the raw replies byte-for-byte.
        candidate = _envelope(
            _node("step_1", "true"), _node("step_2", "bad-verify")
        )
        fixed = _envelope(
            _node("step_1", "true"),
            _node("step_2", "python3 -m unittest"),
        )
        driver = _PlanDriver([candidate, fixed])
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
        pass2 = mock.MagicMock(wraps=_fill_command_pass2)
        with mock.patch.object(
            planner_module, "_two_pass_complete", pass2
        ):
            _nodes, metadata = self._run(driver, parse)
        self.assertEqual(pass2.call_count, 0)
        self.assertEqual(parse.texts, [candidate, fixed])
        self.assertNotIn("delta_recovery", metadata)
        self.assertNotIn("DELTA REPAIR", driver.calls[1])


class TestDeltaRecoverySerialization(unittest.TestCase):
    def setUp(self):
        self.addCleanup(
            planner_module.drain_pending_planner_attempts,
            lambda record: None,
        )

    def _terminal_exc(self):
        exc = LLMResponseError("planning exhausted")
        attach_delta_accounting(
            exc,
            DeltaAccounting(
                requested=3, applied=3, refused_locked=0,
                revalidation_failed=3,
            ),
        )
        return exc

    def test_planning_failure_stamp_carries_delta_recovery(self):
        intent = TaskIntent(goal="do the thing", constraints={})
        with mock.patch.object(
            planner_module,
            "_plan_task_intent",
            side_effect=self._terminal_exc(),
        ):
            plan = planner_module.plan_task_intent(intent, SETTINGS)
        failure = plan.metadata["planning_failure"]
        self.assertEqual(
            failure["delta_recovery"],
            {
                "requested": 3,
                "applied": 3,
                "refused_locked": 0,
                "revalidation_failed": 3,
            },
        )

    def test_record_planning_failure_contract_carries_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            intent = TaskIntent(
                goal="do the thing", constraints={"workspace": tmp}
            )
            run_id = planner_module._record_planning_failure(
                intent,
                self._terminal_exc(),
                plan_id="plan-x",
                started=0.0,
                started_at="2026-12-19T00:00:00+00:00",
                attempt_sink=None,
            )
            self.assertIsNotNone(run_id)
            contract = json.loads(
                (Path(tmp) / "runs" / run_id / "contract.json").read_text()
            )
            self.assertEqual(
                contract["planning_failure"]["delta_recovery"]["requested"],
                3,
            )

    def test_run_state_carries_delta_recovery_on_terminal_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = ExecutionPlanStateStore(root / "state.db")
            registry = ToolRegistry(strict=True)
            register_default_claws(registry)
            run_store = RunStore(root / "runs")
            runner = LoopRunner(
                store,
                registry,
                run_store=run_store,
                memory_store=ExperimentStore(root / "memory.db"),
            )
            run_store.create_run("run-delta", {"objective": "x"})
            node = PlanNode(
                id="node-1",
                objective="run true",
                assigned_claw="bash",
                inputs={"command": "true"},
                criteria=[{"type": "exit_code", "equals": 0}],
                hypothesis="exits zero",
                status=PlanStatus.FAILED,
                error="planning failed",
            )
            accounting = {
                "requested": 32,
                "applied": 32,
                "refused_locked": 0,
                "revalidation_failed": 32,
            }
            plan = ExecutionPlan(
                plan_id="plan-delta",
                intent=TaskIntent(goal="test goal"),
                nodes=[node],
                status=PlanStatus.FAILED,
                metadata={
                    "planning_failure": {
                        "error": "boom",
                        "delta_recovery": accounting,
                    }
                },
            )
            runner._persist_run_state(
                "run-delta",
                judge=Judge(RunBudget(max_replans=3)),
                plan=plan,
                version=1,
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
            )
            state = run_store.read_run_state("run-delta")
            self.assertEqual(state["delta_recovery"], accounting)

    def test_run_state_without_delta_activity_has_no_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = ExecutionPlanStateStore(root / "state.db")
            registry = ToolRegistry(strict=True)
            register_default_claws(registry)
            run_store = RunStore(root / "runs")
            runner = LoopRunner(
                store,
                registry,
                run_store=run_store,
                memory_store=ExperimentStore(root / "memory.db"),
            )
            run_store.create_run("run-plain", {"objective": "x"})
            node = PlanNode(
                id="node-1",
                objective="run true",
                assigned_claw="bash",
                inputs={"command": "true"},
                criteria=[{"type": "exit_code", "equals": 0}],
                hypothesis="exits zero",
            )
            plan = ExecutionPlan(
                plan_id="plan-plain",
                intent=TaskIntent(goal="test goal"),
                nodes=[node],
            )
            runner._persist_run_state(
                "run-plain",
                judge=Judge(RunBudget(max_replans=3)),
                plan=plan,
                version=1,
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
            )
            state = run_store.read_run_state("run-plain")
            self.assertNotIn("delta_recovery", state)


if __name__ == "__main__":
    unittest.main()
