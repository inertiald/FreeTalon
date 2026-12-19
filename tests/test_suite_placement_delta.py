"""Suite-placement delta completion (2026-12-19).

Runner-aware re-price diagnosis Q3/Q5 at 4c0920b: Task B runs
16/17 stalled deterministically -- s22's 6-node skeleton carries
no depends_on on any node; step_6's pure full-suite command is
rejected by _suite_placement_errors because _is_gate_node
requires transitive depends_on over the write nodes step_2/3/4;
the delta repair frontier only refills step_6's command
(byte-identical), so a materially identical delta is guaranteed
and the stall detector fires (delta accounting 2/2/0/2 per run,
revalidation_failed 100%, rejection class suite_placement).

The slice: in the skeleton delta path (flag-on localized
recovery), when the sole rejection is suite_placement on a bash
node whose command is a pure full-suite run, the delta
completion deterministically sets that node's depends_on to all
write-node ids in the candidate -- the exact condition
_is_gate_node tests -- instead of asking the model for a delta
whose only fillable field cannot change the outcome.

These tests pin: the completion itself and revalidation passing
for that class; non-suite_placement rejections unchanged;
multi-error rejections unchanged; the neighbouring shapes that
must stand (criterion-command suite, mixed command, cycle);
flag-off behaviour byte-identical.
"""

from __future__ import annotations

import copy
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from freetalon.orchestrator import planner as planner_module
from freetalon.orchestrator.intake import LLMResponseError, LLMSettings
from freetalon.orchestrator.localized_recovery import (
    LOCALIZED_RECOVERY_ENABLED_ENV,
)
from freetalon.orchestrator.models import PlanNode

SETTINGS = LLMSettings(
    backend="mock", base_url="http://localhost:11434", model="test"
)

SUITE_COMMAND = "./.venv/bin/python -m unittest discover -v"
CD_PREFIX = (
    "cd /home/seeker/freetalon-workspace/tools/heldout/"
    "worktrees/b-run20 && "
)
MEASURED_COMMAND = (
    CD_PREFIX
    + "./.venv/bin/python -m unittest discover "
    + "-s freetalon/notes/tests -v"
)
SUITE_MESSAGE = (
    "Planner node 'step_6' runs the full test suite as its own "
    "command -- the full suite takes ~13 minutes on this repo"
)


def _write_dict(node_id, root, depends_on=None):
    path = str(Path(root) / "notes" / f"{node_id}.py")
    return {
        "id": node_id,
        "objective": f"Write {node_id}",
        "depends_on": list(depends_on or []),
        "assigned_claw": "scaffold",
        "inputs": {"file_path": path, "content_intent": "create"},
        "outputs": [path],
        "acceptance": ["The module exists."],
        "criteria": [{"type": "file_exists", "path": path}],
        "error": None,
    }


def _bash_dict(node_id, command, depends_on=None, criteria=None, **inputs_extra):
    inputs = {"command": command}
    inputs.update(inputs_extra)
    return {
        "id": node_id,
        "objective": f"Run {node_id}",
        "depends_on": list(depends_on or []),
        "assigned_claw": "bash",
        "inputs": inputs,
        "outputs": [],
        "acceptance": ["The check passes."],
        "criteria": criteria
        if criteria is not None
        else [{"type": "exit_code", "equals": 0}],
        "error": None,
    }


def _candidate(root):
    """The runs-16/17 shape: write nodes, no depends_on anywhere,
    step_6 a pure full-suite bash node."""
    return [
        _bash_dict("step_1", "true"),
        _write_dict("step_2", root),
        _write_dict("step_3", root),
        _write_dict("step_4", root),
        _bash_dict("step_5", "./.venv/bin/python -m unittest -v tests.test_notes"),
        _bash_dict("step_6", SUITE_COMMAND),
    ]


def _record(code, message, node_id):
    return planner_module.PlanError(
        code=code, message=message, node_id=node_id
    )


def _suite_record():
    return _record("suite_placement", SUITE_MESSAGE, "step_6")


