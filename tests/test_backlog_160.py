"""BACKLOG #160: the four remaining fixes from the #158 diagnosis.

(F3) Co-attribution coverage: clauses sharing the identical
recorded verify-node set and an implementer (run 4: C08/C09/C10,
verify {node-7, node-9}, implementers {node-3} / {node-3, node-5}
/ {node-3}) are covered as a group — a delta implementing one
member with an implementation-file write covers the group, so
run 4's attempt-3 shape (applicable edits, C08 declared) is no
longer rejected for C09/C10. Keyed on the recorded node sets
only, never clause numbers or file names.

(F4) Period-2 oscillation detection: the stuck detector counts
identical-signature streaks and cannot see an A/B cycle (run 4
alternated scoped_edit / clause_coverage shapes). The repair
loop now detects A/B/A/B in the counted signature history and
breaks the cycle with the same StuckRepairError escalation,
carrying the merge instruction.

(F5) Timeout diagnostics + non-verbatim retry: run 1 spent
3 x 300.0s re-executing one byte-identical unittest command
against a deterministic hang, with dots-only output, so the
brief named no test. The judge's retry now varies the invocation
(verbose + faulthandler first, then hang-suspect isolation /
reduced scope), the loop applies the override on reset, and
timeout_diagnostics names the tests the output saw — the last
one started is the hang suspect.

(F7) Brief-side target steering: when the brief names no
failing tests (the timeout shape) and no test is a suspect, the
judge stamps the implementation files of the unverified clauses
as repair targets and the RENDERED re-plan prompt states that a
test-file-only delta is not a legal repair shape and names those
targets. The rendered-prompt test asserts on the prompt captured
from a mocked call_llm inside replan_from_brief — not on a mock
brief (the #158/#159 dead-letter lesson).
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from freetalon.orchestrator import planner as planner_module
from freetalon.orchestrator.contract_clauses import (
    CLAUSES_METADATA_KEY,
    clause_delta_errors,
    delta_clause_coverage,
)
from freetalon.orchestrator.intake import LLMSettings
from freetalon.orchestrator.judge import (
    Decision,
    Judge,
    timeout_diagnostics,
)
from freetalon.orchestrator.loop import LoopRunner
from freetalon.orchestrator.models import (
    ExecutionPlan,
    GoalContract,
    PlanNode,
    PlanStatus,
    RunBudget,
    TaskIntent,
)

SETTINGS = LLMSettings(
    backend="mock", base_url="http://localhost:11434", model="test"
)

# ── Run 4's recorded facts (replan-brief-v001.json, run
# 20261209T112328Z-81c3e1): one shared verifier set, node-3 the
# common implementer, every implementation passed, no probes.
C08 = "C08-http-api-server-py"
C09 = "C09-server-construction-server-py"
C10 = "C10-configuration-env-only"
RUN4_CLAUSES = [
    {"id": C08, "heading": "HTTP API (`server.py`)"},
    {"id": C09, "heading": "Server construction (`server.py`)"},
    {"id": C10, "heading": "Configuration (env only)"},
]
RUN4_IDS = [C08, C09, C10]


def _run4_facts(**overrides):
    facts = {
        C08: {
            "implement_nodes": ["node-3"],
            "verify_nodes": ["node-7", "node-9"],
            "failed_verify_nodes": ["node-9"],
            "implement_passed": True,
            "probe_failed": False,
        },
        C09: {
            "implement_nodes": ["node-3", "node-5"],
            "verify_nodes": ["node-7", "node-9"],
            "failed_verify_nodes": ["node-9"],
            "implement_passed": True,
            "probe_failed": False,
        },
        C10: {
            "implement_nodes": ["node-3"],
            "verify_nodes": ["node-7", "node-9"],
            "failed_verify_nodes": ["node-9"],
            "implement_passed": True,
            "probe_failed": False,
        },
    }
    for clause_id, patch in overrides.items():
        facts[clause_id] = {**facts[clause_id], **patch}
    return facts


def _edit_node(node_id, target, clauses, **extra_inputs):
    inputs = {"file_path": target, "clauses": clauses}
    inputs.update(extra_inputs)
    return PlanNode(
        id=node_id,
        objective=f"edit {target}",
        assigned_claw="scaffold",
        inputs=inputs,
        criteria=[{"type": "file_exists", "path": target}],
    )


def _verify_node(node_id, clauses):
    return PlanNode(
        id=node_id,
        objective="run the server tests",
        assigned_claw="bash",
        inputs={
            "command": "./.venv/bin/python -m unittest tests.test_srv",
            "clauses": clauses,
        },
        criteria=[{"type": "exit_code", "equals": 0}],
    )


def _run4_attempt3_delta():
    """Run 4's attempt-3 shape: the applicable server.py edits
    declaring only the clause they semantically belong to (C08),
    with C09/C10 under "verifies" on the test-run node."""
    edit = _edit_node(
        "step_1",
        "freetalon/logstream/server.py",
        {"implements": [C08], "verifies": []},
        edits=[
            {
                "search": 'return {"error": "invalid start"}',
                "replace": 'return {"error": "invalid window start"}',
            }
        ],
    )
    verify = _verify_node(
        "step_2", {"implements": [], "verifies": [C08, C09, C10]}
    )
    return [edit, verify]


class TestCoAttributionCoverage160(unittest.TestCase):
    def test_run4_attempt3_shape_is_covered_as_a_group(self):
        errors = clause_delta_errors(
            _run4_attempt3_delta(),
            RUN4_CLAUSES,
            RUN4_IDS,
            clause_facts=_run4_facts(),
        )
        self.assertEqual(errors, [])

    def test_same_delta_without_facts_is_rejected(self):
        # The control: identical delta, no facts — the pre-#160
        # rule rejects C09/C10, which is the failure being fixed.
        errors = clause_delta_errors(
            _run4_attempt3_delta(), RUN4_CLAUSES, RUN4_IDS
        )
        implement_errors = [
            e for e in errors if "is not implemented by any node" in e
        ]
        self.assertEqual(len(implement_errors), 2)
        self.assertTrue(any(C09 in e for e in implement_errors))
        self.assertTrue(any(C10 in e for e in implement_errors))

    def test_group_requires_identical_verify_set(self):
        facts = _run4_facts(**{C10: {"verify_nodes": ["node-7"]}})
        errors = clause_delta_errors(
            _run4_attempt3_delta(),
            RUN4_CLAUSES,
            RUN4_IDS,
            clause_facts=facts,
        )
        implement_errors = [
            e for e in errors if "is not implemented by any node" in e
        ]
        self.assertEqual(len(implement_errors), 1)
        self.assertIn(C10, implement_errors[0])

    def test_group_requires_shared_implementer(self):
        facts = _run4_facts(**{C09: {"implement_nodes": ["node-42"]}})
        errors = clause_delta_errors(
            _run4_attempt3_delta(),
            RUN4_CLAUSES,
            RUN4_IDS,
            clause_facts=facts,
        )
        implement_errors = [
            e for e in errors if "is not implemented by any node" in e
        ]
        self.assertEqual(len(implement_errors), 1)
        self.assertIn(C09, implement_errors[0])

    def test_group_requires_implementation_passed(self):
        facts = _run4_facts(**{C09: {"implement_passed": False}})
        errors = clause_delta_errors(
            _run4_attempt3_delta(),
            RUN4_CLAUSES,
            RUN4_IDS,
            clause_facts=facts,
        )
        implement_errors = [
            e for e in errors if "is not implemented by any node" in e
        ]
        self.assertEqual(len(implement_errors), 1)
        self.assertIn(C09, implement_errors[0])

    def test_group_requires_an_implementation_write(self):
        # The implementing node writes only a test file: the group
        # is NOT covered (a test edit is not the shared surface's
        # repair), and C09/C10 stay owed.
        edit = _edit_node(
            "step_1",
            "tests/test_logstream_server.py",
            {"implements": [C08], "verifies": []},
            edits=[{"search": "invalid start", "replace": "invalid"}],
        )
        verify = _verify_node(
            "step_2", {"implements": [], "verifies": [C08, C09, C10]}
        )
        errors = clause_delta_errors(
            [edit, verify],
            RUN4_CLAUSES,
            RUN4_IDS,
            clause_facts=_run4_facts(),
        )
        implement_errors = [
            e for e in errors if "is not implemented by any node" in e
        ]
        self.assertEqual(len(implement_errors), 2)

    def test_stamped_coverage_agrees_with_the_rule(self):
        coverage = delta_clause_coverage(
            _run4_attempt3_delta(),
            RUN4_CLAUSES,
            clause_facts=_run4_facts(),
        )
        self.assertEqual(coverage["implements"], RUN4_IDS)
        bare = delta_clause_coverage(_run4_attempt3_delta(), RUN4_CLAUSES)
        self.assertEqual(bare["implements"], [C08])


# ── (F4) period-2 oscillation ───────────────────────────────────────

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
    """A scripted call_llm (last response repeats)."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls: list[str] = []

    def __call__(self, system_prompt, user_prompt, settings=None):
        self.calls.append(user_prompt)
        if len(self.responses) > 1:
            return self.responses.pop(0)
        return self.responses[0]


