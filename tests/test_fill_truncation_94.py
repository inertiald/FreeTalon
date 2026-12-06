"""BACKLOG #94: content-fill stall on DECISIONS.md (truncation).

Diagnosis (preserved artifacts, r2-02-waitlist postfix run at
6c1d169, driver log holdout-r2-02-waitlist-run1-driver.log):

- node-5's DECISIONS.md fill attempts were 62,479 / 66,265 /
  66,265 chars, every one an unterminated JSON string
  (json_truncation_diagnosis: "the text ends inside a string") —
  the model enumerated hypothetical contract silences until the
  generation limit (num_predict 16384) cut it off mid-JSON.
- Attempts 2 and 3 were BYTE-IDENTICAL: the pre-#94 repair only
  restated the payload schema and demanded the whole file with
  no elisions, so the retry prompt steered on shape, never on
  length, and a greedy model reproduced the same truncation.
  The fill-stagnation tracker (limit 2) then killed the fill
  and chunked emission aborted the whole plan; no file was
  ever written, score 1/4 by construction.
- The same first-attempt truncation appears in r2-02 runs 2-6
  (55-66K chars each); there a shorter second attempt happened
  to land. r2-01/r2-04 DECISIONS.md fills (0.9-4K chars) never
  truncated. The skeleton parse path already had the build-#31
  truncation diagnosis; the fill path did not.

The fix, tested here:
- a truncated fill payload is named a LENGTH failure (build-#31
  diagnosis applied in _fill_node_payload);
- its repair block carries an escalating brevity budget
  (level 1: 12,000 chars; level 2: 4,000 chars), so each repair
  prompt materially differs from the last;
- a .md create/whole_file fill's first-attempt form carries a
  conciseness bound (prose only; code forms unchanged);
- non-truncation shape failures keep the pre-#94 repair block.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from freetalon.orchestrator.intake import (
    LLMResponseError,
    json_truncation_diagnosis,
)
from freetalon.orchestrator.lineage import drain_pending_lineage
from freetalon.orchestrator.models import PlanNode
from freetalon.orchestrator.planner import (
    _fill_node_payload,
    _fill_shape_repair_block,
    _fill_truncation_budget,
)

# A truncated DECISIONS.md fill, shaped exactly like the
# preserved attempts: a JSON object opening whose "content"
# string never terminates.
TRUNCATED_A = '{"content": "# Waitlist DECISIONS\\n\\n' + (
    "## Question: a silence the contract does not name\\n\\n"
    "**Decision.** Chosen at length, with reasoning.\\n\\n" * 40
)
TRUNCATED_B = '{"content": "# Decisions, take two\\n\\n' + (
    "Another long enumerated entry with reasoning.\\n\\n" * 40
)
GOOD_MD = json.dumps(
    {"content": "# Decisions\n\n- position: assigned at create, never reused.\n- duplicate: DuplicateWaitlistEntry, HTTP 409.\n"}
)
GOOD_PY = json.dumps({"content": "VALUE = 1\n"})


def _node(target: Path) -> PlanNode:
    return PlanNode(
        id="node-5",
        objective="Write the file.",
        assigned_claw="scaffold",
        inputs={"file_path": str(target), "content_intent": "create"},
        criteria=[{"type": "file_exists", "path": str(target)}],
    )


class TruncationDiagnosisTests(unittest.TestCase):
    def test_truncated_fill_payload_is_diagnosed(self) -> None:
        self.assertEqual(
            json_truncation_diagnosis(TRUNCATED_A),
            "the text ends inside a string",
        )

    def test_complete_and_malformed_payloads_are_not_truncation(self) -> None:
        self.assertIsNone(json_truncation_diagnosis(GOOD_MD))
        self.assertIsNone(json_truncation_diagnosis('{"content": 5}'))
        self.assertIsNone(json_truncation_diagnosis("not json at all"))


class TruncationRepairBlockTests(unittest.TestCase):
    def test_budgets_escalate(self) -> None:
        self.assertEqual(_fill_truncation_budget(1), 12000)
        self.assertEqual(_fill_truncation_budget(2), 4000)
        self.assertEqual(_fill_truncation_budget(9), 4000)

    def test_level1_block_names_truncation_and_budget(self) -> None:
        block = _fill_shape_repair_block(
            "create", ["your previous payload was truncated"],
            truncation_level=1,
        )
        self.assertIn("TRUNCATED", block)
        self.assertIn("12000 characters", block)
        self.assertIn('{"content": "<the complete file content>"}', block)
        self.assertNotIn("no elisions, no placeholders", block)

    def test_level2_block_tightens_budget(self) -> None:
        block = _fill_shape_repair_block(
            "create", ["your previous payload was truncated"],
            truncation_level=2,
        )
        self.assertIn("4000 characters", block)

    def test_no_truncation_keeps_pre94_block(self) -> None:
        block = _fill_shape_repair_block(
            "create", ['your previous payload carried no "content"']
        )
        self.assertNotIn("TRUNCATED", block)
        self.assertIn("no elisions, no placeholders", block)


class FillLoopTruncationTests(unittest.TestCase):
    def setUp(self) -> None:
        drain_pending_lineage(lambda record: None)
        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name

    def tearDown(self) -> None:
        drain_pending_lineage(lambda record: None)
        self._tmp.cleanup()

    def _run_fill(self, target: Path, responses):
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
                return prompts, records, candidate, attempts, None
            except LLMResponseError as exc:
                return prompts, records, None, 0, exc

    def test_truncation_repairs_escalate_then_fill_lands(self) -> None:
        # BACKLOG #97 supersedes the prompt-budget steering this
        # test originally pinned for .md fills: a prose fill is
        # now emitted as bounded chunks, so a truncated chunk is
        # named a length failure and re-asked at the chunk bound
        # (3,000 chars), not at the #94 12,000/4,000 budgets. The
        # #94 diagnosis + repair-block units above still pin the
        # mechanism for the non-chunked path.
        # BACKLOG #118 supersedes the first step again:
        # TRUNCATED_A's recovered text exceeds the bound and
        # splits at a boundary, so it is RECOVERED as chunk 1
        # (accepted, done=false, remainder discarded) instead of
        # rejected. TRUNCATED_B recovers only ~2K chars -- at the
        # bound there is nothing to split -- so chunk 2 still
        # takes the #97 rejection/repair path, and GOOD_MD lands
        # it. Attempts and the landing are unchanged.
        target = Path(self.root) / "DECISIONS.md"
        prompts, records, candidate, attempts, exc = self._run_fill(
            target, [TRUNCATED_A, TRUNCATED_B, GOOD_MD]
        )
        self.assertIsNone(exc)
        self.assertEqual(attempts, 3)
        self.assertIn("PROSE FILL CHUNK 2", prompts[1])
        self.assertIn("it was truncated", prompts[2])
        self.assertIn("length failure", prompts[2])
        self.assertIn("3000", prompts[2])
        self.assertIn("PROSE FILL CHUNK 2", prompts[2])
        self.assertEqual(
            [r["outcome"] for r in records],
            ["accepted", "rejected", "accepted"],
        )
        self.assertIn("position", candidate["inputs"]["content"])
        self.assertIn(
            "a silence the contract does not name",
            candidate["inputs"]["content"],
        )

    def test_md_first_attempt_form_carries_conciseness_bound(self) -> None:
        target = Path(self.root) / "DECISIONS.md"
        prompts, _records, _c, attempts, exc = self._run_fill(
            target, [GOOD_MD]
        )
        self.assertIsNone(exc)
        self.assertEqual(attempts, 1)
        # BACKLOG #97: the first-attempt .md form is the bounded
        # chunk form — a hard 3,000-char chunk bound plus the
        # conciseness instruction, replacing the #94 advisory
        # "well under 12,000 characters" steering.
        self.assertIn("PROSE FILL CHUNK 1", prompts[0])
        self.assertIn("at most 3000 characters", prompts[0])
        self.assertIn(
            "One short entry per point the spec actually raises",
            prompts[0],
        )

    def test_py_first_attempt_form_has_no_prose_bound(self) -> None:
        target = Path(self.root) / "mod.py"
        prompts, _records, _c, attempts, exc = self._run_fill(
            target, [GOOD_PY]
        )
        self.assertIsNone(exc)
        self.assertEqual(attempts, 1)
        self.assertNotIn("prose document", prompts[0])

    def test_shape_failure_repair_has_no_truncation_block(self) -> None:
        target = Path(self.root) / "DECISIONS.md"
        prompts, _records, _c, attempts, exc = self._run_fill(
            target, ["{}", GOOD_MD]
        )
        self.assertIsNone(exc)
        self.assertEqual(attempts, 2)
        self.assertNotIn("TRUNCATED", prompts[1])
        # BACKLOG #97: the chunked path's repair block names the
        # chunk defect directly.
        self.assertIn("Your previous chunk payload", prompts[1])
        self.assertIn("was REJECTED", prompts[1])


if __name__ == "__main__":
    unittest.main()