def _to_plan_nodes(dicts):
    nodes = []
    for item in dicts:
        nodes.append(
            PlanNode(
                id=item["id"],
                objective=item["objective"],
                depends_on=list(item.get("depends_on") or []),
                assigned_claw=item["assigned_claw"],
                inputs=dict(item.get("inputs") or {}),
                outputs=list(item.get("outputs") or []),
                acceptance=list(item.get("acceptance") or []),
                criteria=list(item.get("criteria") or []),
            )
        )
    return nodes


class TestCompleteSuiteGateDependsOn(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_sole_suite_placement_completed_and_revalidation_passes(self):
        candidate = _candidate(self.root)
        # Precondition: the candidate IS rejected for exactly the
        # one suite_placement error, and step_6 is not the gate.
        nodes = _to_plan_nodes(candidate)
        errors = planner_module._suite_placement_errors(
            nodes, self.root
        )
        self.assertEqual(len(errors), 1)
        step_6 = next(n for n in nodes if n.id == "step_6")
        self.assertFalse(planner_module._is_gate_node(step_6, nodes))

        records = planner_module._complete_suite_gate_depends_on(
            candidate, [_suite_record()]
        )
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["node"], "step_6")
        self.assertEqual(
            records[0]["depends_on"], ["step_2", "step_3", "step_4"]
        )
        completed = next(n for n in candidate if n["id"] == "step_6")
        self.assertEqual(
            completed["depends_on"], ["step_2", "step_3", "step_4"]
        )
        # No justification was invented and the command is untouched.
        self.assertNotIn("suite_justification", completed["inputs"])
        self.assertEqual(completed["inputs"]["command"], SUITE_COMMAND)
        # Revalidation for this class passes: the completed plan's
        # suite_placement errors are empty and step_6 is the gate.
        nodes = _to_plan_nodes(candidate)
        self.assertEqual(
            planner_module._suite_placement_errors(nodes, self.root),
            [],
        )
        step_6 = next(n for n in nodes if n.id == "step_6")
        self.assertTrue(planner_module._is_gate_node(step_6, nodes))

    def test_non_suite_placement_rejection_unchanged(self):
        candidate = _candidate(self.root)
        before = copy.deepcopy(candidate)
        records = planner_module._complete_suite_gate_depends_on(
            candidate,
            [_record("verify_command", "node 'step_6' bad", "step_6")],
        )
        self.assertEqual(records, [])
        self.assertEqual(candidate, before)

    def test_multi_error_rejection_unchanged(self):
        candidate = _candidate(self.root)
        before = copy.deepcopy(candidate)
        records = planner_module._complete_suite_gate_depends_on(
            candidate,
            [
                _suite_record(),
                _record("verify_command", "node 'step_5' bad", "step_5"),
            ],
        )
        self.assertEqual(records, [])
        self.assertEqual(candidate, before)

    def test_criterion_command_suite_stands(self):
        candidate = _candidate(self.root)
        step_6 = next(n for n in candidate if n["id"] == "step_6")
        step_6["inputs"] = {"command": "true"}
        step_6["criteria"] = [
            {"type": "exit_code", "equals": 0, "command": SUITE_COMMAND}
        ]
        before = copy.deepcopy(candidate)
        records = planner_module._complete_suite_gate_depends_on(
            candidate, [_suite_record()]
        )
        self.assertEqual(records, [])
        self.assertEqual(candidate, before)

    def test_mixed_command_stands(self):
        candidate = _candidate(self.root)
        step_6 = next(n for n in candidate if n["id"] == "step_6")
        step_6["inputs"] = {"command": SUITE_COMMAND + " && echo done"}
        before = copy.deepcopy(candidate)
        records = planner_module._complete_suite_gate_depends_on(
            candidate, [_suite_record()]
        )
        self.assertEqual(records, [])
        self.assertEqual(candidate, before)

    def test_cd_prefixed_sole_suite_command_completes(self):
        candidate = _candidate(self.root)
        step_6 = next(n for n in candidate if n["id"] == "step_6")
        step_6["inputs"] = {"command": MEASURED_COMMAND}
        records = planner_module._complete_suite_gate_depends_on(
            candidate, [_suite_record()]
        )
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["node"], "step_6")
        self.assertEqual(
            records[0]["depends_on"], ["step_2", "step_3", "step_4"]
        )
        completed = next(n for n in candidate if n["id"] == "step_6")
        self.assertEqual(
            completed["depends_on"], ["step_2", "step_3", "step_4"]
        )
        self.assertEqual(completed["inputs"]["command"], MEASURED_COMMAND)
        nodes = _to_plan_nodes(candidate)
        self.assertEqual(
            planner_module._suite_placement_errors(nodes, self.root),
            [],
        )

    def test_non_cd_multi_segment_command_stands(self):
        candidate = _candidate(self.root)
        step_6 = next(n for n in candidate if n["id"] == "step_6")
        step_6["inputs"] = {"command": "echo start && " + SUITE_COMMAND}
        before = copy.deepcopy(candidate)
        records = planner_module._complete_suite_gate_depends_on(
            candidate, [_suite_record()]
        )
        self.assertEqual(records, [])
        self.assertEqual(candidate, before)

    def test_write_node_depending_on_suite_node_stands(self):
        candidate = _candidate(self.root)
        step_2 = next(n for n in candidate if n["id"] == "step_2")
        step_2["depends_on"] = ["step_6"]
        before = copy.deepcopy(candidate)
        records = planner_module._complete_suite_gate_depends_on(
            candidate, [_suite_record()]
        )
        self.assertEqual(records, [])
        self.assertEqual(candidate, before)

    def test_is_pure_full_suite_command(self):
        pure = planner_module._is_pure_full_suite_command
        self.assertTrue(pure(SUITE_COMMAND))
        self.assertTrue(pure("python -m pytest"))
        self.assertFalse(pure(SUITE_COMMAND + " && echo done"))
        self.assertFalse(pure("python -m pytest tests/test_store.py"))
        self.assertFalse(pure("true"))
        self.assertFalse(pure(""))
        self.assertFalse(pure(None))

    def test_is_pure_full_suite_command_cd_prefix(self):
        # The measured replan shape (smoke diagnosis 2026-12-19): a
        # sole leading ``cd <worktree> &&`` segment is a prefix, not
        # a second segment.
        pure = planner_module._is_pure_full_suite_command
        self.assertTrue(pure(CD_PREFIX + SUITE_COMMAND))
        self.assertTrue(pure(MEASURED_COMMAND))
        # Non-cd multi-segment compounds stay excluded.
        self.assertFalse(pure("echo start && " + SUITE_COMMAND))
        self.assertFalse(pure(SUITE_COMMAND + " && echo done"))
        # A cd prefix does not rescue a longer compound, a
        # non-``&&`` join, or a non-suite remainder.
        self.assertFalse(pure(CD_PREFIX + SUITE_COMMAND + " && echo done"))
        self.assertFalse(
            pure("cd /tmp/worktree || " + SUITE_COMMAND)
        )
        self.assertFalse(pure("cd /tmp/worktree; " + SUITE_COMMAND))
        self.assertFalse(pure(CD_PREFIX + "true"))
        self.assertFalse(
            pure(CD_PREFIX + "./.venv/bin/python -m unittest -v tests.test_notes")
        )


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