class TestOscillationDetection160(unittest.TestCase):
    def setUp(self):
        self.addCleanup(
            planner_module.drain_pending_planner_attempts,
            lambda record: None,
        )
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self._repo_root = tmp.name

    def test_signature_oscillation_helper(self):
        a = frozenset({("scoped_edit", "step_1", "p1")})
        b = frozenset({("clause_coverage", None, "clause:C09:implements")})
        c = frozenset({("command", "step_5", "p9")})
        self.assertEqual(
            planner_module._signature_oscillation([a, b, a, b]), (a, b)
        )
        self.assertIsNone(planner_module._signature_oscillation([a, b, a]))
        self.assertIsNone(
            planner_module._signature_oscillation([a, a, b, b])
        )
        self.assertIsNone(
            planner_module._signature_oscillation([a, b, c, a])
        )
        self.assertIsNone(
            planner_module._signature_oscillation([a, b, a, a])
        )

    def test_oscillation_error_names_the_merge(self):
        a = frozenset({("scoped_edit", "step_1", "p1")})
        b = frozenset({("clause_coverage", None, "clause:C09:implements")})
        exc = planner_module.LLMResponseError("rejected")
        error = planner_module._oscillation_repair_error(exc, a, b)
        self.assertIsInstance(error, planner_module.StuckRepairError)
        self.assertIn("oscillating", str(error))
        self.assertIn("scoped_edit", str(error))
        self.assertIn("clause_coverage", str(error))
        self.assertIn("BOTH", str(error))

    def test_abab_repair_loop_breaks_the_cycle(self):
        # A/B/A/B of two distinct rejection signatures, then a good
        # plan: without F4 the fifth call would be accepted; the
        # detector breaks the cycle at the fourth attempt.
        good = _bash_dag("true")
        driver = _PlanDriver(
            [
                _bash_dag(GLUED_A),
                _bash_dag(GLUED_B),
                _bash_dag(GLUED_A),
                _bash_dag(GLUED_B),
                good,
            ]
        )
        intent = TaskIntent(
            goal="Run the pairing smoke check", project_type="general"
        )
        with mock.patch.object(planner_module, "call_llm", driver):
            plan = planner_module.plan_task_intent(
                intent, settings=SETTINGS, max_repairs=6,
                repo_root=self._repo_root,
            )
        self.assertEqual(len(driver.calls), 4)
        self.assertEqual(plan.status, PlanStatus.FAILED)
        stamp = plan.metadata["planning_failure"]
        self.assertEqual(stamp["error_type"], "StuckRepairError")
        self.assertIn("oscillating", stamp["error"])

    def test_distinct_signatures_do_not_trip_oscillation(self):
        # A/B/C then good: iteration, not a cycle — accepted.
        good = _bash_dag("true")
        driver = _PlanDriver(
            [
                _bash_dag(GLUED_A),
                _bash_dag(GLUED_B),
                _bash_dag("python3-munittestdiscover-s/tests_gamma"),
                good,
            ]
        )
        intent = TaskIntent(
            goal="Run the pairing smoke check", project_type="general"
        )
        with mock.patch.object(planner_module, "call_llm", driver):
            plan = planner_module.plan_task_intent(
                intent, settings=SETTINGS, max_repairs=6,
                repo_root=self._repo_root,
            )
        self.assertEqual(len(driver.calls), 4)
        self.assertEqual(len(plan.nodes), 1)


