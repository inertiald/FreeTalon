"""QUEUE #187: re-plan empty-command slice -- two-pass on replan_skeleton.

Discovery (planner_attempts.jsonl, b1ac069 Task B batch runs 1-6,
2026-12-17; batch log screening-batch-taskb-b1ac069-2026-12-17;
completions 0/6, checks 102/102, reported separately):

- 204 of 204 replan_skeleton attempts across the 6 runs were
  REJECTED. 274 bash/shell_exec nodes were emitted in parseable
  re-plan attempts; 274 of 274 carried inputs={"clauses": ...}
  and NO command (missing, not an empty string); 0 carried one.
- The strict re-plan grammar (#183, plan_envelope_schema
  strict_nodes=True) requires id/objective/assigned_claw/criteria
  and types inputs ONLY for the clauses declaration: command is a
  claw-conditional inputs field, which JSON Schema expresses only
  via if/then -- the Ollama schema->GBNF conversion does not
  reliably support that (the two-pass section's own record), and
  a minLength on an optional property never fires on an omitted
  one (274 of 274 omissions). Grammar cannot close this class.
- No deterministic machinery supplied the command on this path:
  the two-pass completion that fills exactly this field on the
  full-plan path was gated to clause_mode="full" ("Delta replans
  ... never enter here"), and no code inherits a command from the
  restated node. The validator (_validate_bash_command) rejected
  after the fact, every attempt, every run.
- Run 4 is the same family, not a separate class: its 24 attempts
  carry the four claw-conditional codes (command, criteria
  payload, missing_target, skeleton_intent -- 18 records each),
  and the stagnation tracker ended the call early (the detector
  working, cf. the #184 sweep's RF-1). The other runs ended on
  retries-exhausted with command the dominant code (27 of 36
  rejected attempts per run).

The slice: _call_llm_with_repair now runs the per-node two-pass
completion for attempt_phase="replan_skeleton" as well, with
clauses passed ONLY on the full-plan path -- a delta's clause
coverage rule is the brief's required set, not the full frozen
list, so clause completion and verifier synthesis stay
full-plan-only. Every other caller is byte-identical to before.
These tests pin the recorded fixture's shape, the grammar's
inability to type the field, the wiring (a deficient re-plan
emission is accepted after exactly one pass-2 fill), the delta
clause scoping, the non-replan delta caller's unchanged
behaviour, and the degradation contract (an unusable fill leaves
the emission untouched and the validator still rejects).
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


# The recorded shape, verbatim from run 1's planner_attempts.jsonl
# (run-20261217T122229Z-e493a9, first replan_skeleton attempt):
# a bash node whose inputs carry ONLY the clauses declaration.
RECORDED_NODE = {
    "assigned_claw": "bash",
    "criteria": [{"type": "exit_code"}],
    "id": "step_1",
    "objective": "Read the existing notes store and server to ground the edits.",
    "hypothesis": (
        "Inspecting the current code reveals the exact definitions "
        "and dispatch to extend."
    ),
    "inputs": {"clauses": {"implements": [], "verifies": []}},
    "outputs": [],
    "timeout_s": 60,
}
RECORDED_RESPONSE = json.dumps({"nodes": [RECORDED_NODE]})


def _router_factory(seen, fill):
    def router(system, user, settings=None):
        schema = settings.format_schema or {}
        seen.append(schema)
        if "nodes" in (schema.get("properties") or {}):
            return RECORDED_RESPONSE
        return fill(schema)

    return router


def _command_fill(schema):
    if "command" in (schema.get("required") or []):
        return json.dumps({"command": "true"})
    return "{}"


class RecordedFixtureTests(unittest.TestCase):
    def test_recorded_bash_node_has_no_command(self) -> None:
        node = json.loads(RECORDED_RESPONSE)["nodes"][0]
        self.assertEqual(sorted(node["inputs"]), ["clauses"])
        self.assertNotIn("command", node["inputs"])
        self.assertNotIn("cmd", node["inputs"])

    def test_deficiency_mirror_names_command(self) -> None:
        self.assertEqual(
            planner_module._node_inputs_missing(
                RECORDED_NODE, skeleton_phase=True
            ),
            ["command"],
        )

    def test_strict_grammar_cannot_type_the_command_field(self) -> None:
        # The #183 strict variant types inputs for the clauses
        # declaration only: command is not a node property, inputs
        # is not required per-node, and no inputs property types
        # command -- so no grammar term fires on its omission.
        schema = planner_module.plan_envelope_schema(strict_nodes=True)
        items = schema["properties"]["nodes"]["items"]
        self.assertNotIn("inputs", items["required"])
        inputs_props = items["properties"]["inputs"].get("properties") or {}
        self.assertEqual(sorted(inputs_props), ["clauses"])


class ReplanTwoPassWiringTests(unittest.TestCase):
    def test_deficient_replan_emission_accepted_after_pass2(self) -> None:
        seen: list = []
        with patch.object(
            planner_module,
            "call_llm",
            side_effect=_router_factory(seen, _command_fill),
        ):
            nodes, metadata = planner_module._call_llm_with_repair(
                "sys",
                "user",
                _settings(),
                goal_text=None,
                repo_root=None,
                skeleton=True,
                clause_mode="delta",
                attempt_phase="replan_skeleton",
            )
        self.assertEqual(len(nodes), 1)
        self.assertEqual(nodes[0].inputs.get("command"), "true")
        self.assertEqual(
            metadata.get("two_pass"),
            {"calls": 1, "fields_filled": 1, "nodes_completed": 1},
        )
        # Exactly two LLM calls: the pass-1 emission and one
        # claw-specific pass-2 fill whose schema requires command.
        self.assertEqual(len(seen), 2)
        self.assertEqual(seen[1].get("required"), ["command"])

    def test_clause_completion_stays_full_plan_only(self) -> None:
        # A frozen clause list is supplied and the emission covers
        # none of it. On the delta path pass 2 must NOT produce
        # clause declarations or synthesize a verifier companion:
        # the only fill is the node's command, and the node count
        # is unchanged.
        clauses = [
            {"id": "C01-1-tags-on-notes", "heading": "Tags on notes"},
            {"id": "C02-2-filtered-listing", "heading": "Filtered listing"},
        ]
        seen: list = []
        with patch.object(
            planner_module,
            "call_llm",
            side_effect=_router_factory(seen, _command_fill),
        ):
            nodes, _metadata = planner_module._call_llm_with_repair(
                "sys",
                "user",
                _settings(),
                goal_text=None,
                repo_root=None,
                skeleton=True,
                clause_mode="delta",
                attempt_phase="replan_skeleton",
                clauses=clauses,
            )
        self.assertEqual(len(nodes), 1)
        for schema in seen:
            required = schema.get("required") or []
            self.assertNotIn("implements", required)
            self.assertNotIn("verifies", required)

    def test_non_replan_delta_caller_still_skips_pass2(self) -> None:
        seen: list = []
        with patch.object(
            planner_module,
            "call_llm",
            side_effect=_router_factory(seen, _command_fill),
        ):
            with self.assertRaises(Exception):
                planner_module._call_llm_with_repair(
                    "sys",
                    "user",
                    _settings(),
                    goal_text=None,
                    repo_root=None,
                    skeleton=True,
                    clause_mode="delta",
                    attempt_phase="delta_other",
                    max_repairs=0,
                    max_free_reprompts=0,
                )
        # Every call carried the envelope schema (it has a "nodes"
        # property); no claw-specific fill schema ever appeared.
        self.assertTrue(seen)
        for schema in seen:
            self.assertIn("nodes", schema.get("properties") or {})

    def test_unusable_fill_leaves_validator_rejection(self) -> None:
        def garbage_fill(schema):
            return "no json here"

        seen: list = []
        with patch.object(
            planner_module,
            "call_llm",
            side_effect=_router_factory(seen, garbage_fill),
        ):
            with self.assertRaises(Exception) as ctx:
                planner_module._call_llm_with_repair(
                    "sys",
                    "user",
                    _settings(),
                    goal_text=None,
                    repo_root=None,
                    skeleton=True,
                    clause_mode="delta",
                    attempt_phase="replan_skeleton",
                    max_repairs=0,
                    max_free_reprompts=0,
                )
        self.assertIn("non-empty 'command' string", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
