"""QUEUE #183: re-plan success slice 3 -- the empty-claw rejection.

Discovery (planner_attempts.jsonl, e41f907 incumbent batch runs
1-6, 2026-12-16; batch log screening-batch-taskb-e41f907-2026-12-16;
completions 0/6, checks 42/102, reported separately):

- Q1 (grammar): the re-plan skeleton call ran clause_mode="delta",
  so _call_llm_with_repair installed plan_envelope_schema with
  strict_nodes=False: node required was only ["id", "objective"],
  assigned_claw's enum INCLUDED "" (PlanNode's default), and
  criteria was not required at all. Across 52 parseable
  replan_skeleton attempts, 449 of 449 emitted nodes carried ONLY
  {id, objective, hypothesis} -- assigned_claw ABSENT (parse reads
  the absence as "", hence the validator's "unknown claw ''")
  and criteria absent. The initial plan_skeleton/pass1 nodes in
  the same runs, emitted under the strict full-plan grammar,
  were 21 of 21 complete (real claw + criteria). The validator's
  repair note already named the claw enum on every rejection;
  the model repeated the identical shape for 3-4 repair attempts
  in every re-plan call -- the note channel was measured, and it
  does not move this failure.
- Q2 (inheritance): NO code path inherits assigned_claw (or
  criteria) from the node being re-planned. The brief carries the
  ONE failed node (node-1, claw "bash"); the delta nodes are new
  step_N ids whose objectives restate the whole original plan
  (step_1..step_5 objectives repeated up to 50 nodes per attempt),
  so there is no stable identity to inherit by -- an objective
  match would fabricate claws for the repeated copies. Rejected
  as this slice's mechanism on that evidence.
- Q3 (run 3): NOT a distinct mechanism. Its terminal was the
  repair-stagnation stall (fingerprint adafa849a377d9aa) because
  its last two re-plan calls repeated a materially identical
  1-node, 524-char empty-claw skeleton; the underlying attempts
  are the same 449/449 shape (run 1 also had a stall sub-episode,
  fingerprint 08cbcbe37ca4459f). Which fail-fast detector ends a
  run differs; the rejected shape does not.

ONE mechanism: the fields the validator requires on a re-plan
node were grammar-OPTIONAL on the only path that emits re-plan
nodes, and nothing downstream supplies them.

The slice: _call_llm_with_repair installs the strict node
variant (strict_nodes=True) for attempt_phase="replan_skeleton"
as it already did for clause_mode="full" -- each node requires
assigned_claw (enum over the registry WITHOUT "") and criteria
(minItems 1, typed), with the frozen clause ids injected when
clauses are supplied, and slice 2's prose caps retained. Every
other caller's schema is byte-identical to before. These tests
pin the recorded fixture's shape, the strict variant's terms,
the default's unchanged shape, and the wiring (a healthy
re-plan is accepted in exactly one call whose settings carry
the strict + capped schema).
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from freetalon.orchestrator import planner as planner_module
from freetalon.orchestrator.intake import LLMSettings
from freetalon.orchestrator.planner import (
    _PROSE_FIELD_CAPS,
    _CRITERION_TYPES,
    KNOWN_CLAW_NAMES,
    plan_envelope_schema,
)

SETTINGS = LLMSettings(
    backend="ollama", base_url="http://localhost:11434", model="test"
)

# The recorded re-plan shape (all 6 runs, every parseable attempt):
# step_1's hypothesis is the original node's hypothesis with the
# brief's measurement text appended inside the same string; the
# node carries no other fields.
EMPTY_CLAW_NODE = {
    "id": "step_1",
    "objective": "Read the existing notes store and server to ground the edits",
    "hypothesis": (
        "Reading the current files reveals the exact code to edit "
        "for tags, filtering, and bulk create.. Measurement: node "
        "node-1; verdict FAIL; exit 1; 0.019s; failed criterion: "
        "exit_code 1 != 0."
    ),
}
EMPTY_CLAW_RESPONSE = json.dumps({"nodes": [EMPTY_CLAW_NODE]})

# Healthy control: slice 2's VALID shape (a complete node).
VALID = json.dumps(
    {
        "nodes": [
            {
                "id": "step_1",
                "objective": (
                    "Read the existing notes store and server "
                    "to ground the edits"
                ),
                "hypothesis": (
                    "The files exist under freetalon/notes/ and "
                    "reading them grounds the edits."
                ),
                "depends_on": [],
                "assigned_claw": "bash",
                "inputs": {"command": "true"},
                "outputs": [],
                "acceptance": ["The step's effect holds."],
                "criteria": [{"type": "exit_code", "equals": 0}],
                "error": None,
            }
        ],
        "metadata": {},
    }
)


def _node_items(schema):
    return schema["properties"]["nodes"]["items"]


def _node_props(schema):
    return _node_items(schema)["properties"]


def _violates_strict_terms(node, schema) -> list[str]:
    """The strict grammar's per-node terms, checked by hand."""
    items = _node_items(schema)
    problems = []
    for field in items["required"]:
        if field not in node:
            problems.append(f"missing required {field}")
    claw = node.get("assigned_claw")
    if claw is not None and claw not in _node_props(schema)["assigned_claw"]["enum"]:
        problems.append(f"claw {claw!r} outside enum")
    criteria = node.get("criteria")
    if isinstance(criteria, list) and len(criteria) < _node_props(schema)["criteria"].get("minItems", 0):
        problems.append("criteria below minItems")
    return problems


