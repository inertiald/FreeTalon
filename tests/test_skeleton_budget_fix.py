"""Skeleton budget fix (2026-12-12): the plan_skeleton budget failure.

Evidence (holdout r2-02 at e231ec8; run 1's planner_attempts.jsonl
is the measured record, runs/run-20261212T153522Z-dcf48d):

- six plan_skeleton attempts, all rejected: field_too_long on
  attempts 1/2/5, clause_coverage on 2/4, and attempts 3 and 6
  cut off mid-string with prompt_eval_count + eval_count =
  24,576 tokens — the reply filled the whole configured window
  (the heldout harness sets FREETALON_LLM_NUM_CTX=24576);
- the prose caps the validator enforces (objective/hypothesis
  at most 400 chars, acceptance entries at most 400) appeared
  in NO prompt the model ever saw — they existed only in
  _PROSE_FIELD_CAPS / _ACCEPTANCE_ENTRY_CAP;
- the repair apparatus grew the prompt 22,028 -> 33,140 chars
  across the call while the model's fields stayed over cap:
  each field_too_long answer was LONGER than the last.

The fix, tested at the levels it operates:

- the caps contract text derives from the validator's own
  constants, and the initial skeleton prompt carries it;
- a field_too_long -> retry sequence carries the FIELD LENGTH
  block (the caps, numerically; delete, don't rephrase) in the
  repair prompt;
- the anchoring block compacts attempts older than the newest
  two, so its growth per added attempt is a short line, not a
  full writes listing;
- a second truncated reply in one planning call escalates with
  the truncation error instead of building another repair
  prompt (build #31's compact retry keeps its one chance).
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from unittest.mock import patch

from freetalon.orchestrator import planner as planner_module
from freetalon.orchestrator.intake import (
    LLMResponseError,
    LLMSettings,
    json_truncation_diagnosis,
)
from freetalon.orchestrator.models import TaskIntent
from freetalon.orchestrator.planner import (
    _ACCEPTANCE_ENTRY_CAP,
    _PROSE_FIELD_CAPS,
    StuckRepairError,
    _attempt_anchoring_block,
    _field_length_steering_block,
    _prose_caps_contract_text,
    plan_task_intent,
)

SETTINGS = LLMSettings(
    backend="ollama", base_url="http://localhost:11434", model="test"
)

GOOD = json.dumps(
    {
        "nodes": [
            {
                "id": "verify",
                "objective": "Verify inputs",
                "depends_on": [],
                "assigned_claw": "bash",
                "inputs": {"command": "ls inputs"},
                "criteria": [{"type": "exit_code", "equals": 0}],
            },
            {
                "id": "execute",
                "objective": "Execute rollout",
                "depends_on": ["verify"],
                "assigned_claw": "bash",
                "inputs": {"command": "deploy.sh"},
                "criteria": [{"type": "exit_code", "equals": 0}],
            },
        ],
        "metadata": {},
    }
)


def _payload(objective: str) -> str:
    node = {
        "id": "step_1",
        "objective": objective,
        "depends_on": [],
        "assigned_claw": "bash",
        "inputs": {"command": "true"},
        "outputs": [],
        "acceptance": ["The step's effect holds."],
        "criteria": [{"type": "exit_code", "equals": 0}],
        "error": None,
    }
    return json.dumps({"nodes": [node], "metadata": {}})


VALID = _payload("Check the tree state")
TOO_LONG = _payload("x" * (_PROSE_FIELD_CAPS["objective"] + 100))


def _truncated(text: str, fraction: float = 0.5) -> str:
    cut = text[: int(len(text) * fraction)]
    assert json_truncation_diagnosis(cut) is not None
    return cut


class CapsContractTests(unittest.TestCase):
    def test_caps_text_is_derived_from_the_validator_constants(self) -> None:
        text = _prose_caps_contract_text()
        self.assertIn(
            f"at most {_PROSE_FIELD_CAPS['objective']} characters", text
        )
        self.assertIn(
            f"at most {_PROSE_FIELD_CAPS['hypothesis']} characters", text
        )
        self.assertIn(f"at most {_ACCEPTANCE_ENTRY_CAP} characters", text)

    def test_field_length_block_only_fires_on_field_too_long(self) -> None:
        self.assertEqual(_field_length_steering_block(set()), "")
        self.assertEqual(
            _field_length_steering_block({"clause_coverage"}), ""
        )
        block = _field_length_steering_block({"field_too_long"})
        self.assertIn("FIELD LENGTH", block)
        self.assertIn("SHORTER", block)
        self.assertIn(str(_PROSE_FIELD_CAPS["objective"]), block)


class SkeletonPromptCapsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_initial_skeleton_prompt_states_the_caps(self) -> None:
        intent = TaskIntent(
            goal="Write and verify a script", project_type="script"
        )
        with patch(
            "freetalon.orchestrator.planner.call_llm",
            side_effect=[GOOD],
        ) as call_mock:
            plan_task_intent(intent, settings=SETTINGS, repo_root=self.root)
        prompts = [call.args[1] for call in call_mock.call_args_list]
        self.assertEqual(len(prompts), 1)
        self.assertIn("FIELD LENGTHS", prompts[0])
        self.assertIn(
            f"at most {_PROSE_FIELD_CAPS['objective']} characters",
            prompts[0],
        )

class _RepairLoopCase(unittest.TestCase):
    def setUp(self) -> None:
        planner_module.drain_pending_planner_attempts(lambda record: None)
        self.addCleanup(
            planner_module.drain_pending_planner_attempts,
            lambda record: None,
        )

    def _run(self, responses, **kwargs):
        calls: list[tuple[str, str]] = []
        records: list[dict] = []

        def fake_call_llm(system_prompt, user_prompt, settings=None):
            calls.append((system_prompt, user_prompt))
            index = min(len(calls) - 1, len(responses) - 1)
            return responses[index]

        with mock.patch.object(planner_module, "call_llm", fake_call_llm):
            with planner_module.planner_attempt_sink(records.append):
                result = planner_module._call_llm_with_repair(
                    "system",
                    "user",
                    SETTINGS,
                    skeleton=True,
                    attempt_phase=kwargs.pop(
                        "phase", "plan_skeleton"
                    ),
                    **kwargs,
                )
        return calls, result, records


class FieldLengthRetryTests(_RepairLoopCase):
    def test_field_too_long_retry_carries_the_length_block(self) -> None:
        calls, (nodes, _metadata), records = self._run(
            [TOO_LONG, VALID], max_repairs=4
        )
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(nodes), 1)
        retry_prompt = calls[1][1]
        self.assertIn("FIELD LENGTH", retry_prompt)
        self.assertIn("SHORTER", retry_prompt)
        self.assertIn(str(_PROSE_FIELD_CAPS["objective"]), retry_prompt)
        rejected = [r for r in records if r["outcome"] == "rejected"]
        self.assertEqual(len(rejected), 1)
        self.assertIn("field_too_long", rejected[0]["error_codes"])

    def test_repeated_field_too_long_keeps_the_block(self) -> None:
        calls, (nodes, _metadata), _records = self._run(
            [TOO_LONG, TOO_LONG, VALID], max_repairs=4
        )
        self.assertEqual(len(calls), 3)
        self.assertEqual(len(nodes), 1)
        self.assertIn("FIELD LENGTH", calls[1][1])
        self.assertIn("FIELD LENGTH", calls[2][1])

    def test_replan_phase_repairs_carry_the_length_block(self) -> None:
        # The replan skeleton prompt is char-budgeted against the
        # standing files it repairs (campaign build #9 asserts the
        # prompt stays smaller than the file under repair), so it
        # carries no up-front caps paragraph; the caps reach that
        # path through the shared repair cycle, asserted here.
        calls, (nodes, _metadata), records = self._run(
            [TOO_LONG, VALID], max_repairs=4, phase="replan_skeleton"
        )
        self.assertEqual(len(calls), 2)
        self.assertIn("FIELD LENGTH — the rejection above", calls[1][1])


class RepeatTruncationTests(_RepairLoopCase):
    def test_first_truncation_still_earns_the_compact_retry(self) -> None:
        calls, (nodes, _metadata), _records = self._run(
            [_truncated(VALID), VALID], max_repairs=4
        )
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(nodes), 1)
        self.assertIn("TRUNCATION — READ THIS FIRST", calls[1][1])

    def test_second_truncation_escalates_without_a_third_call(self) -> None:
        calls: list[tuple[str, str]] = []
        responses = [_truncated(VALID, 0.5), _truncated(VALID, 0.55), VALID]

        def fake_call_llm(system_prompt, user_prompt, settings=None):
            calls.append((system_prompt, user_prompt))
            index = min(len(calls) - 1, len(responses) - 1)
            return responses[index]

        with mock.patch.object(planner_module, "call_llm", fake_call_llm):
            with planner_module.planner_attempt_sink(lambda record: None):
                with self.assertRaises(LLMResponseError) as caught:
                    planner_module._call_llm_with_repair(
                        "system",
                        "user",
                        SETTINGS,
                        skeleton=True,
                        attempt_phase="plan_skeleton",
                        max_repairs=5,
                    )
        self.assertEqual(len(calls), 2)
        self.assertNotIsInstance(caught.exception, StuckRepairError)
        self.assertIn("truncated", str(caught.exception))


def _attempt(index: int) -> dict:
    return {
        "errors": ["field_too_long"],
        "clauses_total": None,
        "clauses_implemented": None,
        "clauses_verified": None,
        "required_total": None,
        "implementation_writes": [f"pkg/mod_{index}.py"],
        "test_writes_new": [],
        "test_writes_existing": [],
        "scaffolded_existing": [],
    }


class AnchoringCompactionTests(unittest.TestCase):
    def test_older_attempts_drop_their_writes_lists(self) -> None:
        attempts = [_attempt(i) for i in range(1, 6)]
        block = _attempt_anchoring_block(attempts)
        lines = block.splitlines()
        attempt_1 = next(
            line for line in lines if line.startswith("- Attempt 1:")
        )
        attempt_5 = next(
            line for line in lines if line.startswith("- Attempt 5:")
        )
        self.assertNotIn("mod_1.py", attempt_1)
        self.assertIn("mod_5.py", attempt_5)
        # The newest two keep the full fact lines.
        attempt_4 = next(
            line for line in lines if line.startswith("- Attempt 4:")
        )
        self.assertIn("mod_4.py", attempt_4)

    def test_block_growth_per_added_attempt_is_bounded(self) -> None:
        five = _attempt_anchoring_block([_attempt(i) for i in range(1, 6)])
        eight = _attempt_anchoring_block([_attempt(i) for i in range(1, 9)])
        # Three more attempts add three short lines (plus the
        # window shift), not three full writes listings.
        self.assertLess(len(eight) - len(five), 300)



# --- Addendum (2026-12-12): repetition guard, prompt shape, prompt diet ---

from types import SimpleNamespace

from freetalon.orchestrator.planner import (
    _existing_files_section,
    _response_repetition_detail,
    parse_planner_response,
)
from freetalon.orchestrator.repo_index import (
    existing_file_inventory,
    format_existing_file_inventory,
)

LOOPY = (
    '{"nodes": [{"id": "step_1", "objective": "Write the store", '
    '"depends_on": [], "assigned_claw": "scaffold", "inputs": '
    '{"file_path": "pkg/store.py", "content_intent": "create"}, '
    + (
        "The store module provides the persistence layer for the "
        "waitlist and guarantees that records are written durably "
        "and read back exactly as they were stored. "
        * 60
    )
)


class RepetitionDetectorTests(unittest.TestCase):
    def test_loopy_response_is_flagged(self) -> None:
        detail = _response_repetition_detail(LOOPY)
        self.assertIsNotNone(detail)
        self.assertIn("shingles repeat", detail)

    def test_healthy_long_plan_is_not_flagged(self) -> None:
        nodes = []
        for i in range(30):
            nodes.append(
                {
                    "id": f"step_{i}",
                    "objective": (
                        f"Do distinct work item number {i} on "
                        f"module pkg/mod_{i}.py"
                    ),
                    "depends_on": [f"step_{i - 1}"] if i else [],
                    "assigned_claw": "bash",
                    "inputs": {
                        "command": f"run check {i} --target pkg/mod_{i}.py"
                    },
                    "outputs": [],
                    "acceptance": [f"Check {i} passes cleanly."],
                    "criteria": [{"type": "exit_code", "equals": 0}],
                    "error": None,
                }
            )
        text = json.dumps({"nodes": nodes, "metadata": {}})
        self.assertGreater(len(text), 3000)
        self.assertIsNone(_response_repetition_detail(text))

    def test_short_loopy_response_is_below_the_floor(self) -> None:
        self.assertIsNone(_response_repetition_detail("abc " * 100))


class ParseRepetitiveTests(unittest.TestCase):
    def test_loopy_response_raises_response_repetitive(self) -> None:
        with self.assertRaises(LLMResponseError) as caught:
            parse_planner_response(LOOPY)
        records = getattr(caught.exception, "plan_errors", None) or []
        self.assertEqual([r.code for r in records], ["response_repetitive"])


class RepetitiveRepairLoopTests(_RepairLoopCase):
    def test_loopy_retry_is_compact_and_recovers(self) -> None:
        calls, (nodes, _metadata), records = self._run(
            [LOOPY, VALID], max_repairs=4
        )
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(nodes), 1)
        self.assertIn("REPETITION — READ THIS FIRST", calls[1][1])
        rejected = [r for r in records if r["outcome"] == "rejected"]
        self.assertEqual(rejected[0]["error_codes"], ["response_repetitive"])

    def test_mixed_degenerate_replies_escalate_on_the_repeat(self) -> None:
        calls: list[tuple[str, str]] = []
        responses = [LOOPY, _truncated(VALID, 0.5), VALID]

        def fake_call_llm(system_prompt, user_prompt, settings=None):
            calls.append((system_prompt, user_prompt))
            index = min(len(calls) - 1, len(responses) - 1)
            return responses[index]

        with mock.patch.object(planner_module, "call_llm", fake_call_llm):
            with planner_module.planner_attempt_sink(lambda record: None):
                with self.assertRaises(LLMResponseError):
                    planner_module._call_llm_with_repair(
                        "system",
                        "user",
                        SETTINGS,
                        skeleton=True,
                        attempt_phase="plan_skeleton",
                        max_repairs=5,
                    )
        self.assertEqual(len(calls), 2)


class SkeletonPromptShapeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_node_shape_block_rides_last_before_the_heading(
        self,
    ) -> None:
        intent = TaskIntent(
            goal="Write and verify a script", project_type="script"
        )
        with patch(
            "freetalon.orchestrator.planner.call_llm",
            side_effect=[GOOD],
        ) as call_mock:
            plan_task_intent(intent, settings=SETTINGS, repo_root=self.root)
        prompt = call_mock.call_args_list[0].args[1]
        # The heading stays the prompt's final literal (the
        # test-pinned Retry #22 arrangement)...
        self.assertTrue(prompt.endswith("JSON Output:"))
        # ...and the shape block is the last substantive text
        # before it — present in-band on the first attempt, not
        # only inside a rejection.
        tail = prompt.rsplit("SPLIT EMISSION", 1)[1]
        self.assertIn("NODE SHAPE", tail)
        self.assertIn("PlanNode", tail)
        self.assertLess(
            tail.index("NODE SHAPE"), tail.index("JSON Output:")
        )


class ExistingFilesDietTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        (self.root / "freetalon" / "waitlist").mkdir(parents=True)
        (self.root / "freetalon" / "api.py").write_text(
            "def health():\n    pass\n"
        )
        (self.root / "freetalon" / "waitlist" / "CONTRACT.md").write_text(
            "# contract\n"
        )
        (self.root / "freetalon" / "waitlist" / "store.py").write_text(
            "def load():\n    pass\n"
        )
        tests = self.root / "tests"
        tests.mkdir()
        for i in range(160):
            (tests / f"test_module_{i:03d}.py").write_text(
                f"def test_{i}():\n    pass\n"
            )

    def test_over_budget_section_compacts_but_keeps_existence(self) -> None:
        spec = SimpleNamespace(path="freetalon/waitlist/CONTRACT.md")
        entries = existing_file_inventory(self.root, ["freetalon/waitlist"])
        full = format_existing_file_inventory(entries)
        self.assertGreater(len(full), 6000)
        section = _existing_files_section([spec], self.root)
        self.assertLess(len(section), len(full))
        self.assertIn("NEVER scaffold", section)
        # Existence survives for the grouped scopes...
        self.assertIn("test_module_159.py", section)
        # ...and the focus scope keeps its full line with counts.
        self.assertIn("freetalon/waitlist/store.py (1 definitions)", section)

    def test_small_tree_section_matches_the_standard_block(self) -> None:
        small = Path(self._tmp.name) / "small"
        (small / "freetalon").mkdir(parents=True)
        (small / "freetalon" / "api.py").write_text(
            "def health():\n    pass\n"
        )
        entries = existing_file_inventory(small, [])
        expected = "\n\n" + format_existing_file_inventory(entries)
        self.assertEqual(_existing_files_section([], small), expected)
if __name__ == "__main__":
    unittest.main()
