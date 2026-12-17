"""QUEUE #179: re-plan success slice -- caps stated up front.

Fixtures are shaped from the actual degenerate records read in the
discovery (planner_attempts.jsonl, 990f481 batch runs 13-18,
2026-12-16):

- every degenerate re-plan skeleton (51,263-80,043 chars, 73-99%
  shingles, done_reason=length) contained exactly ONE node: the
  step_1 hypothesis string never closed, and inside it the model
  wrote a rule-by-rule self-audit monologue ("The node does not
  use a criterion command that is a single-line echo ... This is
  correct. The node's hypothesis is a one-liner, as required ..."),
  worst shingle first at char 480-7,718;
- the re-plan skeleton prompt (27,791-27,879 chars) was the only
  planner prompt with NO FIELD LENGTHS paragraph, while the
  validator caps objective/hypothesis at 400 chars
  (_PROSE_FIELD_CAPS) -- a cap the model only learned after a
  field_too_long rejection, which never fires when the string
  never closes;
- the initial skeleton prompt in the same runs, which states the
  caps up front, accepted at 3,123-3,207 chars.

The slice: _build_skeleton_prompt in _replan_from_brief now states
the FIELD LENGTHS caps (the shared _prose_caps_contract_text())
before the first attempt, with the anti-justification sentence
naming the observed self-audit shape. These tests pin that the
first re-plan prompt carries the caps, that the caps text equals
the validator's contract text, and that a healthy-scale response
(short hypothesis, at the accepted records' scale) is accepted
through replan_from_brief in exactly one call.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from freetalon.orchestrator import planner as planner_module
from freetalon.orchestrator.intake import LLMSettings
from freetalon.orchestrator.planner import (
    _PROSE_FIELD_CAPS,
    _prose_caps_contract_text,
    _response_repetition_detail,
)

SETTINGS = LLMSettings(
    backend="ollama", base_url="http://localhost:11434", model="test"
)

# The run-13 degenerate shape, verbatim phrases: a single node whose
# hypothesis becomes a rule-by-rule self-audit and never closes.
DEGENERATE_SELF_AUDIT = (
    '{"nodes": [{"id": "step_1", "objective": "Run the existing '
    'notes change-request test module with unittest to verify the '
    'implementation", "hypothesis": "The test module exists and can '
    "be run with unittest instead of pytest. The node does not use "
    "a criterion command that is a single-line echo. The node does "
    "not use a criterion command that is a whole-file rewrite. This "
    "is correct. The node's hypothesis is a one-liner, as required. "
    "This is correct. The node's acceptance is not present, as the "
    "rules say to use criteria. This is correct. "
    * 120
)

# Healthy control at the accepted records' scale: one verification
# node, hypothesis a single short sentence (as run 18 attempt 1's
# accepted-shape skeleton began, and as the initial skeletons in
# the same runs were accepted at 3.1-3.2k chars overall).
VALID = json.dumps(
    {
        "nodes": [
            {
                "id": "step_1",
                "objective": "Run the notes change-request tests with unittest",
                "hypothesis": "The tests pass under stdlib unittest, "
                "which the venv provides, unlike pytest.",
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


class DegenerateFixtureTests(unittest.TestCase):
    def test_self_audit_fixture_is_flagged(self) -> None:
        self.assertGreater(len(DEGENERATE_SELF_AUDIT), 30_000)
        detail = _response_repetition_detail(DEGENERATE_SELF_AUDIT)
        self.assertIsNotNone(detail)
        self.assertIn("shingles repeat", detail)

    def test_healthy_control_is_not_flagged(self) -> None:
        self.assertIsNone(_response_repetition_detail(VALID))
        node = json.loads(VALID)["nodes"][0]
        self.assertLessEqual(
            len(node["hypothesis"]), _PROSE_FIELD_CAPS["hypothesis"]
        )
        self.assertLessEqual(
            len(node["objective"]), _PROSE_FIELD_CAPS["objective"]
        )


class ReplanPromptCapsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def _brief(self):
        # Shaped like the 990f481 runs' briefs: a verification-only
        # delta against already-implemented work, failing tests
        # named, no spec files in the temp root.
        return {
            "goal": {"objective": "Verify the notes change request."},
            "plan_id": "p1",
            "plan_version": 2,
            "failed_nodes": [],
            "failing_tests": [
                "test_notes.NotesChangeTests.test_filter_by_tag"
            ],
            "measurements": [],
            "memory": [],
            "remaining_budget": {},
            "workspace": str(self.root),
        }

    def _capture(self, responses):
        calls = []

        def fake_call_llm(system_prompt, user_prompt, settings=None):
            calls.append(user_prompt)
            index = min(len(calls) - 1, len(responses) - 1)
            return responses[index]

        with mock.patch.object(planner_module, "call_llm", fake_call_llm):
            nodes = planner_module.replan_from_brief(
                self._brief(), settings=SETTINGS, repo_root=self.root
            )
        return calls, nodes

    def test_first_replan_prompt_states_the_caps(self) -> None:
        calls, nodes = self._capture([VALID])
        self.assertEqual(len(nodes), 1)
        self.assertEqual(len(calls), 1)
        prompt = calls[0]
        self.assertIn("FIELD LENGTHS (hard limits)", prompt)
        # The exact shared contract text: prompt caps == validator caps.
        self.assertIn(_prose_caps_contract_text(), prompt)
        self.assertIn(
            f"at most {_PROSE_FIELD_CAPS['objective']} characters", prompt
        )
        # The anti-justification sentence names the observed shape.
        self.assertIn("rule-by-rule", prompt)
        self.assertIn("self-audit", prompt)
        # Caps are stated BEFORE the output marker, on attempt 1 --
        # not only inside a repair prompt after a rejection.
        self.assertLess(
            prompt.index("FIELD LENGTHS"), prompt.index("JSON Output:")
        )

    def test_caps_paragraph_is_the_only_prompt_growth(self) -> None:
        # The slice adds one paragraph and removes nothing: every
        # pre-existing re-plan prompt section still renders.
        calls, _nodes = self._capture([VALID])
        prompt = calls[0]
        for section in (
            "REPO CONTEXT",
            "Re-plan brief:",
            "NODE SHAPE",
            "Produce a NEW delta plan DAG",
            "SPLIT EMISSION",
            "JSON Output:",
        ):
            self.assertIn(section, prompt)


if __name__ == "__main__":
    unittest.main()
