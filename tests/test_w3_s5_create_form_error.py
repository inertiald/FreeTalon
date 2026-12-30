"""QUEUE W W3-S5: fill form-error is not a stall.

Diagnosis (queue-w-w3-invented-files-diagnosis-2026-12-29, h3-t1
draw 2): a content fill for a node whose declared intent is
'create' emitted scoped edits for 'tests/test_usageledger_server.py',
which does not exist yet. The existence check fired correctly at
fill time ("scoped edits change an existing file; to create a new
file, scaffold its full 'content' instead, without 'edits'"), but
the fill's form error was treated as a stall: the fill emitted the
edits form twice with a materially identical delta, the stall
detector closed the fill, and chunked emission aborted before
execution.

W3-S5:
- in _filled_candidate_errors, an edits-on-nonexistent rejection
  that is the candidate's SOLE error for a 'create'-intent node is
  a form error carrying dedicated steering (the
  CREATE_FORM_ERROR_STEERING marker naming the scaffold-'content'
  fix);
- in the fill loop's stall fingerprinting, that form error's
  fingerprint is excluded from the materially-identical stall
  count for one retry, so the fill gets one genuinely re-steered
  attempt instead of dying as a repetition stall. A second
  identical form error counts normally.
"""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from freetalon.orchestrator.intake import LLMResponseError
from freetalon.orchestrator.lineage import drain_pending_lineage
from freetalon.orchestrator.models import PlanNode
from freetalon.orchestrator.planner import (
    CREATE_FORM_ERROR_STEERING,
    _filled_candidate_errors,
    _fill_node_payload,
    _is_create_edits_on_nonexistent_errors,
)
from freetalon.orchestrator.stagnation import StalledFillError

GOAL = "Create the usageledger server test module."

EDITS_PAYLOAD = json.dumps(
    {"edits": [{"search": "import os\n", "replace": "import os\nimport sys\n"}]}
)


def _edits_candidate(target: Path, intent: str | None = "create") -> dict:
    inputs: dict = {
        "file_path": str(target),
        "edits": [{"search": "import os\n", "replace": "import os\nimport sys\n"}],
    }
    if intent is not None:
        inputs["content_intent"] = intent
    return {
        "id": "node-6",
        "objective": f"Write {target.name}",
        "depends_on": [],
        "assigned_claw": "scaffold",
        "inputs": inputs,
        "outputs": [str(target)],
        "criteria": [{"type": "file_exists", "path": str(target)}],
    }


class CreateFormErrorUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "tests").mkdir()
        self.target = self.root / "tests" / "test_usageledger_server.py"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_create_edits_on_nonexistent_is_sole_form_error(self) -> None:
        errors = _filled_candidate_errors(
            _edits_candidate(self.target), [], self.root, GOAL
        )
        self.assertEqual(len(errors), 1, errors)
        self.assertIn("has scoped edits for", errors[0])
        self.assertIn("which does not exist", errors[0])
        self.assertIn(CREATE_FORM_ERROR_STEERING, errors[0])
        self.assertIn("scaffold its full 'content' instead", errors[0])
        self.assertIn("without 'edits'", errors[0])
        self.assertTrue(
            _is_create_edits_on_nonexistent_errors(errors, "create")
        )

    def test_create_intent_passed_explicitly_also_marks(self) -> None:
        candidate = _edits_candidate(self.target, intent=None)
        errors = _filled_candidate_errors(
            candidate, [], self.root, GOAL, intent="create"
        )
        self.assertEqual(len(errors), 1, errors)
        self.assertIn(CREATE_FORM_ERROR_STEERING, errors[0])

    def test_edit_intent_edits_on_nonexistent_is_not_form_error(self) -> None:
        errors = _filled_candidate_errors(
            _edits_candidate(self.target, intent="edit"), [], self.root, GOAL
        )
        self.assertEqual(len(errors), 1, errors)
        self.assertIn("has scoped edits for", errors[0])
        self.assertNotIn(CREATE_FORM_ERROR_STEERING, errors[0])
        self.assertFalse(
            _is_create_edits_on_nonexistent_errors(errors, "edit")
        )

    def test_predicate_requires_sole_error(self) -> None:
        errors = _filled_candidate_errors(
            _edits_candidate(self.target), [], self.root, GOAL
        )
        self.assertFalse(
            _is_create_edits_on_nonexistent_errors(
                errors + ["some other error"], "create"
            )
        )
        self.assertFalse(
            _is_create_edits_on_nonexistent_errors([], "create")
        )

    def test_create_with_content_is_accepted(self) -> None:
        candidate = _edits_candidate(self.target)
        candidate["inputs"] = {
            "file_path": str(self.target),
            "content": '"""Server tests."""\n\nVALUE = 1\n',
            "content_intent": "create",
        }
        errors = _filled_candidate_errors(candidate, [], self.root, GOAL)
        self.assertEqual(errors, [])


