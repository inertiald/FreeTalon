"""Serving-window fix #176 (2026-12-14): the production planner
window must contain the planner prompt.

Named shape under test: a planner call larger than the OLD window
(12,288) is evaluated whole under the production defaults — never
silently cut. The old failure is measured, not inferred (model
program, 2026-12-14, report on seeker7 at
stewbert/tracking/model-program-2026-12-14.md):

- the full initial planner call measures 14,202 prompt tokens
  (Ollama prompt_eval_count at num_ctx 24576; the repo tokenizer
  counts 14,183 for the same assembly);
- at the production num_ctx 12,288, Ollama evaluated only 6,147 of
  those 14,202 tokens (43%) — the tail of the prompt never reached
  the model, and nothing anywhere said so;
- at 24,576 the same prompt evaluates in full, which is also the
  window the exam/screening environment already ran.

The tokenizer is not available in the test environment, so the
measured counts are pinned here as constants with their provenance
— the same pattern as TestPlannerEmptyEscalationFix. A healthy plan
envelope is ~8,000 output tokens (model program phase 3), so the
window must cover prompt + that envelope, not just the prompt.
"""

from __future__ import annotations

import tempfile
import unittest
from unittest.mock import patch

from freetalon.orchestrator.intake import LLMSettings
from freetalon.orchestrator.models import PlanStatus, TaskIntent
from freetalon.orchestrator.planner import plan_task_intent

OLD_PLANNER_NUM_CTX = 12288
NEW_PLANNER_NUM_CTX = 24576
MEASURED_FULL_PLANNER_PROMPT_TOKENS = 14202
MEASURED_EVALUATED_AT_OLD_WINDOW = 6147
HEALTHY_PLAN_OUTPUT_TOKENS = 8000


class TestServingWindow176(unittest.TestCase):
    def setUp(self) -> None:
        self.intent = TaskIntent(
            goal="Add a /health endpoint to the existing API server.",
            project_type="bash",
            capabilities=["scaffold", "bash", "llm_synthesis"],
            constraints={"workspace": "/home/seeker/freetalon-workspace"},
            missing_inputs=[],
        )
        self.settings = LLMSettings(
            backend="ollama", base_url="http://localhost:11434", model="test"
        )

    def test_planner_window_is_24576(self) -> None:
        from freetalon.orchestrator.planner import _PLANNER_NUM_CTX

        self.assertEqual(_PLANNER_NUM_CTX, NEW_PLANNER_NUM_CTX)

    def test_window_covers_measured_prompt_plus_healthy_output(self) -> None:
        from freetalon.orchestrator.planner import _PLANNER_NUM_CTX

        # The pinned measurement is itself larger than the old
        # window — that gap is the bug this fix closes.
        self.assertGreater(
            MEASURED_FULL_PLANNER_PROMPT_TOKENS, OLD_PLANNER_NUM_CTX
        )
        self.assertLess(
            MEASURED_EVALUATED_AT_OLD_WINDOW,
            MEASURED_FULL_PLANNER_PROMPT_TOKENS,
        )
        # Evaluated whole: the full measured prompt fits, with room
        # for a healthy plan envelope on top of it.
        self.assertGreaterEqual(
            _PLANNER_NUM_CTX,
            MEASURED_FULL_PLANNER_PROMPT_TOKENS + HEALTHY_PLAN_OUTPUT_TOKENS,
        )

    def test_critic_window_matches_planner_window(self) -> None:
        from freetalon.orchestrator.critic import _CRITIC_NUM_CTX
        from freetalon.orchestrator.planner import _PLANNER_NUM_CTX

        # The critic reviews planner output; its window must never
        # be the smaller, silently-truncating one.
        self.assertEqual(_CRITIC_NUM_CTX, NEW_PLANNER_NUM_CTX)
        self.assertEqual(_CRITIC_NUM_CTX, _PLANNER_NUM_CTX)

    def test_planner_call_carries_full_window_on_every_call(self) -> None:
        # The mocked replies are empty plans, so the call burns its
        # budget and returns a FAILED plan (build #26) — the shape
        # under test is the SETTINGS on every call in the sequence
        # (initial + free re-prompts + repairs), each of which
        # carries a prompt in the measured >old-window family.
        empty = '{"nodes": []}'
        with tempfile.TemporaryDirectory() as tmp, patch(
            "freetalon.orchestrator.planner.call_llm",
            return_value=empty,
        ) as call_mock:
            plan = plan_task_intent(
                self.intent, settings=self.settings, repo_root=tmp
            )
        self.assertEqual(plan.status, PlanStatus.FAILED)
        self.assertGreater(call_mock.call_count, 1)
        for call in call_mock.call_args_list:
            used = call[1]["settings"]
            self.assertEqual(used.num_ctx, NEW_PLANNER_NUM_CTX)
            # The window on the wire covers the measured prompt.
            self.assertGreater(
                used.num_ctx, MEASURED_FULL_PLANNER_PROMPT_TOKENS
            )
            # The real system prompt alone is larger than the old
            # window in characters (26,151 chars measured
            # 2026-12-14) — under the old default this call family
            # was the one being cut.
            system_prompt = call[0][0]
            self.assertGreater(len(system_prompt), OLD_PLANNER_NUM_CTX)
        # The caller's settings object was not mutated.
        self.assertIsNone(self.settings.num_ctx)


if __name__ == "__main__":
    unittest.main()
