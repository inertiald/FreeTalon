"""Unittest-module delta completion (2026-12-23, M2 next slice).

Run-104 diagnosis (stewbert/tracking/
run104-planning-stall-diagnosis-2026-12-23.md): at d2ee4ee, Task B
run 104's skeleton was rejected 3/3 attempts with exactly one
error, code unittest_module, on step_5 -- the plan wrote
tests/test_change_request.py (step_4) but step_5 ran
"./.venv/bin/python -m unittest -v tests.test_notes_change_request",
an invented module. The rejection text itself names the grounded
replacement (tests.test_change_request), yet both delta repairs
refilled step_5's command byte-identically and the (correct) stall
detector closed the call in 67.3s with zero execution. The
suite_placement family got a deterministic delta completion for
the identical byte-identical-refill pathology
(_complete_suite_gate_depends_on); unittest_module had none.

The slice: when a planning delta's SOLE rejection is
unittest_module and the validator identifies exactly one grounded
replacement module (the plan's own single declared test file),
rewrite the flagged node's module argument deterministically
instead of asking the model to refill it. Every other shape
stands unchanged: multi-error rejections, zero or multiple
grounded replacements, criterion-command modules, discovery
start directories. The stagnation limit is NOT raised and the
S1 widening (d2ee4ee) is NOT reverted -- the detector was right;
the completion removes the dead repair loop it was detecting.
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

RUN104_COMMAND = (
    "./.venv/bin/python -m unittest -v tests.test_notes_change_request"
)
RUN104_COMPLETED_COMMAND = (
    "./.venv/bin/python -m unittest -v tests.test_change_request"
)


def _write_dict(node_id, target, depends_on=None):
    return {
        "id": node_id,
        "objective": f"Write {node_id}",
        "depends_on": list(depends_on or []),
        "assigned_claw": "scaffold",
        "inputs": {"file_path": target, "content_intent": "create"},
        "outputs": [target],
        "acceptance": ["The file exists."],
        "criteria": [{"type": "file_exists", "path": target}],
        "error": None,
    }


def _bash_dict(node_id, command, depends_on=None, criteria=None):
    return {
        "id": node_id,
        "objective": f"Run {node_id}",
        "depends_on": list(depends_on or []),
        "assigned_claw": "bash",
        "inputs": {"command": command},
        "outputs": [],
        "acceptance": ["The check passes."],
        "criteria": criteria
        if criteria is not None
        else [{"type": "exit_code", "equals": 0}],
        "error": None,
    }


def _run104_candidate():
    """The run-104 shape: step_4 writes the plan's own test file,
    step_5 runs an invented module conflating it with the exam's
    test_notes module."""
    return [
        _write_dict("step_4", "tests/test_change_request.py"),
        _bash_dict("step_5", RUN104_COMMAND, depends_on=["step_4"]),
    ]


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


def _record(code, message, node_id):
    return planner_module.PlanError(
        code=code, message=message, node_id=node_id
    )


def _genuine_record(candidate, root):
    """The validator's own record for the candidate's rejection --
    message and node attribution exactly as _collect_plan_error_
    records emits them."""
    nodes = _to_plan_nodes(candidate)
    errors = planner_module._unittest_module_errors(nodes, root)
    assert len(errors) == 1, errors
    return _record("unittest_module", errors[0], "step_5"), errors[0]


class TestCompleteUnittestModuleDelta(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "tests").mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def test_sole_unittest_module_completed_and_revalidation_passes(self):
        candidate = [
            _write_dict("step_4", "tests/test_notes.py"),
            _bash_dict(
                "step_5",
                "python -m unittest tests.test_notes_old",
                depends_on=["step_4"],
            ),
        ]
        record, _message = _genuine_record(candidate, self.root)
        records = planner_module._complete_unittest_module_delta(
            candidate, [record], repo_root=self.root
        )
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["node"], "step_5")
        self.assertEqual(records[0]["module"], "tests.test_notes_old")
        self.assertEqual(records[0]["replacement"], "tests.test_notes")
        completed = next(n for n in candidate if n["id"] == "step_5")
        self.assertEqual(
            completed["inputs"]["command"],
            "python -m unittest tests.test_notes",
        )
        # Revalidation for this class passes.
        self.assertEqual(
            planner_module._unittest_module_errors(
                _to_plan_nodes(candidate), self.root
            ),
            [],
        )

    def test_run104_replay_completes_to_grounded_module(self):
        # Task (c): replay of run 104's preserved record shape --
        # step_5 runs tests.test_notes_change_request while the
        # plan writes tests/test_change_request.py.
        candidate = _run104_candidate()
        record, message = _genuine_record(candidate, self.root)
        self.assertIn("tests.test_change_request", message)
        records = planner_module._complete_unittest_module_delta(
            candidate, [record], repo_root=self.root
        )
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["node"], "step_5")
        self.assertEqual(
            records[0]["module"], "tests.test_notes_change_request"
        )
        self.assertEqual(
            records[0]["replacement"], "tests.test_change_request"
        )
        self.assertEqual(
            records[0]["from_command"], RUN104_COMMAND
        )
        completed = next(n for n in candidate if n["id"] == "step_5")
        self.assertEqual(
            completed["inputs"]["command"], RUN104_COMPLETED_COMMAND
        )
        self.assertEqual(
            planner_module._unittest_module_errors(
                _to_plan_nodes(candidate), self.root
            ),
            [],
        )

    def test_path_style_argument_rewritten_in_dotted_form(self):
        candidate = [
            _write_dict("step_4", "tests/test_change_request.py"),
            _bash_dict(
                "step_5",
                "python -m unittest tests/test_notes_change_request.py",
                depends_on=["step_4"],
            ),
        ]
        record, _message = _genuine_record(candidate, self.root)
        records = planner_module._complete_unittest_module_delta(
            candidate, [record], repo_root=self.root
        )
        self.assertEqual(len(records), 1)
        completed = next(n for n in candidate if n["id"] == "step_5")
        self.assertEqual(
            completed["inputs"]["command"],
            "python -m unittest tests.test_change_request",
        )

    def test_node_id_recovered_from_message(self):
        candidate = _run104_candidate()
        _record_full, message = _genuine_record(candidate, self.root)
        record = _record("unittest_module", message, None)
        records = planner_module._complete_unittest_module_delta(
            candidate, [record], repo_root=self.root
        )
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["node"], "step_5")

    def test_multi_error_rejection_unchanged(self):
        candidate = _run104_candidate()
        record, _message = _genuine_record(candidate, self.root)
        before = copy.deepcopy(candidate)
        records = planner_module._complete_unittest_module_delta(
            candidate,
            [
                record,
                _record(
                    "verify_command", "node 'step_5' bad", "step_5"
                ),
            ],
            repo_root=self.root,
        )
        self.assertEqual(records, [])
        self.assertEqual(candidate, before)

    def test_duplicate_unittest_module_records_complete_once(self):
        # W3-S1: the exactly-one-record condition is dropped for
        # the unittest_module code only; duplicate records naming
        # the same bad module dedupe to a single completion.
        candidate = _run104_candidate()
        record, _message = _genuine_record(candidate, self.root)
        records = planner_module._complete_unittest_module_delta(
            candidate, [record, record], repo_root=self.root
        )
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["node"], "step_5")
        completed = next(n for n in candidate if n["id"] == "step_5")
        self.assertEqual(
            completed["inputs"]["command"], RUN104_COMPLETED_COMMAND
        )

    def test_non_unittest_module_rejection_unchanged(self):
        candidate = _run104_candidate()
        before = copy.deepcopy(candidate)
        records = planner_module._complete_unittest_module_delta(
            candidate,
            [
                _record(
                    "verify_command",
                    "node 'step_5' is not a test runner",
                    "step_5",
                )
            ],
            repo_root=self.root,
        )
        self.assertEqual(records, [])
        self.assertEqual(candidate, before)

    def test_zero_grounded_replacements_unchanged(self):
        # The plan writes no test file of its own: the validator
        # identifies no grounded replacement, so nothing is
        # rewritten even under a sole unittest_module record.
        candidate = [
            _write_dict("step_4", "freetalon/notes/store.py"),
            _bash_dict(
                "step_5",
                "python -m unittest tests.test_change_request",
                depends_on=["step_4"],
            ),
        ]
        before = copy.deepcopy(candidate)
        record = _record(
            "unittest_module",
            "Planner node 'step_5' runs \"python -m unittest "
            "tests.test_change_request\"",
            "step_5",
        )
        records = planner_module._complete_unittest_module_delta(
            candidate, [record], repo_root=self.root
        )
        self.assertEqual(records, [])
        self.assertEqual(candidate, before)

    def test_multiple_grounded_replacements_unchanged(self):
        # Two plan-written test files: no single grounded
        # replacement exists, so the model repair path stands.
        candidate = [
            _write_dict("step_3", "tests/test_a.py"),
            _write_dict("step_4", "tests/test_b.py"),
            _bash_dict(
                "step_5",
                RUN104_COMMAND,
                depends_on=["step_3", "step_4"],
            ),
        ]
        before = copy.deepcopy(candidate)
        record = _record(
            "unittest_module",
            "Planner node 'step_5' runs \"python -m unittest "
            "tests.test_notes_change_request\"",
            "step_5",
        )
        records = planner_module._complete_unittest_module_delta(
            candidate, [record], repo_root=self.root
        )
        self.assertEqual(records, [])
        self.assertEqual(candidate, before)

    def test_criterion_command_module_stands(self):
        # The invented module rides a criterion command, not the
        # node's own command: outside this slice's shape.
        candidate = [
            _write_dict("step_4", "tests/test_change_request.py"),
            _bash_dict(
                "step_5",
                "true",
                depends_on=["step_4"],
                criteria=[
                    {
                        "type": "exit_code",
                        "equals": 0,
                        "command": RUN104_COMMAND,
                    }
                ],
            ),
        ]
        before = copy.deepcopy(candidate)
        record = _record(
            "unittest_module",
            "Planner node 'step_5' runs \"python -m unittest "
            "tests.test_notes_change_request\"",
            "step_5",
        )
        records = planner_module._complete_unittest_module_delta(
            candidate, [record], repo_root=self.root
        )
        self.assertEqual(records, [])
        self.assertEqual(candidate, before)

    def test_discovery_record_stands(self):
        # A unittest_module record about a discovery start
        # directory names no module argument to rewrite.
        candidate = [
            _write_dict("step_4", "tests/test_change_request.py"),
            _bash_dict(
                "step_5",
                "python -m unittest discover -s freetalon/notes/tests",
                depends_on=["step_4"],
            ),
        ]
        before = copy.deepcopy(candidate)
        record = _record(
            "unittest_module",
            "Planner node 'step_5' runs \"python -m unittest "
            "discover -s freetalon/notes/tests\"",
            "step_5",
        )
        records = planner_module._complete_unittest_module_delta(
            candidate, [record], repo_root=self.root
        )
        self.assertEqual(records, [])
        self.assertEqual(candidate, before)

    def test_already_grounded_command_stands(self):
        # A stale record against a command that already names the
        # grounded module: nothing to rewrite.
        candidate = [
            _write_dict("step_4", "tests/test_change_request.py"),
            _bash_dict(
                "step_5",
                RUN104_COMPLETED_COMMAND,
                depends_on=["step_4"],
            ),
        ]
        before = copy.deepcopy(candidate)
        record, _message = _genuine_record(
            _run104_candidate(), self.root
        )
        records = planner_module._complete_unittest_module_delta(
            candidate, [record], repo_root=self.root
        )
        self.assertEqual(records, [])
        self.assertEqual(candidate, before)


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
        (self.root / "tests").mkdir()
        self._saved = os.environ.pop(LOCALIZED_RECOVERY_ENABLED_ENV, None)
        self.addCleanup(self._restore_env)

    def tearDown(self):
        self._tmp.cleanup()

    def _restore_env(self):
        os.environ.pop(LOCALIZED_RECOVERY_ENABLED_ENV, None)
        if self._saved is not None:
            os.environ[LOCALIZED_RECOVERY_ENABLED_ENV] = self._saved

    def _run(self, driver, parse, **kwargs):
        kwargs.setdefault("repo_root", str(self.root))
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
                goal_text="Add the change-request endpoint",
                **kwargs,
            )


class TestUnittestModuleDeltaIntegration(_DeltaCase):
    def test_flag_on_run104_delta_merged_with_rewritten_module(self):
        os.environ[LOCALIZED_RECOVERY_ENABLED_ENV] = "1"
        candidate = _run104_candidate()
        _rec, message = _genuine_record(candidate, self.root)
        candidate_text = _envelope(*candidate)
        # The model's delta: step_5 restated, command byte-identical
        # -- the run-104 delta shape that stalled the call.
        delta = _envelope(
            _bash_dict("step_5", RUN104_COMMAND, depends_on=["step_4"])
        )
        driver = _PlanDriver([candidate_text, delta])
        parse = _ParseScript(
            [
                _rejection("unittest_module", message, "step_5"),
                ([], {}),
            ]
        )
        _nodes, metadata = self._run(driver, parse)
        merged = json.loads(parse.texts[1])
        by_id = {n["id"]: n for n in merged["nodes"]}
        self.assertEqual(
            by_id["step_5"]["inputs"]["command"],
            RUN104_COMPLETED_COMMAND,
        )
        # Locked nodes stand exactly as they stood.
        self.assertEqual(
            by_id["step_4"]["inputs"]["file_path"],
            "tests/test_change_request.py",
        )
        self.assertEqual(
            metadata["unittest_module_completions"],
            {"fired": 1, "not_fired": 0},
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

    def test_flag_on_non_unittest_delta_merged_unchanged(self):
        os.environ[LOCALIZED_RECOVERY_ENABLED_ENV] = "1"
        candidate = _run104_candidate()
        candidate_text = _envelope(*candidate)
        delta = _envelope(
            _bash_dict("step_5", RUN104_COMMAND, depends_on=["step_4"])
        )
        driver = _PlanDriver([candidate_text, delta])
        parse = _ParseScript(
            [
                _rejection(
                    "verify_command",
                    "node 'step_5' is not a test runner",
                    "step_5",
                ),
                ([], {}),
            ]
        )
        _nodes, metadata = self._run(driver, parse)
        merged = json.loads(parse.texts[1])
        by_id = {n["id"]: n for n in merged["nodes"]}
        self.assertEqual(
            by_id["step_5"]["inputs"]["command"], RUN104_COMMAND
        )
        self.assertEqual(
            metadata["unittest_module_completions"],
            {"fired": 0, "not_fired": 1},
        )

    def test_flag_off_delta_path_is_byte_identical(self):
        candidate = _run104_candidate()
        _rec, message = _genuine_record(candidate, self.root)
        candidate_text = _envelope(*candidate)
        whole_plan = _envelope(
            _bash_dict("step_5", RUN104_COMMAND, depends_on=["step_4"])
        )
        driver = _PlanDriver([candidate_text, whole_plan])
        parse = _ParseScript(
            [
                _rejection("unittest_module", message, "step_5"),
                ([], {}),
            ]
        )
        _nodes, metadata = self._run(driver, parse)
        self.assertEqual(parse.texts[1], whole_plan)
        self.assertNotIn("delta_recovery", metadata)
        self.assertNotIn("unittest_module_completions", metadata)


# ---------------------------------------------------------------------------
# W3-S1 (2026-12-29): multi-module stem-paired completion.
# The h3-t1 draw 1 shape: a re-plan skeleton whose verifier nodes
# run freetalon.usageledger.test_store / .test_server while the
# plan (this fragment plus accumulated writes) grounds
# tests.test_usageledger_store / tests.test_usageledger_server.
# ---------------------------------------------------------------------------

import re as _re


def _h3_candidate():
    return [
        _write_dict("step_1w", "tests/test_usageledger_store.py"),
        _write_dict("step_2w", "tests/test_usageledger_server.py"),
        _bash_dict(
            "step_1",
            "python -m unittest freetalon.usageledger.test_store",
            depends_on=["step_1w"],
        ),
        _bash_dict(
            "step_2",
            "python -m unittest freetalon.usageledger.test_server",
            depends_on=["step_2w"],
        ),
    ]


def _genuine_records(candidate, root):
    nodes = _to_plan_nodes(candidate)
    errors = planner_module._unittest_module_errors(nodes, root)
    records = []
    for err in errors:
        m = _re.search(r"Planner node '([^']+)'", err)
        assert m, err
        records.append(_record("unittest_module", err, m.group(1)))
    return records, errors


class TestCompleteUnittestModuleMulti(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "tests").mkdir()
        pkg = self.root / "freetalon" / "usageledger"
        pkg.mkdir(parents=True)
        (self.root / "freetalon" / "__init__.py").write_text("")
        (pkg / "__init__.py").write_text("")

    def tearDown(self):
        self._tmp.cleanup()

    def test_multi_module_two_nodes_completed(self):
        candidate = _h3_candidate()
        records_in, errors = _genuine_records(candidate, self.root)
        self.assertEqual(len(errors), 2, errors)
        records = planner_module._complete_unittest_module_delta(
            candidate, records_in, repo_root=self.root
        )
        self.assertEqual(len(records), 2)
        by_node = {r["node"]: r for r in records}
        self.assertEqual(
            by_node["step_1"]["replacement"], "tests.test_usageledger_store"
        )
        self.assertEqual(
            by_node["step_2"]["replacement"], "tests.test_usageledger_server"
        )
        cmds = {n["id"]: n["inputs"]["command"] for n in candidate if "command" in n.get("inputs", {})}
        self.assertEqual(cmds["step_1"], "python -m unittest tests.test_usageledger_store")
        self.assertEqual(cmds["step_2"], "python -m unittest tests.test_usageledger_server")
        self.assertEqual(
            planner_module._unittest_module_errors(_to_plan_nodes(candidate), self.root),
            [],
        )

    def test_multi_module_one_node_one_command_completed(self):
        candidate = [
            _write_dict("step_1w", "tests/test_usageledger_store.py"),
            _write_dict("step_2w", "tests/test_usageledger_server.py"),
            _bash_dict(
                "step_1",
                "python -m unittest freetalon.usageledger.test_store freetalon.usageledger.test_server",
                depends_on=["step_1w", "step_2w"],
            ),
        ]
        records_in, errors = _genuine_records(candidate, self.root)
        self.assertEqual(len(errors), 2, errors)
        records = planner_module._complete_unittest_module_delta(
            candidate, records_in, repo_root=self.root
        )
        self.assertEqual(len(records), 2)
        cmd = next(n for n in candidate if n["id"] == "step_1")["inputs"]["command"]
        self.assertEqual(
            cmd,
            "python -m unittest tests.test_usageledger_store tests.test_usageledger_server",
        )

    def test_multi_module_via_extra_written_replan_fragment(self):
        # Re-plan fragment declares no test writes itself; the
        # grounded modules arrive via extra_written (accumulated
        # writes from earlier plan versions).
        candidate = [
            _bash_dict("step_1", "python -m unittest freetalon.usageledger.test_store"),
            _bash_dict("step_2", "python -m unittest freetalon.usageledger.test_server"),
        ]
        extra = ["tests/test_usageledger_store.py", "tests/test_usageledger_server.py"]
        nodes = _to_plan_nodes(candidate)
        errors = planner_module._unittest_module_errors(nodes, self.root, extra_written=extra)
        self.assertEqual(len(errors), 2, errors)
        records_in = []
        for err in errors:
            m = _re.search(r"Planner node '([^']+)'", err)
            records_in.append(_record("unittest_module", err, m.group(1)))
        records = planner_module._complete_unittest_module_delta(
            candidate, records_in, repo_root=self.root, extra_written=extra
        )
        self.assertEqual(len(records), 2)

    def test_ambiguous_stem_pairing_unchanged(self):
        candidate = [
            _write_dict("step_1w", "tests/test_usageledger_store.py"),
            _write_dict("step_2w", "tests/test_other_store.py"),
            _bash_dict(
                "step_1",
                "python -m unittest freetalon.usageledger.test_store",
                depends_on=["step_1w", "step_2w"],
            ),
        ]
        records_in, errors = _genuine_records(candidate, self.root)
        self.assertEqual(len(errors), 1, errors)
        before = copy.deepcopy(candidate)
        records = planner_module._complete_unittest_module_delta(
            candidate, records_in, repo_root=self.root
        )
        self.assertEqual(records, [])
        self.assertEqual(candidate, before)

    def test_ungrounded_bad_module_unchanged(self):
        candidate = _h3_candidate()
        candidate.append(
            _bash_dict("step_3", "python -m unittest freetalon.usageledger.test_billing")
        )
        records_in, errors = _genuine_records(candidate, self.root)
        self.assertEqual(len(errors), 3, errors)
        before = copy.deepcopy(candidate)
        records = planner_module._complete_unittest_module_delta(
            candidate, records_in, repo_root=self.root
        )
        self.assertEqual(records, [])
        self.assertEqual(candidate, before)

    def test_candidate_reused_by_two_bad_modules_unchanged(self):
        candidate = [
            _write_dict("step_1w", "tests/test_usageledger_store.py"),
            _bash_dict("step_1", "python -m unittest freetalon.usageledger.test_store"),
            _bash_dict("step_2", "python -m unittest tests.test_store"),
        ]
        records_in, errors = _genuine_records(candidate, self.root)
        self.assertEqual(len(errors), 2, errors)
        before = copy.deepcopy(candidate)
        records = planner_module._complete_unittest_module_delta(
            candidate, records_in, repo_root=self.root
        )
        self.assertEqual(records, [])
        self.assertEqual(candidate, before)

    def test_multi_with_non_unittest_record_unchanged(self):
        candidate = _h3_candidate()
        records_in, _errors = _genuine_records(candidate, self.root)
        records_in.append(_record("clause_coverage", "clause x uncovered", "step_1"))
        before = copy.deepcopy(candidate)
        records = planner_module._complete_unittest_module_delta(
            candidate, records_in, repo_root=self.root
        )
        self.assertEqual(records, [])
        self.assertEqual(candidate, before)


class TestMultiModuleReplanConsultation(_DeltaCase):
    def setUp(self):
        super().setUp()
        (self.root / "tests").mkdir(exist_ok=True)
        pkg = self.root / "freetalon" / "usageledger"
        pkg.mkdir(parents=True, exist_ok=True)
        (self.root / "freetalon" / "__init__.py").write_text("")
        (pkg / "__init__.py").write_text("")

    def test_replan_skeleton_multi_module_completed(self):
        os.environ[LOCALIZED_RECOVERY_ENABLED_ENV] = "1"
        candidate = _h3_candidate()
        records_in, _errors = _genuine_records(candidate, self.root)
        candidate_text = _envelope(*candidate)
        driver = _PlanDriver([candidate_text])
        outcomes = [
            planner_module._attach_plan_errors(
                LLMResponseError("rejected"), records_in
            ),
            ([], {}),
        ]
        parse = _ParseScript(outcomes)
        _nodes, metadata = self._run(
            driver, parse, attempt_phase="replan_skeleton"
        )
        self.assertEqual(len(driver.calls), 1)
        self.assertEqual(len(parse.texts), 2)
        self.assertIn("tests.test_usageledger_store", parse.texts[1])
        self.assertIn("tests.test_usageledger_server", parse.texts[1])
        self.assertNotIn("freetalon.usageledger.test_store", parse.texts[1])
        self.assertNotIn("freetalon.usageledger.test_server", parse.texts[1])
        self.assertEqual(
            metadata["unittest_module_completions"], {"fired": 2, "not_fired": 0}
        )


if __name__ == "__main__":
    unittest.main()