@contextlib.contextmanager
def _flag(value):
    with patch.dict(os.environ, {}, clear=False):
        os.environ.pop("FREETALON_FILL_STAGNATION_ENABLED", None)
        os.environ.pop("FREETALON_FILL_STAGNATION_LIMIT", None)
        if value is not None:
            os.environ["FREETALON_FILL_STAGNATION_ENABLED"] = value
        yield


def _node(target: Path) -> PlanNode:
    return PlanNode(
        id="node-6",
        objective="Create the server test module.",
        assigned_claw="scaffold",
        inputs={"file_path": str(target), "content_intent": "create"},
        criteria=[{"type": "file_exists", "path": str(target)}],
    )


class CreateFormErrorFillLoopTests(unittest.TestCase):
    def setUp(self) -> None:
        drain_pending_lineage(lambda record: None)
        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name
        self.target = Path(self.root) / "test_usageledger_server.py"
        self.node = _node(self.target)

    def tearDown(self) -> None:
        drain_pending_lineage(lambda record: None)
        self._tmp.cleanup()

    def _run_fill(self, responses):
        prompts: list[str] = []
        records: list[dict] = []

        def fake_call(system, prompt, settings=None):
            prompts.append(prompt)
            return responses[min(len(prompts) - 1, len(responses) - 1)]

        def fake_record(**kwargs):
            records.append(kwargs)

        with patch(
            "freetalon.orchestrator.planner.call_llm",
            side_effect=fake_call,
        ), patch(
            "freetalon.orchestrator.planner._record_planner_attempt",
            side_effect=fake_record,
        ):
            try:
                _fill_node_payload(
                    self.node,
                    "create",
                    settings=None,
                    skeleton_json="[]",
                    obligations="",
                    spec_section="",
                    inventory_section="",
                    existing_source=None,
                    prior_dicts=[],
                    repo_root=self.root,
                    goal_text="goal",
                    attempt_phase="content_fill",
                )
            except LLMResponseError as exc:
                return prompts, records, exc
        raise AssertionError("fill unexpectedly succeeded")

    def test_form_error_gets_one_resteered_retry_before_stall(self) -> None:
        # Attempts 1-2: the edits payload is a shape defect for a
        # create node; the second identical shape defect stalls the
        # whole_file strategy and the fill switches to the edits
        # strategy (BACKLOG #164). Attempts 3-5: the same edits
        # payload now reaches fill validation and is rejected solely
        # with the edits-on-nonexistent form error. Without W3-S5
        # the second identical form error (attempt 4) would reach
        # the stall cap; with W3-S5 the first form error is excluded
        # from the stall count for one retry, so the stall fires
        # only at attempt 5 -- and the retry prompt (attempt 4)
        # carries the dedicated form-error steering.
        with _flag("1"):
            prompts, records, exc = self._run_fill([EDITS_PAYLOAD])
        self.assertEqual(len(prompts), 5)
        self.assertIsInstance(exc, StalledFillError)
        self.assertIn(CREATE_FORM_ERROR_STEERING, prompts[3])
        outcomes = [r["outcome"] for r in records]
        self.assertEqual(
            outcomes,
            ["rejected", "stalled", "rejected", "rejected", "stalled"],
        )
        form_notes = records[2].get("fill_notes") or ()
        self.assertTrue(
            any("w3_s5_create_form_retry" in n for n in form_notes),
            form_notes,
        )


if __name__ == "__main__":
    unittest.main()