# ── (F5) timeout diagnostics + non-verbatim retry ───────────────────

RUN1_COMMAND = (
    "./.venv/bin/python -m unittest "
    "tests.test_logstream_store tests.test_logstream_server"
)

VERBOSE_OUTPUT = (
    "test_append (tests.test_logstream_store.TestStore) ... ok\n"
    "test_window (tests.test_logstream_server.TestWindow) ... ok\n"
    "test_hangs (tests.test_logstream_server.TestWindow) ... "
)


def _timeout_node(command=RUN1_COMMAND, node_id="node-8", **inputs_extra):
    inputs = {"command": command}
    inputs.update(inputs_extra)
    node = PlanNode(
        id=node_id,
        objective="run both test modules",
        assigned_claw="bash",
        hypothesis="h1",
        inputs=inputs,
        criteria=[{"type": "exit_code", "equals": 0}],
        max_retries=2,
        timeout_s=300,
    )
    node.status = PlanStatus.FAILED
    node.measurement = {
        "verdict": "FAIL",
        "results": [],
        "envelope_status": "timeout",
        "duration_s": 300.0,
    }
    node.error = "node timed out after 300s"
    return node


def _plan(nodes, status=PlanStatus.FAILED):
    return ExecutionPlan(
        plan_id="p1",
        intent=TaskIntent(goal="g"),
        nodes=nodes,
        status=status,
    )