def _identity_pass2(text, **kwargs):
    return text, {"calls": 0, "fields_filled": 0, "nodes_completed": 0}


class _DeltaCase(unittest.TestCase):
    def setUp(self):
        self.addCleanup(
            planner_module.drain_pending_planner_attempts,
            lambda record: None,
        )
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self._saved = os.environ.pop(LOCALIZED_RECOVERY_ENABLED_ENV, None)
        self.addCleanup(self._restore_env)

    def tearDown(self):
        self._tmp.cleanup()

    def _restore_env(self):
        os.environ.pop(LOCALIZED_RECOVERY_ENABLED_ENV, None)
        if self._saved is not None:
            os.environ[LOCALIZED_RECOVERY_ENABLED_ENV] = self._saved

    def _run(self, driver, parse, **kwargs):
        with mock.patch.object(planner_module, "call_llm", driver), (
            mock.patch.object(
                planner_module, "parse_planner_response", parse
            )
        ), mock.patch.object(
            planner_module, "_two_pass_complete", _identity_pass2
        ):
            return planner_module._call_llm_with_repair(
                "system prompt",
                "user prompt",
                SETTINGS,
                max_repairs=6,
                goal_text="Run the pairing smoke check",
                **kwargs,
            )


class TestSuitePlacementDeltaIntegration(_DeltaCase):
    def test_flag_on_sole_suite_delta_merged_with_completed_depends_on(self):
        os.environ[LOCALIZED_RECOVERY_ENABLED_ENV] = "1"
        candidate = _envelope(*_candidate(self.root))
        # The model's delta: step_6 restated, command byte-identical,
        # still no depends_on -- the runs-16/17 delta shape.
        delta = _envelope(_bash_dict("step_6", SUITE_COMMAND))
        driver = _PlanDriver([candidate, delta])
        parse = _ParseScript(
            [
                _rejection("suite_placement", SUITE_MESSAGE, "step_6"),
                ([], {}),
            ]
        )
        _nodes, metadata = self._run(driver, parse)
        merged = json.loads(parse.texts[1])
        by_id = {n["id"]: n for n in merged["nodes"]}
        self.assertEqual(
            by_id["step_6"]["depends_on"], ["step_2", "step_3", "step_4"]
        )
        self.assertEqual(by_id["step_6"]["inputs"]["command"], SUITE_COMMAND)
        # Locked nodes stand exactly as they stood.
        self.assertEqual(by_id["step_2"]["depends_on"], [])
        self.assertEqual(
            metadata["delta_recovery"],
            {
                "requested": 1,
                "applied": 1,
                "refused_locked": 0,
                "revalidation_failed": 0,
            },
        )

    def test_flag_on_cd_prefixed_delta_completes_and_counter_stamped(self):
        os.environ[LOCALIZED_RECOVERY_ENABLED_ENV] = "1"
        candidate = _candidate(self.root)
        step_6 = next(n for n in candidate if n["id"] == "step_6")
        step_6["inputs"] = {"command": MEASURED_COMMAND}
        candidate_text = _envelope(*candidate)
        delta = _envelope(_bash_dict("step_6", MEASURED_COMMAND))
        driver = _PlanDriver([candidate_text, delta])
        parse = _ParseScript(
            [
                _rejection("suite_placement", SUITE_MESSAGE, "step_6"),
                ([], {}),
            ]
        )
        _nodes, metadata = self._run(driver, parse)
        merged = json.loads(parse.texts[1])
        by_id = {n["id"]: n for n in merged["nodes"]}
        self.assertEqual(
            by_id["step_6"]["depends_on"], ["step_2", "step_3", "step_4"]
        )
        self.assertEqual(
            by_id["step_6"]["inputs"]["command"], MEASURED_COMMAND
        )
        self.assertEqual(
            metadata["suite_gate_completions"],
            {"fired": 1, "not_fired": 0},
        )

    def test_flag_on_non_suite_delta_merged_unchanged(self):
        os.environ[LOCALIZED_RECOVERY_ENABLED_ENV] = "1"
        candidate = _envelope(*_candidate(self.root))
        delta = _envelope(_bash_dict("step_6", SUITE_COMMAND))
        driver = _PlanDriver([candidate, delta])
        parse = _ParseScript(
            [
                _rejection(
                    "verify_command",
                    "node 'step_6' is not a test runner",
                    "step_6",
                ),
                ([], {}),
            ]
        )
        self._run(driver, parse)
        merged = json.loads(parse.texts[1])
        by_id = {n["id"]: n for n in merged["nodes"]}
        self.assertEqual(by_id["step_6"]["depends_on"], [])

    def test_flag_off_delta_path_is_byte_identical(self):
        # Flag off: no delta prompt is built, the second response is
        # a whole-plan re-emission judged verbatim, and no
        # delta_recovery metadata is stamped.
        candidate = _envelope(*_candidate(self.root))
        whole_plan = _envelope(_bash_dict("step_6", SUITE_COMMAND))
        driver = _PlanDriver([candidate, whole_plan])
        parse = _ParseScript(
            [
                _rejection("suite_placement", SUITE_MESSAGE, "step_6"),
                ([], {}),
            ]
        )
        _nodes, metadata = self._run(driver, parse)
        self.assertEqual(parse.texts[1], whole_plan)
        self.assertNotIn("delta_recovery", metadata)
        self.assertNotIn("suite_gate_completions", metadata)
        self.assertIn(
            "Return ONLY a corrected JSON object", driver.calls[1]
        )


if __name__ == "__main__":
    unittest.main()
