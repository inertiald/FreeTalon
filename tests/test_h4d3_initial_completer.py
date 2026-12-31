"""H4-D3: unittest-module completer on the initial planning call.

H4 draw-2 diagnosis (stewbert/tracking/
h4-draw2-diagnosis-2026-12-31.md, section 2): task p2 died in
planning in BOTH draws over an invented unittest module, and the
deterministic completer (_complete_unittest_module_delta) saved
neither draw, for two stacked reasons:

  * Draw 1 (bad module freetalon.vinylshelf.tests.test_vinylshelf)
    stem-pairs with the grounded tests.test_vinylshelf today, but
    the completer was never consulted on the initial planning
    call -- its whole-plan consultation in _call_llm_with_repair
    was gated to attempt_phase == "replan_skeleton" (the delta
    callsite is the only other one).
  * Draw 2 (bad module freetalon.vinylshelf.tests) defeats
    stem-pairing anyway: its final dotted segment is the bare
    package segment "tests", whose stem tokens (["tests"]) share
    no contiguous token match with the grounded candidate's stem
    (tests.test_vinylshelf -> ["vinylshelf"]).

The slice: (a) the whole-plan consultation in
_call_llm_with_repair also fires on the initial planning call
(attempt_phase "plan_skeleton" / "plan"), under the same
localized-recovery flag discipline as the re-plan consultation;
(b) _unittest_module_stem_pair treats a bad module whose final
segment is a bare "tests"/"test" package segment by pairing on
the segment BEFORE it (the package name the model prefixed),
so freetalon.vinylshelf.tests pairs with tests.test_vinylshelf
-- and with nothing else: an unrelated grounded module still
does not pair, and two pairing candidates still refuse the
completion whole (all-or-nothing discipline unchanged).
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

DRAW2_BAD = "freetalon.vinylshelf.tests"
DRAW1_BAD = "freetalon.vinylshelf.tests.test_vinylshelf"
GROUNDED = "tests.test_vinylshelf"


def _write_dict(node_id, target):
    return {
        "id": node_id,
        "objective": f"Write {node_id}",
        "depends_on": [],
        "assigned_claw": "scaffold",
        "inputs": {"file_path": target, "content_intent": "create"},
        "outputs": [target],
        "acceptance": ["The file exists."],
        "criteria": [{"type": "file_exists", "path": target}],
        "error": None,
    }


def _bash_dict(node_id, command, depends_on=None):
    return {
        "id": node_id,
        "objective": f"Run {node_id}",
        "depends_on": list(depends_on or []),
        "assigned_claw": "bash",
        "inputs": {"command": command},
        "outputs": [],
        "acceptance": ["The check passes."],
        "criteria": [{"type": "exit_code", "equals": 0}],
        "error": None,
    }


def _p2_candidate(bad_module):
    """The p2 shape: step_3 writes the plan's own test file,
    step_4 runs the invented module (diagnosis section 2)."""
    return [
        _write_dict("step_3", "tests/test_vinylshelf.py"),
        _bash_dict(
            "step_4",
            f"python -m unittest {bad_module}",
            depends_on=["step_3"],
        ),
    ]


def _to_plan_nodes(dicts):
    return [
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
        for item in dicts
    ]


def _genuine_record(candidate, root, node_id="step_4"):
    nodes = _to_plan_nodes(candidate)
    errors = planner_module._unittest_module_errors(nodes, root)
    assert len(errors) == 1, errors
    return (
        planner_module.PlanError(
            code="unittest_module", message=errors[0], node_id=node_id
        ),
        errors[0],
    )



def _vinylshelf_tree(root: Path) -> None:
    (root / "freetalon" / "vinylshelf").mkdir(parents=True)
    (root / "freetalon" / "__init__.py").write_text("")
    (root / "freetalon" / "vinylshelf" / "__init__.py").write_text("")
    (root / "freetalon" / "vinylshelf" / "store.py").write_text("x = 1\n")

class _FixtureCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "tests").mkdir()
        _vinylshelf_tree(self.root)

    def tearDown(self):
        self._tmp.cleanup()


class TestBareTestsStemPairing(_FixtureCase):
    def test_draw2_bare_tests_segment_pairs(self):
        self.assertTrue(
            planner_module._unittest_module_stem_pair(DRAW2_BAD, GROUNDED)
        )

    def test_bare_test_segment_pairs(self):
        self.assertTrue(
            planner_module._unittest_module_stem_pair(
                "freetalon.vinylshelf.test", GROUNDED
            )
        )

    def test_bare_tests_segment_does_not_pair_unrelated(self):
        self.assertFalse(
            planner_module._unittest_module_stem_pair(
                DRAW2_BAD, "tests.test_other"
            )
        )

    def test_package_name_must_match(self):
        # The segment before "tests" is the package name; a
        # different package does not pair with vinylshelf's test.
        self.assertFalse(
            planner_module._unittest_module_stem_pair(
                "freetalon.reefstock.tests", GROUNDED
            )
        )

    def test_lone_tests_module_does_not_pair(self):
        self.assertFalse(
            planner_module._unittest_module_stem_pair("tests", GROUNDED)
        )

    def test_draw1_full_path_still_pairs(self):
        self.assertTrue(
            planner_module._unittest_module_stem_pair(DRAW1_BAD, GROUNDED)
        )


class TestP2CompleterShapes(_FixtureCase):
    def test_draw2_candidate_completes(self):
        candidate = _p2_candidate(DRAW2_BAD)
        record, message = _genuine_record(candidate, self.root)
        self.assertIn(GROUNDED, message)
        records = planner_module._complete_unittest_module_delta(
            candidate, [record], repo_root=self.root
        )
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["node"], "step_4")
        self.assertEqual(records[0]["module"], DRAW2_BAD)
        self.assertEqual(records[0]["replacement"], GROUNDED)
        completed = next(n for n in candidate if n["id"] == "step_4")
        self.assertEqual(
            completed["inputs"]["command"],
            f"python -m unittest {GROUNDED}",
        )
        self.assertEqual(
            planner_module._unittest_module_errors(
                _to_plan_nodes(candidate), self.root
            ),
            [],
        )

    def test_draw1_candidate_completes(self):
        candidate = _p2_candidate(DRAW1_BAD)
        record, _message = _genuine_record(candidate, self.root)
        records = planner_module._complete_unittest_module_delta(
            candidate, [record], repo_root=self.root
        )
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["replacement"], GROUNDED)
        completed = next(n for n in candidate if n["id"] == "step_4")
        self.assertEqual(
            completed["inputs"]["command"],
            f"python -m unittest {GROUNDED}",
        )

    def test_draw2_ambiguous_candidates_refuse_whole(self):
        # Two grounded modules both stem-pair with the bare-tests
        # shape: the all-or-nothing discipline refuses, and the
        # candidate stands byte-identical.
        candidate = [
            _write_dict("step_2", "tests/test_vinylshelf_extra.py"),
            _write_dict("step_3", "tests/test_vinylshelf.py"),
            _bash_dict(
                "step_4",
                f"python -m unittest {DRAW2_BAD}",
                depends_on=["step_3"],
            ),
        ]
        record, _message = _genuine_record(candidate, self.root)
        before = copy.deepcopy(candidate)
        records = planner_module._complete_unittest_module_delta(
            candidate, [record], repo_root=self.root
        )
        self.assertEqual(records, [])
        self.assertEqual(candidate, before)


# ---------------------------------------------------------------------------
# Loop-level wiring: the initial planning call consults the
# completer (mocked LLM + parse, the established pattern from
# tests/test_replan_completion_reach.py).
# ---------------------------------------------------------------------------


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
        if callable(outcome):
            return outcome(response_text)
        return outcome


def _identity_pass2(text, **kwargs):
    return text, {"calls": 0, "fields_filled": 0, "nodes_completed": 0}


class TestInitialCallConsultation(unittest.TestCase):
    def setUp(self):
        self.addCleanup(
            planner_module.drain_pending_planner_attempts,
            lambda record: None,
        )
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "tests").mkdir()
        _vinylshelf_tree(self.root)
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
                goal_text="Add the vinylshelf endpoint",
                **kwargs,
            )

    def test_initial_call_completes_draw2_shape(self):
        os.environ[LOCALIZED_RECOVERY_ENABLED_ENV] = "1"
        candidate = _p2_candidate(DRAW2_BAD)
        _record, message = _genuine_record(candidate, self.root)
        driver = _PlanDriver([_envelope(*candidate)])
        parse = _ParseScript(
            [
                _rejection("unittest_module", message, "step_4"),
                ([], {}),
            ]
        )
        _nodes_out, metadata = self._run(
            driver, parse, attempt_phase="plan_skeleton", skeleton=True
        )
        # Accepted from the FIRST emission: the machine repaired
        # the candidate and the model was never re-asked.
        self.assertEqual(len(driver.calls), 1)
        self.assertEqual(len(parse.texts), 2)
        self.assertIn(GROUNDED, parse.texts[1])
        self.assertNotIn(DRAW2_BAD, parse.texts[1])
        self.assertEqual(
            metadata["unittest_module_completions"],
            {"fired": 1, "not_fired": 0},
        )

    def test_initial_call_completes_draw1_shape(self):
        os.environ[LOCALIZED_RECOVERY_ENABLED_ENV] = "1"
        candidate = _p2_candidate(DRAW1_BAD)
        _record, message = _genuine_record(candidate, self.root)
        driver = _PlanDriver([_envelope(*candidate)])
        parse = _ParseScript(
            [
                _rejection("unittest_module", message, "step_4"),
                ([], {}),
            ]
        )
        _nodes_out, metadata = self._run(
            driver, parse, attempt_phase="plan_skeleton", skeleton=True
        )
        self.assertEqual(len(driver.calls), 1)
        self.assertEqual(len(parse.texts), 2)
        self.assertIn(GROUNDED, parse.texts[1])
        self.assertNotIn(DRAW1_BAD, parse.texts[1])
        self.assertEqual(
            metadata["unittest_module_completions"],
            {"fired": 1, "not_fired": 0},
        )

    def test_initial_call_flag_off_consults_nothing(self):
        # Flag off: no ledger, no consultation -- the candidate is
        # rejected and the model is re-asked, exactly as before.
        candidate = _p2_candidate(DRAW2_BAD)
        _record, message = _genuine_record(candidate, self.root)
        driver = _PlanDriver([_envelope(*candidate)])
        parse = _ParseScript(
            [
                _rejection("unittest_module", message, "step_4"),
                _rejection("unittest_module", message, "step_4"),
                ([], {}),
            ]
        )
        _nodes_out, metadata = self._run(
            driver, parse, attempt_phase="plan_skeleton", skeleton=True
        )
        self.assertEqual(len(driver.calls), 3)
        self.assertNotIn("unittest_module_completions", metadata)


if __name__ == "__main__":
    unittest.main()
