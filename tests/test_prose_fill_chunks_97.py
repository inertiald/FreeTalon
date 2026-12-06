"""BACKLOG #97: bounded-chunk prose fill.

Diagnosis (r2-02-collapse-diagnosis-2026-12-05.md): the #94
prompt-text brevity budgets were ignored by the live model —
DECISIONS.md fills truncated at 66,542 / 71,618 / 69,560 chars
across all three attempts and the plan died in planning. The
fix takes the length decision out of the model's discretion:
a prose (.md) create/whole_file fill is emitted as a sequence
of bounded chunk turns (each <= _PROSE_CHUNK_MAX_CHARS, each
ending at a section boundary, each carrying a "done" flag),
reassembled in order and judged by the ordinary per-node
validators. A chunk that truncates / overshoots / fails shape
spends only that chunk's attempts; a chunk that exhausts them
fails the fill atomically — no partial content is returned.

These tests mock the LLM (the live r2-02 confirmation run is
post-merge work, per the #97 brief); they pin the mechanism:
bound, reassembly, per-chunk failure handling, atomicity, the
chunk-count cap, and that code fills are NOT chunked.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from freetalon.orchestrator.intake import LLMResponseError, LLMSettings
from freetalon.orchestrator.lineage import drain_pending_lineage
from freetalon.orchestrator.models import PlanNode
from freetalon.orchestrator.planner import (
    _PROSE_CHUNK_MAX_CHARS,
    _PROSE_CHUNK_MAX_COUNT,
    _PROSE_CHUNK_NUM_PREDICT,
    _assemble_prose_chunks,
    _fill_node_payload,
    _is_prose_fill_target,
    _prose_chunk_payload_shape,
    _prose_chunk_salvage,
    _split_prose_chunk,
)

CHUNK_1 = json.dumps(
    {
        "content": "# Decisions\n\n- position: assigned at create, never reused.\n",
        "done": False,
    }
)
CHUNK_2 = json.dumps(
    {
        "content": "- duplicate: DuplicateWaitlistEntry, HTTP 409.\n",
        "done": True,
    }
)
SINGLE_DONE = json.dumps(
    {"content": "# Decisions\n\n- position: only entry.\n", "done": True}
)
LEGACY_SINGLE = json.dumps(
    {"content": "# Decisions\n\n- position: legacy envelope.\n"}
)
OVERSIZED_CHUNK = json.dumps(
    {"content": "x" * (_PROSE_CHUNK_MAX_CHARS + 1), "done": True}
)
TRUNCATED_CHUNK = '{"content": "# Decisions\\n\\n' + (
    "## Question: an unnamed silence\\n\\n**Decision.** Long.\\n\\n" * 40
)
GOOD_PY = json.dumps({"content": "VALUE = 1\n"})


def _node(target: Path, node_id: str = "node-6") -> PlanNode:
    return PlanNode(
        id=node_id,
        objective="Write the file.",
        assigned_claw="scaffold",
        inputs={"file_path": str(target), "content_intent": "create"},
        criteria=[{"type": "file_exists", "path": str(target)}],
    )


class ProseTargetTests(unittest.TestCase):
    def test_md_targets_are_prose(self) -> None:
        self.assertTrue(_is_prose_fill_target("/x/DECISIONS.md"))
        self.assertTrue(_is_prose_fill_target("NOTES.markdown"))
        self.assertFalse(_is_prose_fill_target("/x/store.py"))
        self.assertFalse(_is_prose_fill_target("/x/data.json"))


class ChunkShapeTests(unittest.TestCase):
    def test_bound_is_far_under_the_truncation_cliff(self) -> None:
        # Observed truncations: 55-72K chars. The chunk bound must
        # sit far under that and under the #94 level-1 budget.
        self.assertLessEqual(_PROSE_CHUNK_MAX_CHARS, 4000)
        self.assertGreaterEqual(
            _PROSE_CHUNK_MAX_CHARS * _PROSE_CHUNK_MAX_COUNT, 12000
        )

    def test_valid_chunk_shapes(self) -> None:
        content, done, defects = _prose_chunk_payload_shape(
            {"content": "abc", "done": False}
        )
        self.assertEqual((content, done, defects), ("abc", False, []))
        # Legacy envelope (no "done") reads as a complete file.
        content, done, defects = _prose_chunk_payload_shape(
            {"content": "abc"}
        )
        self.assertEqual((content, done, defects), ("abc", True, []))

    def test_oversized_chunk_is_a_defect(self) -> None:
        _c, _d, defects = _prose_chunk_payload_shape(
            {"content": "x" * (_PROSE_CHUNK_MAX_CHARS + 1), "done": True}
        )
        self.assertEqual(len(defects), 1)
        self.assertIn("chunk bound", defects[0])

    def test_empty_and_mistyped_chunks_are_defects(self) -> None:
        self.assertTrue(_prose_chunk_payload_shape({})[2])
        self.assertTrue(
            _prose_chunk_payload_shape({"content": "  "})[2]
        )
        self.assertTrue(
            _prose_chunk_payload_shape({"content": 5})[2]
        )
        self.assertTrue(
            _prose_chunk_payload_shape(
                {"content": "abc", "done": "yes"}
            )[2]
        )


class AssemblyTests(unittest.TestCase):
    def test_reassembly_preserves_order_with_one_blank_line(self) -> None:
        out = _assemble_prose_chunks(["# A\n", "\n\nbody\n\n", "tail"])
        self.assertEqual(out, "# A\n\nbody\n\ntail\n")

    def test_empty_assembly_is_empty(self) -> None:
        self.assertEqual(_assemble_prose_chunks([]), "")
        self.assertEqual(_assemble_prose_chunks(["\n\n"]), "")


class ChunkedFillLoopTests(unittest.TestCase):
    def setUp(self) -> None:
        drain_pending_lineage(lambda record: None)
        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name

    def tearDown(self) -> None:
        drain_pending_lineage(lambda record: None)
        self._tmp.cleanup()

    def _run_fill(self, target: Path, responses, node_id="node-6", settings=None):
        prompts: list[str] = []
        records: list[dict] = []
        self.last_settings: list = []
        self.last_outcomes: list[dict] = []

        def fake_call(system, prompt, settings=None):
            prompts.append(prompt)
            self.last_settings.append(settings)
            return responses[min(len(prompts) - 1, len(responses) - 1)]

        def fake_record(**kwargs):
            records.append(kwargs)

        def fake_outcome(**kwargs):
            self.last_outcomes.append(kwargs)

        with patch(
            "freetalon.orchestrator.planner.call_llm",
            side_effect=fake_call,
        ), patch(
            "freetalon.orchestrator.planner._record_planner_attempt",
            side_effect=fake_record,
        ), patch(
            "freetalon.orchestrator.planner.record_fill_outcome",
            side_effect=fake_outcome,
        ):
            try:
                candidate, attempts = _fill_node_payload(
                    _node(target, node_id),
                    "create",
                    settings=settings,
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

    def test_two_chunks_reassemble_into_one_file(self) -> None:
        target = Path(self.root) / "DECISIONS.md"
        prompts, _r, candidate, attempts, exc = self._run_fill(
            target, [CHUNK_1, CHUNK_2]
        )
        self.assertIsNone(exc)
        self.assertEqual(attempts, 2)
        content = candidate["inputs"]["content"]
        self.assertIn("position: assigned at create", content)
        self.assertIn("duplicate: DuplicateWaitlistEntry", content)
        self.assertLess(
            content.index("position"), content.index("duplicate")
        )
        # Chunk 2's prompt carries the already-written tail and
        # the bounded-chunk instruction.
        self.assertIn("PROSE FILL CHUNK 2", prompts[1])
        self.assertIn("position: assigned at create", prompts[1])
        self.assertIn(str(_PROSE_CHUNK_MAX_CHARS), prompts[0])

    def test_single_chunk_and_legacy_envelope_land(self) -> None:
        target = Path(self.root) / "DECISIONS.md"
        _p, _r, candidate, attempts, exc = self._run_fill(
            target, [SINGLE_DONE]
        )
        self.assertIsNone(exc)
        self.assertEqual(attempts, 1)
        self.assertIn("position: only entry", candidate["inputs"]["content"])
        _p, _r, candidate, attempts, exc = self._run_fill(
            target, [LEGACY_SINGLE]
        )
        self.assertIsNone(exc)
        self.assertEqual(attempts, 1)
        self.assertIn("legacy envelope", candidate["inputs"]["content"])

    def test_oversized_chunk_is_retried_within_the_chunk(self) -> None:
        target = Path(self.root) / "DECISIONS.md"
        prompts, _r, candidate, attempts, exc = self._run_fill(
            target, [OVERSIZED_CHUNK, SINGLE_DONE]
        )
        self.assertIsNone(exc)
        self.assertEqual(attempts, 2)
        self.assertIn("chunk bound", prompts[1])
        self.assertIn("position: only entry", candidate["inputs"]["content"])

    def test_truncated_chunk_is_a_length_failure_and_retried(self) -> None:
        target = Path(self.root) / "DECISIONS.md"
        prompts, _r, candidate, attempts, exc = self._run_fill(
            target, [TRUNCATED_CHUNK, SINGLE_DONE]
        )
        self.assertIsNone(exc)
        self.assertEqual(attempts, 2)
        self.assertIn("truncated", prompts[1])
        self.assertIn("length failure", prompts[1])

    def test_chunk_exhaustion_fails_atomically(self) -> None:
        target = Path(self.root) / "DECISIONS.md"
        _p, _r, candidate, _a, exc = self._run_fill(
            target, [OVERSIZED_CHUNK]
        )
        self.assertIsNotNone(exc)
        self.assertIsNone(candidate)
        self.assertIn("prose chunk 1 failed after 3 attempts", str(exc))
        self.assertIn("No partial content was applied", str(exc))
        # BACKLOG #102 (fix 1): the Last-errors text must carry the
        # real per-attempt errors, not the empty "Last errors: ."
        # the cleared list used to produce, and the recorded fill
        # outcome must carry them too.
        self.assertIn("Last errors: ", str(exc))
        self.assertNotIn("Last errors: .", str(exc))
        self.assertIn("chunk bound", str(exc))
        failed = [
            o for o in self.last_outcomes if o.get("outcome") == "failed"
        ]
        self.assertTrue(failed)
        self.assertTrue(failed[-1].get("errors"))
        self.assertIn("chunk bound", "; ".join(failed[-1]["errors"]))

    def test_chunk_turns_are_generation_capped(self) -> None:
        # BACKLOG #102 (fix 2): with no caller num_predict, chunk
        # turns run at the chunk cap, not the full fill ceiling.
        target = Path(self.root) / "DECISIONS.md"
        _p, _r, candidate, _a, exc = self._run_fill(
            target, [CHUNK_1, CHUNK_2]
        )
        self.assertIsNone(exc)
        self.assertIsNotNone(candidate)
        self.assertEqual(len(self.last_settings), 2)
        for st in self.last_settings:
            self.assertIsNotNone(st)
            self.assertEqual(st.num_predict, _PROSE_CHUNK_NUM_PREDICT)

    def test_chunk_cap_respects_lower_caller_num_predict(self) -> None:
        target = Path(self.root) / "DECISIONS.md"
        low = LLMSettings(num_predict=500)
        _p, _r, candidate, _a, exc = self._run_fill(
            target, [SINGLE_DONE], settings=low
        )
        self.assertIsNone(exc)
        self.assertIsNotNone(candidate)
        self.assertEqual(self.last_settings[0].num_predict, 500)

    def test_chunk_cap_overrides_higher_caller_num_predict(self) -> None:
        target = Path(self.root) / "DECISIONS.md"
        high = LLMSettings(num_predict=16384)
        _p, _r, candidate, _a, exc = self._run_fill(
            target, [SINGLE_DONE], settings=high
        )
        self.assertIsNone(exc)
        self.assertIsNotNone(candidate)
        self.assertEqual(
            self.last_settings[0].num_predict, _PROSE_CHUNK_NUM_PREDICT
        )

    def test_never_done_fill_hits_the_chunk_cap(self) -> None:
        target = Path(self.root) / "DECISIONS.md"
        never_done = json.dumps({"content": "- more.\n", "done": False})
        _p, _r, candidate, _a, exc = self._run_fill(target, [never_done])
        self.assertIsNotNone(exc)
        self.assertIsNone(candidate)
        self.assertIn(
            f"exceeded {_PROSE_CHUNK_MAX_COUNT} bounded chunks", str(exc)
        )

    def test_later_chunk_failure_discards_earlier_chunks(self) -> None:
        target = Path(self.root) / "DECISIONS.md"
        _p, _r, candidate, _a, exc = self._run_fill(
            target, [CHUNK_1, OVERSIZED_CHUNK]
        )
        self.assertIsNotNone(exc)
        self.assertIsNone(candidate)
        self.assertIn("prose chunk 2 failed", str(exc))

    def test_split_prose_chunk_cuts_at_boundary(self) -> None:
        # BACKLOG #104 (fix 3): the split lands at the last
        # paragraph boundary inside the bound; the remainder is
        # the untouched tail, in order.
        section_a = "## A\n\n" + ("alpha. " * 260) + "\n\n"
        section_b = "## B\n\n" + ("beta. " * 260) + "\n"
        content = section_a + section_b
        self.assertGreater(len(content), _PROSE_CHUNK_MAX_CHARS)
        split = _split_prose_chunk(content)
        self.assertIsNotNone(split)
        head, remainder = split
        self.assertLessEqual(len(head), _PROSE_CHUNK_MAX_CHARS)
        self.assertTrue(head.rstrip().endswith("## B"))
        self.assertTrue(remainder.startswith("beta."))

    def test_split_prose_chunk_refuses_unbroken_text(self) -> None:
        # No usable boundary: salvage must not mid-token cut.
        self.assertIsNone(
            _split_prose_chunk("x" * (_PROSE_CHUNK_MAX_CHARS + 1))
        )
        self.assertIsNone(
            _prose_chunk_salvage(
                {"content": "x" * (_PROSE_CHUNK_MAX_CHARS + 1),
                 "done": True}
            )
        )

    def test_salvage_only_for_valid_except_bound(self) -> None:
        good = "## A\n\n" + ("alpha. " * 260) + "\n\n## B\n\n" + (
            "beta. " * 260
        )
        self.assertIsNotNone(
            _prose_chunk_salvage({"content": good, "done": True})
        )
        self.assertIsNone(
            _prose_chunk_salvage({"content": good, "done": "yes"})
        )
        self.assertIsNone(
            _prose_chunk_salvage({"content": "short", "done": True})
        )
        self.assertIsNone(_prose_chunk_salvage({"done": True}))

    def test_oversize_valid_payload_is_salvaged_not_retried(self) -> None:
        # The exact 53a26fa attempt-1 shape: a complete, valid,
        # done=true payload over the bound. Fix 3 lands it as
        # chunk 1 + the carried remainder, in ONE LLM turn, with
        # every character preserved in order.
        section_a = "## A\n\n" + ("alpha decision text. " * 90) + "\n\n"
        section_b = "## B\n\n" + ("beta decision text. " * 90) + "\n"
        full = section_a + section_b
        self.assertGreater(len(full), _PROSE_CHUNK_MAX_CHARS)
        payload = json.dumps({"content": full, "done": True})
        target = Path(self.root) / "DECISIONS.md"
        _p, _r, candidate, attempts, exc = self._run_fill(
            target, [payload]
        )
        self.assertIsNone(exc)
        self.assertEqual(attempts, 1)
        self.assertEqual(len(self.last_settings), 1)
        assembled = candidate["inputs"]["content"]
        self.assertIn("alpha decision text", assembled)
        self.assertIn("beta decision text", assembled)
        self.assertLess(
            assembled.index("alpha"), assembled.index("beta")
        )
        self.assertEqual(
            assembled.replace("\n\n", "\n"), full.replace("\n\n", "\n")
        )

    def test_salvaged_remainder_then_model_continues(self) -> None:
        # done=false oversize: head + remainder land first, then
        # the next LLM turn continues the file.
        section_a = "## A\n\n" + ("alpha decision text. " * 90) + "\n\n"
        section_b = "## B\n\n" + ("beta decision text. " * 90) + "\n"
        payload = json.dumps(
            {"content": section_a + section_b, "done": False}
        )
        target = Path(self.root) / "DECISIONS.md"
        _p, _r, candidate, attempts, exc = self._run_fill(
            target, [payload, CHUNK_2]
        )
        self.assertIsNone(exc)
        self.assertEqual(attempts, 2)
        assembled = candidate["inputs"]["content"]
        self.assertIn("beta decision text", assembled)
        self.assertIn("duplicate: DuplicateWaitlistEntry", assembled)

    def test_chunk_cap_token_budget_cannot_reach_old_runaway(self) -> None:
        # BACKLOG #104: at the measured ~4.6 raw chars/token from
        # the 53a26fa run (6,918 chars at 1500), the tightened cap
        # keeps a runaway far under the pre-#102 61-68K family and
        # leaves headroom over a compliant full chunk (~700 tok).
        self.assertLessEqual(_PROSE_CHUNK_NUM_PREDICT, 1000)
        self.assertGreaterEqual(_PROSE_CHUNK_NUM_PREDICT, 700)

    def test_code_fill_is_not_chunked(self) -> None:
        target = Path(self.root) / "mod.py"
        prompts, _r, candidate, attempts, exc = self._run_fill(
            target, [GOOD_PY]
        )
        self.assertIsNone(exc)
        self.assertEqual(attempts, 1)
        self.assertNotIn("PROSE FILL CHUNK", prompts[0])
        self.assertEqual(candidate["inputs"]["content"], "VALUE = 1\n")


if __name__ == "__main__":
    unittest.main()