class RecordedFixtureTests(unittest.TestCase):
    def test_empty_claw_fixture_shape(self) -> None:
        node = json.loads(EMPTY_CLAW_RESPONSE)["nodes"][0]
        self.assertEqual(sorted(node), ["hypothesis", "id", "objective"])
        self.assertNotIn("assigned_claw", node)
        self.assertNotIn("criteria", node)

    def test_fixture_is_legal_under_the_old_loose_schema(self) -> None:
        # The pre-slice re-plan grammar: required id/objective only,
        # "" inside the claw enum -- the fixture violates nothing.
        loose = plan_envelope_schema()
        self.assertEqual(_violates_strict_terms(EMPTY_CLAW_NODE, loose), [])
        self.assertIn("", _node_props(loose)["assigned_claw"]["enum"])

    def test_fixture_violates_the_strict_terms(self) -> None:
        strict = plan_envelope_schema(strict_nodes=True)
        problems = _violates_strict_terms(EMPTY_CLAW_NODE, strict)
        self.assertIn("missing required assigned_claw", problems)
        self.assertIn("missing required criteria", problems)


class StrictReplanSchemaTests(unittest.TestCase):
    def test_strict_terms(self) -> None:
        schema = plan_envelope_schema(strict_nodes=True)
        items = _node_items(schema)
        self.assertEqual(
            items["required"],
            ["id", "objective", "assigned_claw", "criteria"],
        )
        self.assertEqual(
            _node_props(schema)["assigned_claw"]["enum"],
            sorted(KNOWN_CLAW_NAMES),
        )
        self.assertNotIn("", _node_props(schema)["assigned_claw"]["enum"])
        criteria = _node_props(schema)["criteria"]
        self.assertEqual(criteria["minItems"], 1)
        self.assertEqual(criteria["items"]["required"], ["type"])
        self.assertEqual(
            criteria["items"]["properties"]["type"]["enum"],
            sorted(_CRITERION_TYPES),
        )

    def test_default_schema_unchanged(self) -> None:
        schema = plan_envelope_schema()
        self.assertEqual(_node_items(schema)["required"], ["id", "objective"])
        self.assertIn("", _node_props(schema)["assigned_claw"]["enum"])
        self.assertNotIn("minItems", _node_props(schema)["criteria"])

    def test_healthy_control_satisfies_strict_terms(self) -> None:
        node = json.loads(VALID)["nodes"][0]
        strict = plan_envelope_schema(strict_nodes=True)
        self.assertEqual(_violates_strict_terms(node, strict), [])


class ReplanWiringTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def _brief(self):
        return {
            "goal": {"objective": "Verify the notes change request."},
            "plan_id": "p1",
            "plan_version": 2,
            "failed_nodes": [],
            "failing_tests": [
                "test_notes.NotesChangeTests.test_filter_by_tag"
            ],
            "measurements": [],
            "memory": [],
            "remaining_budget": {},
            "workspace": str(self.root),
        }

    def test_replan_call_carries_strict_and_capped_schema(self) -> None:
        seen = []

        def fake_call_llm(system_prompt, user_prompt, settings=None):
            seen.append(settings)
            return VALID

        with mock.patch.object(planner_module, "call_llm", fake_call_llm):
            nodes = planner_module.replan_from_brief(
                self._brief(), settings=SETTINGS, repo_root=self.root
            )
        self.assertEqual(len(nodes), 1)
        self.assertEqual(len(seen), 1)
        schema = seen[0].format_schema
        self.assertIsNotNone(schema)
        items = _node_items(schema)
        # Slice 3: strict terms on the re-plan skeleton call.
        self.assertEqual(
            items["required"],
            ["id", "objective", "assigned_claw", "criteria"],
        )
        self.assertNotIn("", _node_props(schema)["assigned_claw"]["enum"])
        self.assertEqual(_node_props(schema)["criteria"]["minItems"], 1)
        # Slice 2 preserved: prose caps still typed into this schema.
        self.assertEqual(
            _node_props(schema)["hypothesis"]["maxLength"],
            _PROSE_FIELD_CAPS["hypothesis"],
        )
        self.assertEqual(
            _node_props(schema)["objective"]["maxLength"],
            _PROSE_FIELD_CAPS["objective"],
        )


if __name__ == "__main__":
    unittest.main()
