"""Runner-aware two-pass command fill (2026-12-19).

Named slice from the delta-pass2 re-price diagnosis at c45b2a0:
pass 2 exercised 3 times in run 13 and filled step_5/step_6
verify commands with ``python -m pytest ...``, which the
verify_command validator rejects deterministically (the
worktree runner is ./.venv/bin/python -m unittest; pytest cannot
execute there). All 3 applied deltas failed revalidation (3/3).

These tests pin: (a) a pass-2 command fill for a test-verify
node carries the runner constraint in its prompt, produces a
unittest-runner command, and never merges a pytest (or
non-worktree-interpreter) fill; (b) a complete emission is
untouched -- no pass-2 calls, byte-identical text -- exactly as
before this slice.
"""

from __future__ import annotations

import json
import unittest
from unittest.mock import patch

from freetalon.orchestrator import planner as planner_module
from freetalon.orchestrator.intake import LLMSettings
from freetalon.orchestrator.models import PlanNode


def _settings(**overrides) -> LLMSettings:
    base = {
        "backend": "ollama",
        "base_url": "http://localhost:11434",
        "model": "test",
    }
    base.update(overrides)
    return LLMSettings(**base)


VERIFY_PASS1 = json.dumps(
    {
        "nodes": [
            {
                "id": "step_5",
                "objective": "Run the notes change-request tests",
                "assigned_claw": "bash",
                "inputs": {},
                "criteria": [{"type": "exit_code"}],
            }
        ]
    }
)

RUNNER_COMMAND = (
    "./.venv/bin/python -m unittest "
    "freetalon.notes.tests.test_change_request -v"
)


class TestRunnerFactSingleSource(unittest.TestCase):
    def test_runner_constant_and_constraint(self) -> None:
        self.assertEqual(
            planner_module._WORKTREE_TEST_RUNNER,
            "./.venv/bin/python -m unittest",
        )
        self.assertIn(
            planner_module._WORKTREE_TEST_RUNNER,
            planner_module._WORKTREE_TEST_RUNNER_CONSTRAINT,
        )
        self.assertIn(
            planner_module._WORKTREE_TEST_RUNNER,
            planner_module._TWO_PASS_INPUT_FIELD_SPECS["command"],
        )
        self.assertIn(
            planner_module._WORKTREE_TEST_RUNNER,
            planner_module._TWO_PASS_CRITERION_FIELD_SPECS["command"],
        )

    def test_validator_message_reads_the_same_fact(self) -> None:
        node = PlanNode(
            id="step_5",
            objective="verify",
            assigned_claw="bash",
            inputs={"command": "python -m pytest tests -v"},
        )
        items = planner_module._delta_verify_command_error_items([node])
        self.assertEqual(len(items), 1)
        self.assertIn(planner_module._WORKTREE_TEST_RUNNER, items[0][1])
        self.assertIn("invokes pytest", items[0][1])


class TestCommandFillGate(unittest.TestCase):
    def test_field_value_gate(self) -> None:
        ok = planner_module._two_pass_field_value_ok
        self.assertTrue(ok("command", RUNNER_COMMAND))
        self.assertTrue(ok("command", "ls -la"))
        self.assertTrue(ok("command", "cd /wt && " + RUNNER_COMMAND))
        # The exact fills run 13's pass 2 produced:
        self.assertFalse(
            ok(
                "command",
                "python -m pytest "
                "freetalon/notes/tests/test_change_request.py -v",
            )
        )
        self.assertFalse(ok("command", "pytest freetalon/notes/tests/ -v"))
        self.assertFalse(ok("command", "./.venv/bin/python -m pytest x"))
        # Non-worktree interpreters are born rejected too:
        self.assertFalse(ok("command", "python3 -m unittest tests.test_x"))
        self.assertFalse(ok("command", "python -m unittest tests.test_x"))
        self.assertFalse(
            ok("command", "/home/seeker/projects/FreeTalon/.venv/bin/python -m unittest tests.test_x")
        )
        self.assertFalse(ok("command", "   "))
        self.assertFalse(ok("command", 42))


class TestTwoPassRunnerAwareFill(unittest.TestCase):
    def _run(self, pass1, router):
        prompts: list[str] = []

        def recording_router(system, user, settings=None):
            prompts.append(user)
            return router(system, user, settings=settings)

        with patch.object(
            planner_module, "call_llm", side_effect=recording_router
        ), patch.object(
            planner_module, "_record_planner_attempt", lambda **kw: None
        ):
            text, stats = planner_module._two_pass_complete(
                pass1,
                settings=_settings(),
                goal_text="Add notes change requests",
                skeleton_phase=False,
                phase="plan",
                attempt=1,
            )
        return text, stats, prompts

    def test_verify_node_fill_is_unittest_runner_never_pytest(self) -> None:
        def router(system, user, settings=None):
            return json.dumps({"command": RUNNER_COMMAND})

        text, stats, prompts = self._run(VERIFY_PASS1, router)
        # The prompt the fill was asked with carries the constraint.
        self.assertTrue(prompts)
        self.assertIn("./.venv/bin/python -m unittest", prompts[0])
        self.assertIn("pytest", prompts[0])
        payload = json.loads(text)
        command = payload["nodes"][0]["inputs"]["command"]
        self.assertEqual(command, RUNNER_COMMAND)
        self.assertNotIn("pytest", command)
        self.assertEqual(stats["fields_filled"], 1)
        # The merged command passes the validator it used to fail.
        node = PlanNode(
            id="step_5",
            objective="verify",
            assigned_claw="bash",
            inputs={"command": command},
        )
        self.assertEqual(
            planner_module._delta_verify_command_error_items([node]), []
        )

    def test_pytest_fill_is_never_merged(self) -> None:
        def router(system, user, settings=None):
            return json.dumps(
                {
                    "command": (
                        "python -m pytest "
                        "freetalon/notes/tests/test_change_request.py -v"
                    )
                }
            )

        text, stats, _prompts = self._run(VERIFY_PASS1, router)
        # Degrades to the unfilled emission, byte-identical --
        # the pytest command is never born into the plan.
        self.assertEqual(text, VERIFY_PASS1)
        self.assertEqual(stats["fields_filled"], 0)

    def test_bare_interpreter_fill_is_never_merged(self) -> None:
        def router(system, user, settings=None):
            return json.dumps(
                {"command": "python3 -m unittest tests.test_notes"}
            )

        text, stats, _prompts = self._run(VERIFY_PASS1, router)
        self.assertEqual(text, VERIFY_PASS1)
        self.assertEqual(stats["fields_filled"], 0)

    def test_complete_plan_makes_no_calls_and_is_byte_identical(
        self,
    ) -> None:
        complete = json.dumps(
            {
                "nodes": [
                    {
                        "id": "step_1",
                        "objective": "List files",
                        "assigned_claw": "bash",
                        "inputs": {"command": "ls"},
                        "criteria": [{"type": "exit_code"}],
                    }
                ]
            }
        )
        calls: list = []
        with patch.object(
            planner_module,
            "call_llm",
            side_effect=lambda *a, **kw: calls.append(1) or "{}",
        ), patch.object(
            planner_module, "_record_planner_attempt", lambda **kw: None
        ):
            text, stats = planner_module._two_pass_complete(
                complete,
                settings=_settings(),
                goal_text=None,
                skeleton_phase=False,
                phase="plan",
                attempt=1,
            )
        self.assertEqual(calls, [])
        self.assertEqual(text, complete)
        self.assertEqual(stats["calls"], 0)


if __name__ == "__main__":
    unittest.main()
