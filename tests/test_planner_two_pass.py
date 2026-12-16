"""Two-pass planner emission (2026-12-15).

Product test 3 at f53182d: the strict envelope eliminated the
empty-claw / missing-criteria / missing-clause classes, and the
residual rejections were claw-conditional `inputs` fields and
criterion payloads emitted hollow (bash command empty ×17,
scaffold target missing ×18, content_intent absent ×18,
file_exists path empty ×18) — requirements JSON Schema can only
express via if/then, which Ollama's schema→GBNF conversion does
not reliably support. Pass 2 completes exactly those fields:
after pass 1 emits a node, code knows its claw, so a short call
per deficient node carries a claw-specific schema in which the
required fields are simply `required`.

These tests pin: the deficiency mirrors (they must track the
validators), the fill-value gate (a fill can never introduce a
new defect of the class it completes), the merge (assembled plan
accepted, fills present, metadata stamped), the degradation
contract (a failed or unusable pass-2 call leaves the emission
byte-identical), and the pass-1/pass-2 persistence records.
"""

from __future__ import annotations

import json
import unittest
from unittest.mock import patch

from freetalon.orchestrator import planner as planner_module
from freetalon.orchestrator.intake import LLMSettings


def _settings(**overrides) -> LLMSettings:
    base = {
        "backend": "ollama",
        "base_url": "http://localhost:11434",
        "model": "test",
    }
    base.update(overrides)
    return LLMSettings(**base)


class TestDeficiencyMirrors(unittest.TestCase):
    def test_bash_command_missing(self) -> None:
        missing = planner_module._node_inputs_missing
        self.assertEqual(
            missing(
                {"assigned_claw": "bash", "inputs": {}},
                skeleton_phase=False,
            ),
            ["command"],
        )
        self.assertEqual(
            missing(
                {"assigned_claw": "bash", "inputs": {"command": "ls"}},
                skeleton_phase=False,
            ),
            [],
        )
        # The cmd alias satisfies the validator the same way.
        self.assertEqual(
            missing(
                {"assigned_claw": "shell_exec", "inputs": {"cmd": "ls"}},
                skeleton_phase=False,
            ),
            [],
        )

    def test_scaffold_target_and_intent(self) -> None:
        missing = planner_module._node_inputs_missing
        node = {"assigned_claw": "scaffold", "inputs": {}}
        self.assertEqual(
            missing(node, skeleton_phase=True),
            ["file_path", "content_intent"],
        )
        # Off the skeleton phase the intent rule does not fire —
        # the basic rule is a skeleton-phase rule.
        self.assertEqual(missing(node, skeleton_phase=False), ["file_path"])
        # inputs.outputs names a target, exactly as the validator reads it.
        self.assertEqual(
            missing(
                {
                    "assigned_claw": "file_writer",
                    "inputs": {"outputs": ["x.py"], "content_intent": "create"},
                },
                skeleton_phase=True,
            ),
            [],
        )
        # A node carrying content needs no intent declaration.
        self.assertEqual(
            missing(
                {
                    "assigned_claw": "scaffold",
                    "inputs": {"file_path": "x.py", "content": "..."},
                },
                skeleton_phase=True,
            ),
            [],
        )

    def test_criterion_payloads(self) -> None:
        missing = planner_module._criterion_payload_missing
        self.assertEqual(missing({"type": "file_exists", "path": ""}), ["path"])
        self.assertEqual(missing({"type": "file_exists", "path": "a.py"}), [])
        self.assertEqual(
            missing({"type": "file_matches", "path": "a.py"}), ["pattern"]
        )
        self.assertEqual(
            missing({"type": "file_matches", "path": "", "pattern": "x"}),
            ["path"],
        )
        self.assertEqual(
            missing({"type": "metric", "name": "", "op": "~~", "value": "3"}),
            ["name", "op", "value"],
        )
        self.assertEqual(
            missing({"type": "metric", "name": "n", "op": ">=", "value": 3}),
            [],
        )
        self.assertEqual(missing({"type": "tests_pass", "suite": ""}), ["suite"])
        self.assertEqual(missing({"type": "custom_check"}), ["name"])
        # A bare exit_code criterion is valid; an empty-string
        # command is the defect.
        self.assertEqual(missing({"type": "exit_code"}), [])
        self.assertEqual(missing({"type": "exit_code", "command": ""}), ["command"])
        # Unknown / typeless criteria are the envelope's business,
        # not pass 2's.
        self.assertEqual(missing({"type": "nope", "path": ""}), [])
        self.assertEqual(missing({"path": ""}), [])
        self.assertEqual(missing("not a dict"), [])

    def test_fill_value_gate(self) -> None:
        ok = planner_module._two_pass_field_value_ok
        self.assertTrue(ok("command", "ls -la"))
        self.assertFalse(ok("command", "   "))
        self.assertFalse(ok("command", 42))
        self.assertTrue(ok("content_intent", "create"))
        self.assertFalse(ok("content_intent", "rewrite"))
        self.assertTrue(ok("op", ">="))
        self.assertFalse(ok("op", "equals"))
        self.assertTrue(ok("value", 3.5))
        self.assertFalse(ok("value", True))
        self.assertFalse(ok("value", "3"))
        self.assertTrue(ok("pattern", "a.*b"))
        self.assertFalse(ok("pattern", "(["))
        self.assertTrue(ok("json_keys", ["a", "b"]))
        self.assertFalse(ok("json_keys", []))
        self.assertFalse(ok("json_keys", ["a", ""]))