def _timeout_measurement():
    return {
        "node_id": "node-8",
        "verdict": "FAIL",
        "results": [],
        "envelope_status": "timeout",
    }


class TestTimeoutRetryVariation160(unittest.TestCase):
    def test_first_retry_varies_the_invocation(self):
        judge = Judge(RunBudget())
        node = _timeout_node()
        plan = _plan([node])
        judge.record_pass([node])
        decision = judge.decide(plan, [_timeout_measurement()])
        self.assertEqual(decision.decision, Decision.RETRY)
        self.assertEqual(decision.retry_node_ids, ["node-8"])
        override = decision.retry_command_overrides["node-8"]
        self.assertNotEqual(override, RUN1_COMMAND)
        self.assertIn("-v", override)
        self.assertIn("PYTHONFAULTHANDLER=1", override)
        self.assertIn("tests.test_logstream_store", override)
        self.assertIn("tests.test_logstream_server", override)

    def test_second_retry_isolates_the_hang_suspect(self):
        judge = Judge(RunBudget())
        varied = (
            "PYTHONFAULTHANDLER=1 ./.venv/bin/python -m unittest -v "
            "tests.test_logstream_store tests.test_logstream_server"
        )
        node = _timeout_node(command=varied, stderr=VERBOSE_OUTPUT)
        plan = _plan([node])
        judge.record_pass([node])
        judge.retries_by_node["node-8"] = 1
        decision = judge.decide(plan, [_timeout_measurement()])
        self.assertEqual(decision.decision, Decision.RETRY)
        override = decision.retry_command_overrides["node-8"]
        self.assertIn(
            "tests.test_logstream_server.TestWindow.test_hangs", override
        )
        self.assertNotIn("tests.test_logstream_store", override)

    def test_non_unittest_timeout_retries_unchanged(self):
        judge = Judge(RunBudget())
        node = _timeout_node(command="make check")
        plan = _plan([node])
        judge.record_pass([node])
        decision = judge.decide(plan, [_timeout_measurement()])
        self.assertEqual(decision.decision, Decision.RETRY)
        self.assertEqual(decision.retry_command_overrides, {})

    def test_timeout_diagnostics_name_the_hang(self):
        judge = Judge(RunBudget())
        node = _timeout_node(stderr=VERBOSE_OUTPUT)
        records = timeout_diagnostics(_plan([node]), judge)
        self.assertEqual(len(records), 1)
        record = records[0]
        self.assertEqual(
            record["hanging_test"],
            "tests.test_logstream_server.TestWindow.test_hangs",
        )
        self.assertEqual(
            record["named_tests"],
            [
                "tests.test_logstream_store.TestStore.test_append",
                "tests.test_logstream_server.TestWindow.test_window",
                "tests.test_logstream_server.TestWindow.test_hangs",
            ],
        )

    def test_timeout_diagnostics_dots_only_names_nothing(self):
        judge = Judge(RunBudget())
        node = _timeout_node(stderr="E............FF.FFE..EEEE")
        records = timeout_diagnostics(_plan([node]), judge)
        self.assertEqual(records[0]["named_tests"], [])
        self.assertIsNone(records[0]["hanging_test"])

    def test_loop_reset_applies_the_override(self):
        class _Store:
            def __init__(self):
                self.saved = []

            def save(self, plan):
                self.saved.append(plan)

        runner = LoopRunner.__new__(LoopRunner)
        runner._store = _Store()
        node = _timeout_node()
        plan = _plan([node])
        varied = (
            "PYTHONFAULTHANDLER=1 ./.venv/bin/python -m unittest -v "
            "tests.test_logstream_store tests.test_logstream_server"
        )
        runner._reset_nodes(plan, ["node-8"], {"node-8": varied})
        self.assertEqual(node.status, PlanStatus.READY)
        self.assertEqual(node.inputs["command"], varied)
        self.assertEqual(
            node.inputs["timeout_retry_original_command"], RUN1_COMMAND
        )
        # A reset without overrides leaves the command untouched.
        node2 = _timeout_node(node_id="node-9")
        plan2 = _plan([node2])
        runner._reset_nodes(plan2, ["node-9"])
        self.assertEqual(node2.inputs["command"], RUN1_COMMAND)
        self.assertNotIn("timeout_retry_original_command", node2.inputs)


