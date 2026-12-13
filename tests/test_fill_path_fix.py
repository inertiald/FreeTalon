"""Fill-path fix (2026-12-12): DECISIONS.md enumeration death.

Diagnosis from the raw artifacts (fixjudge runs 1-2 at 87ce820,
run-20261212T232138Z-8746ab / run-20261212T232836Z-bc5297): the
prose fill was neither truncated nor shingle-repetitive. The
model enumerated hypothetical silence entries (headings reached
42 and 53 by the chunk-8 prompt), returned done=false on every
one of 8 bounded chunks, and the fill then aborted the whole
plan discarding all assembled content. Completion was purely
model-discretionary, the total budget was 8x3000=24K chars, and
the chunk-8 prompt still promised a next turn that did not
exist.

These tests pin the mechanical completion: total budget,
final-chunk truth + force-complete, salvage instead of abort,
and repetition diagnosed as its own class on the fill parse
path (parity with the skeleton path).
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from freetalon.orchestrator.intake import LLMResponseError
from freetalon.orchestrator.lineage import drain_pending_lineage
from freetalon.orchestrator.models import PlanNode
from freetalon.orchestrator.planner import (
    _PROSE_CHUNK_MAX_COUNT,
    _PROSE_FILL_MAX_CHARS,
    _fill_node_payload,
)


def _node(target: Path) -> PlanNode:
    return PlanNode(
        id="node-6",
        objective="Write DECISIONS.md.",
        assigned_claw="scaffold",
        inputs={"file_path": str(target), "content_intent": "create"},
        criteria=[{"type": "file_exists", "path": str(target)}],
    )


def _entry_chunk(start: int, count: int = 6) -> str:
    parts = []
    for i in range(start, start + count):
        parts.append(
            f"## {i}. Hypothetical silence number {i}\n\n"
            f"**Question.** The contract does not specify point {i}.\n\n"
            f"**Decision.** Least surprising default for point {i}, "
            "losing no data.\n"
        )
    return json.dumps({"content": "\n".join(parts), "done": False})


class FillPathFixTests(unittest.TestCase):
    def setUp(self) -> None:
        drain_pending_lineage(lambda record: None)
        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name

    def tearDown(self) -> None:
        drain_pending_lineage(lambda record: None)
        self._tmp.cleanup()

    def _run_fill(self, target, responses):
        prompts, outcomes = [], []

        def fake_call(system, prompt, settings=None):
            prompts.append(prompt)
            return responses[min(len(prompts) - 1, len(responses) - 1)]

        with patch(
            "freetalon.orchestrator.planner.call_llm",
            side_effect=fake_call,
        ), patch(
            "freetalon.orchestrator.planner._record_planner_attempt",
            side_effect=lambda **kw: None,
        ), patch(
            "freetalon.orchestrator.planner.record_fill_outcome",
            side_effect=lambda **kw: outcomes.append(kw),
        ):
            try:
                candidate, attempts = _fill_node_payload(
                    _node(target),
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
                return prompts, outcomes, candidate, attempts, None
            except LLMResponseError as exc:
                return prompts, outcomes, None, 0, exc

    def test_enumeration_never_done_completes_within_budget(self):
        # The diagnosed mechanism, synthetic: endless numbered
        # hypothetical entries, done=false forever. The fill
        # must complete mechanically, inside the total budget,
        # without consuming all 8 chunks or aborting.
        target = Path(self.root) / "DECISIONS.md"
        responses = [_entry_chunk(1 + 6 * i) for i in range(20)]
        prompts, outcomes, candidate, _a, exc = self._run_fill(
            target, responses
        )
        self.assertIsNone(exc)
        self.assertIsNotNone(candidate)
        content = candidate["inputs"]["content"]
        self.assertLessEqual(len(content), _PROSE_FILL_MAX_CHARS)
        self.assertIn("## 1.", content)
        self.assertLess(len(prompts), _PROSE_CHUNK_MAX_COUNT + 1)
        # Salvage is named in the outcome record, not silent.
        accepted = [o for o in outcomes if o["outcome"] == "accepted"]
        self.assertTrue(accepted)
        self.assertTrue(
            any("salvage-completed" in e for e in accepted[-1]["errors"])
        )
        # The prompt states the total budget up front.
        self.assertIn(str(_PROSE_FILL_MAX_CHARS), prompts[0])

    def test_final_chunk_prompt_tells_the_truth(self):
        target = Path(self.root) / "DECISIONS.md"
        tiny = json.dumps({"content": "- entry.\n", "done": False})
        prompts, _o, candidate, _a, exc = self._run_fill(target, [tiny])
        self.assertIsNone(exc)
        self.assertIsNotNone(candidate)
        self.assertEqual(len(prompts), _PROSE_CHUNK_MAX_COUNT)
        self.assertIn("FINAL CHUNK", prompts[-1])
        self.assertIn("NO next chunk", prompts[-1])
        self.assertNotIn("next chunk turn will continue", prompts[-1])

    def test_repetitive_chunk_diagnosed_as_its_own_class(self):
        # Fill-path parity: a loopy unparseable chunk response is
        # named response_repetitive (before truncation), spends
        # one chunk attempt with compact feedback, and a clean
        # retry lands the file.
        target = Path(self.root) / "DECISIONS.md"
        loopy = (
            '{"content": "'
            + ("The same decision restated again and again. " * 120)
        )
        good = json.dumps(
            {"content": "# Decisions\n\n- position: pinned.\n",
             "done": True}
        )
        prompts, _o, candidate, attempts, exc = self._run_fill(
            target, [loopy, good]
        )
        self.assertIsNone(exc)
        self.assertIsNotNone(candidate)
        self.assertEqual(attempts, 2)
        self.assertIn("response_repetitive", prompts[1])
        self.assertIn("position: pinned", candidate["inputs"]["content"])

    def test_model_signalled_done_over_budget_is_not_truncated(self):
        # A complete file the model itself finished, even past
        # the budget trigger, is kept whole: the budget binds
        # forced completion, not legitimate completion.
        target = Path(self.root) / "DECISIONS.md"
        chunk = "## Entry\n\n" + ("decision text. " * 170) + "\n"
        responses = [
            json.dumps({"content": chunk, "done": False}),
            json.dumps({"content": chunk, "done": False}),
            json.dumps({"content": chunk, "done": False}),
            json.dumps({"content": chunk, "done": False}),
            json.dumps({"content": chunk, "done": True}),
        ]
        _p, _o, candidate, _a, exc = self._run_fill(target, responses)
        self.assertIsNone(exc)
        self.assertIsNotNone(candidate)
        # The done signal arrives on the chunk that crosses the
        # either way the content is whole chunks, never cut
        # mid-entry by the forced-completion truncation.
        content = candidate["inputs"]["content"]
        self.assertTrue(content.rstrip().endswith("decision text."))


if __name__ == "__main__":
    unittest.main()
