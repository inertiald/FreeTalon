"""Intake repetition guard (2026-12-15).

The edited-model battery's failure: a model whose intake response
degenerates into a repetition loop inside ``project_type`` killed
every run at intake — single-shot, unbounded, unparseable. These
tests pin the guard: a bounded generation, a repetition census
naming the cause, and ONE repair re-ask with the failure fed back.
"""

from __future__ import annotations

import unittest
from unittest.mock import patch

from freetalon.orchestrator.intake import (
    LLMResponseError,
    LLMSettings,
    intake_request,
)

# The preserved failure shape (battery artifact, s23): a valid goal,
# then a 4-word cycle inside project_type that never terminates.
LOOPY = (
    '{"goal": "Do the thing", "project_type": "'
    + ("python, bash, analysis, general, " * 400)
)
VALID = (
    '{"goal": "Do the thing", "project_type": "python_package", '
    '"capabilities": [], "constraints": {}, "missing_inputs": []}'
)


class ScriptedLLM:
    def __init__(self, *responses: str) -> None:
        self._responses = list(responses)
        self.calls: list[tuple[str, str, object]] = []

    def __call__(self, system_prompt, user_prompt, settings=None):
        self.calls.append((system_prompt, user_prompt, settings))
        return self._responses.pop(0)


class IntakeRepairGuardTests(unittest.TestCase):
    def _run(self, fake, settings=None):
        with patch(
            "freetalon.orchestrator.intake.preflight_model_fit",
            return_value=None,
        ), patch("freetalon.orchestrator.intake.call_llm", fake):
            return intake_request("Do the thing", settings=settings)

    def test_loop_then_valid_repairs(self) -> None:
        fake = ScriptedLLM(LOOPY, VALID)
        intent = self._run(fake)
        self.assertEqual(intent.project_type, "python_package")
        self.assertEqual(len(fake.calls), 2)
        self.assertIn("REPAIR", fake.calls[1][1])
        self.assertIn("repetition", fake.calls[1][1])

    def test_valid_first_response_needs_no_repair(self) -> None:
        fake = ScriptedLLM(VALID)
        intent = self._run(fake)
        self.assertEqual(intent.project_type, "python_package")
        self.assertEqual(len(fake.calls), 1)

    def test_loop_twice_raises_original_error(self) -> None:
        fake = ScriptedLLM(LOOPY, LOOPY)
        with self.assertRaises(LLMResponseError):
            self._run(fake)
        self.assertEqual(len(fake.calls), 2)

    def test_generation_is_bounded_by_default(self) -> None:
        fake = ScriptedLLM(VALID)
        self._run(fake)
        settings = fake.calls[0][2]
        self.assertEqual(settings.num_predict, 2048)
        self.assertEqual(settings.format_mode, "schema")

    def test_caller_num_predict_wins(self) -> None:
        fake = ScriptedLLM(VALID)
        self._run(fake, settings=LLMSettings(num_predict=99))
        self.assertEqual(fake.calls[0][2].num_predict, 99)

    def test_overlong_project_type_triggers_repair(self) -> None:
        long_type = VALID.replace("python_package", "x" * 100)
        fake = ScriptedLLM(long_type, VALID)
        intent = self._run(fake)
        self.assertEqual(intent.project_type, "python_package")
        self.assertEqual(len(fake.calls), 2)


if __name__ == "__main__":
    unittest.main()