# ── (F7) brief-side target steering ─────────────────────────────────

SERVER = "freetalon/logstream/server.py"


def _f7_plan():
    impl = PlanNode(
        id="node-3",
        objective="write the server",
        assigned_claw="scaffold",
        hypothesis="h1",
        inputs={
            "file_path": SERVER,
            "content": "x = 1\n",
            "clauses": {"implements": RUN4_IDS, "verifies": []},
        },
        criteria=[{"type": "file_exists", "path": SERVER}],
    )
    impl.status = PlanStatus.COMPLETED
    impl.measurement = {"verdict": "PASS", "results": []}
    verify = _timeout_node(node_id="node-8")
    verify.inputs["clauses"] = {"implements": [], "verifies": RUN4_IDS}
    plan = ExecutionPlan(
        plan_id="p1",
        intent=TaskIntent(goal="g"),
        nodes=[impl, verify],
        status=PlanStatus.FAILED,
        metadata={CLAUSES_METADATA_KEY: RUN4_CLAUSES},
    )
    return plan


class TestBriefTargetSteering160(unittest.TestCase):
    def _brief(self):
        judge = Judge(RunBudget())
        plan = _f7_plan()
        brief = judge.build_replan_brief(
            GoalContract(objective="g"), plan, [], [], 1
        )
        return judge, plan, brief

    def test_judge_stamps_repair_targets_for_the_timeout_shape(self):
        _judge, _plan, brief = self._brief()
        self.assertEqual(brief["failing_tests"], [])
        self.assertEqual(brief["implementation_repair_targets"], [SERVER])
        self.assertEqual(
            {entry["id"] for entry in brief["uncovered_clauses"]},
            set(RUN4_IDS),
        )

    def test_no_stamp_when_failing_tests_are_named(self):
        # The node still timed out, but its captured output names
        # a failing test — the failure is attributed, so the F7
        # steering (which exists for the unattributed shape) must
        # not stamp.
        judge = Judge(RunBudget())
        plan = _f7_plan()
        verify = plan.nodes[1]
        verify.inputs["stderr"] = (
            "FAIL: test_window "
            "(tests.test_logstream_server.TestWindow)\n"
        )
        brief = judge.build_replan_brief(
            GoalContract(objective="g"), plan, [], [], 1
        )
        self.assertEqual(
            brief["failing_tests"],
            ["tests.test_logstream_server.TestWindow.test_window"],
        )
        self.assertNotIn("implementation_repair_targets", brief)

    def _steering_brief(self, **overrides):
        brief = {
            "goal": {"objective": "Implement the fixture service."},
            "plan_id": "p1",
            "plan_version": 2,
            "failed_nodes": [],
            "measurements": [],
            "memory": [],
            "remaining_budget": {},
            "failing_tests": [],
            "timeout_diagnostics": [
                {
                    "node_id": "node-8",
                    "command": RUN1_COMMAND,
                    "timeout_s": 300,
                    "attempts": 3,
                    "hanging_test": (
                        "tests.test_logstream_server."
                        "TestWindow.test_hangs"
                    ),
                }
            ],
            "implementation_repair_targets": [SERVER],
        }
        brief.update(overrides)
        return brief

    def test_rendered_replan_prompt_carries_the_steering(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            node = {
                "id": "step_1",
                "objective": "repair the server",
                "depends_on": [],
                "assigned_claw": "scaffold",
                "inputs": {
                    "file_path": str(root / "pkg" / "server.py"),
                    "content": "x = 1\n",
                    "clauses": {"implements": [], "verifies": []},
                },
                "outputs": [str(root / "pkg" / "server.py")],
                "criteria": [
                    {
                        "type": "file_exists",
                        "path": str(root / "pkg" / "server.py"),
                    }
                ],
            }
            calls = []

            def fake_call_llm(system_prompt, user_prompt, settings=None):
                calls.append(user_prompt)
                return json.dumps({"nodes": [node]})

            brief = self._steering_brief(workspace=str(root))
            with mock.patch.object(
                planner_module, "call_llm", fake_call_llm
            ):
                nodes = planner_module.replan_from_brief(
                    brief, settings=SETTINGS, repo_root=root
                )
            self.assertEqual(len(nodes), 1)
            self.assertEqual(len(calls), 1)
            prompt = calls[0]
            self.assertIn("Target steering (system)", prompt)
            self.assertIn("NOT a legal repair shape", prompt)
            self.assertIn(SERVER, prompt)
            # F5's hang naming rides the same rendered prompt.
            self.assertIn(
                "Last test started before the timeout (hang "
                "suspect): tests.test_logstream_server."
                "TestWindow.test_hangs",
                prompt,
            )

    def test_steering_absent_when_tests_are_named(self):
        brief = self._steering_brief(
            failing_tests=["tests.test_x.TestX.test_y"]
        )
        text = planner_module._format_brief_for_prompt(brief)
        self.assertNotIn("Target steering", text)

    def test_steering_absent_without_timeout_evidence(self):
        brief = self._steering_brief(timeout_diagnostics=[])
        text = planner_module._format_brief_for_prompt(brief)
        self.assertNotIn("Target steering", text)

    def test_steering_absent_without_stamped_targets(self):
        brief = self._steering_brief(implementation_repair_targets=[])
        text = planner_module._format_brief_for_prompt(brief)
        self.assertNotIn("Target steering", text)


if __name__ == "__main__":
    unittest.main()