PASS1 = json.dumps(
    {
        "nodes": [
            {
                "id": "step_1",
                "objective": "Write the notes module",
                "assigned_claw": "scaffold",
                "inputs": {},
                "outputs": ["notes.py"],
                "criteria": [{"type": "file_exists", "path": ""}],
            },
            {
                "id": "step_2",
                "objective": "Run the notes tests",
                "assigned_claw": "bash",
                "inputs": {},
                "depends_on": ["step_1"],
                "criteria": [{"type": "exit_code"}],
            },
        ]
    }
)


def _fill_router(system, user, settings=None):
    schema = settings.format_schema or {}
    if "nodes" in (schema.get("properties") or {}):
        return PASS1
    required = schema.get("required") or []
    if "file_path" in required:
        return json.dumps({"file_path": "notes.py"})
    if "command" in required:
        return json.dumps({"command": "python3 -m unittest tests.test_notes"})
    if "path" in required:
        return json.dumps({"type": "file_exists", "path": "notes.py"})
    return "{}"


class TestTwoPassComplete(unittest.TestCase):
    def test_merge_and_records(self) -> None:
        records: list[dict] = []
        with patch.object(
            planner_module, "call_llm", side_effect=_fill_router
        ), patch.object(
            planner_module,
            "_record_planner_attempt",
            side_effect=lambda **kw: records.append(kw),
        ):
            text, stats = planner_module._two_pass_complete(
                PASS1,
                settings=_settings(),
                goal_text="Add notes",
                skeleton_phase=False,
                phase="plan",
                attempt=1,
            )
        self.assertEqual(
            stats, {"calls": 3, "fields_filled": 3, "nodes_completed": 2}
        )
        payload = json.loads(text)
        self.assertEqual(
            payload["nodes"][0]["inputs"]["file_path"], "notes.py"
        )
        self.assertEqual(
            payload["nodes"][0]["criteria"][0]["path"], "notes.py"
        )
        self.assertIn("command", payload["nodes"][1]["inputs"])
        phases = [r["phase"] for r in records]
        self.assertEqual(phases[0], "plan/pass1")
        self.assertEqual(phases.count("plan/pass2"), 3)
        # The pass-1 record carries the RAW emission, before fills.
        self.assertEqual(records[0]["response_text"], PASS1)

    def test_unusable_fill_leaves_emission_byte_identical(self) -> None:
        def garbage(system, user, settings=None):
            return "no json here"

        with patch.object(
            planner_module, "call_llm", side_effect=garbage
        ), patch.object(planner_module, "_record_planner_attempt", lambda **kw: None):
            text, stats = planner_module._two_pass_complete(
                PASS1,
                settings=_settings(),
                goal_text=None,
                skeleton_phase=False,
                phase="plan",
                attempt=1,
            )
        self.assertEqual(text, PASS1)
        self.assertEqual(stats["fields_filled"], 0)
        self.assertEqual(stats["calls"], 3)

    def test_complete_plan_makes_no_calls(self) -> None:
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
        ), patch.object(planner_module, "_record_planner_attempt", lambda **kw: None):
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


class TestPassRecordBuffering(unittest.TestCase):
    def test_subphase_records_buffer_under_the_initial_phase(self) -> None:
        # The driver flow plans before any sink is installed; the
        # initial phases' records wait in the pending buffer for
        # the run's sink. A pass record belongs to its phase, so
        # "plan_skeleton/pass1" must buffer exactly like
        # "plan_skeleton" — otherwise the emissions this build
        # exists to persist never reach planner_attempts.jsonl.
        planner_module._PENDING_ATTEMPTS.clear()
        try:
            planner_module._record_planner_attempt(
                phase="plan_skeleton/pass1",
                attempt=1,
                outcome="pass1",
                response_text="{}",
            )
            planner_module._record_planner_attempt(
                phase="replan_skeleton/pass2",
                attempt=1,
                outcome="pass2",
                response_text="{}",
            )
            phases = [
                record["phase"]
                for record in planner_module._PENDING_ATTEMPTS
            ]
            self.assertEqual(phases, ["plan_skeleton/pass1"])
        finally:
            planner_module._PENDING_ATTEMPTS.clear()


class TestRepairLoopIntegration(unittest.TestCase):
    def test_deficient_emission_accepted_after_pass2(self) -> None:
        with patch.object(
            planner_module, "call_llm", side_effect=_fill_router
        ):
            nodes, metadata = planner_module._call_llm_with_repair(
                "sys", "user", _settings(), goal_text=None, repo_root=None
            )
        by_id = {node.id: node for node in nodes}
        self.assertEqual(
            by_id["node-1"].inputs.get("file_path"), "notes.py"
        )
        self.assertEqual(
            by_id["node-1"].criteria[0].get("path"), "notes.py"
        )
        self.assertTrue(by_id["node-2"].inputs.get("command"))
        self.assertEqual(
            metadata.get("two_pass"),
            {"calls": 3, "fields_filled": 3, "nodes_completed": 2},
        )

    def test_caller_schema_disables_pass2(self) -> None:
        # A caller-supplied schema is respected (planner_schema_owned
        # is False): the deficient emission goes to parse untouched
        # and the repair loop — not pass 2 — owns the rejection.
        seen: list[dict] = []

        def fake(system, user, settings=None):
            seen.append(settings.format_schema or {})
            return PASS1

        with patch.object(planner_module, "call_llm", side_effect=fake):
            with self.assertRaises(Exception):
                planner_module._call_llm_with_repair(
                    "sys",
                    "user",
                    _settings(format_schema={"type": "object"}, format_mode="schema"),
                    goal_text=None,
                    repo_root=None,
                    max_repairs=0,
                    max_free_reprompts=0,
                )
        # Every call carried the caller's schema — no pass-2 schema
        # (which would name single fields, never "nodes") appeared.
        self.assertTrue(seen)
        self.assertTrue(
            all(schema == {"type": "object"} for schema in seen)
        )


if __name__ == "__main__":
    unittest.main()
