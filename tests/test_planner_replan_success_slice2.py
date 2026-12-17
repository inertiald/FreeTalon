"""QUEUE #181: re-plan success slice 2 -- prose caps in the grammar.

Discovery (planner_attempts.jsonl, b93c68b batch runs 1-6,
2026-12-16; batch log screening-batch-taskb-b93c68b-2026-12-16):

- Q1: the #179 FIELD LENGTHS paragraph WAS present verbatim in
  all 5 recorded replan_skeleton prompts (25,712-25,758 chars,
  repair prompt 38,668) -- the slice reached the exercised path
  and prose caps did not stop degeneration. Completions 0/6,
  checks 42/102 (separately: completions 0/6; checks 42/102).
- Q2: all 4 degenerate re-plans (55,403-85,454 chars) loop inside
  step_1's "hypothesis" (starts char ~132), in two NEW shapes --
  not the #179 rule-by-rule self-audit:
  (a) runs 1 + 6-retry: a justificatory prose cycle ("This step
      is critical for the overall success of the plan, as it sets
      the foundation for all subsequent work ... By reading the
      files first, we can ensure that the implementation is both
      correct and efficient ...") repeating verbatim;
  (b) runs 2 + 4: one short sentence, then "..", then the brief /
      diagnostics / prompt itself echoed back inside the
      hypothesis string ("Measurement: node node-1; verdict FAIL;
      exit 1; ... NODE SHAPE -- every node MUST be a PlanNode
      object: ... FIELD LENGTHS (hard limits): ..."), cycling.
  The string never closes, so no field_too_long rejection can
  fire pre-parse and the post-hoc repetition detector is the
  first machinery that can act (at 55k-85k chars).
- Q3: the 2 chunked deaths (runs 3, 5) never reached a re-plan:
  initial-plan content_fill for server.py -- run 3 node-3 kept
  emitting scoped edits against the absolute worktree path plus
  a repeated cross-method dispatch-gap (stall abort, 2 identical
  signatures); run 5 node-5 cycled an ungrounded import
  (NotesStore; the module defines NoteStore) plus the same
  dispatch-gap (failed after 3 attempts). A fill-phase family,
  distinct from skeleton degeneration; not this slice's target.

ONE mechanism: the re-plan skeleton call is grammar-constrained
by plan_envelope_schema(strict_nodes=False), whose prose fields
are UNBOUNDED strings -- a looping hypothesis is grammar-legal,
so the decoder never has to close it. The caps existed only as
prompt prose (#179) and post-parse validation.

The slice: plan_envelope_schema(cap_prose_fields=True) types the
validator's own caps (_PROSE_FIELD_CAPS / _ACCEPTANCE_ENTRY_CAP)
into the schema as maxLength, and _call_llm_with_repair installs
that variant ONLY for attempt_phase="replan_skeleton". Every
other caller's schema was byte-identical to before -- until
QUEUE #184 sweep P2 made the caps the envelope default for ALL
callers (see tests/test_sweep_p2_prose_caps_184.py); the
default-shape test below now pins the P2 invariant. These tests
pin the fixtures' shape, the schema variant, and the wiring
(a healthy re-plan is accepted in exactly one call whose
settings carry the capped schema).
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
    _ACCEPTANCE_ENTRY_CAP,
    _PROSE_FIELD_CAPS,
    _response_repetition_detail,
    plan_envelope_schema,
)

SETTINGS = LLMSettings(
    backend="ollama", base_url="http://localhost:11434", model="test"
)

# Run 1's shape, verbatim phrases: step_1's hypothesis becomes a
# justificatory prose cycle and never closes (85,454 chars in the
# record, 98% shingles).
PROSE_LOOP_CYCLE = (
    "This step is critical for the overall success of the plan, "
    "as it sets the foundation for all subsequent work and "
    "ensures that the implementation is grounded in the actual "
    "code structure. By taking this step, we can ensure that the "
    "change request is implemented correctly and efficiently, "
    "and that the existing functionality is preserved. This step "
    "is a prerequisite for all subsequent steps, and its "
    "successful completion is essential for the overall success "
    "of the plan. By reading the files first, we can ensure that "
    "the implementation is both correct and efficient, and that "
    "the existing functionality is preserved. "
)
DEGENERATE_PROSE_LOOP = (
    '{"nodes": [{"id": "step_1", "objective": "Read the existing '
    'notes store and server to ground the edits", "hypothesis": '
    '"The files exist at the correct path under freetalon/notes/ '
    "and can be read to understand the current implementation "
    "before making changes. " + PROSE_LOOP_CYCLE * 60
)

# Runs 2/4's shape, verbatim phrases: a short hypothesis sentence,
# then the brief/diagnostics/prompt echoed inside the string.
PROMPT_ECHO_BLOCK = (
    "Measurement: node node-1; verdict FAIL; exit 1; 0.019s; "
    "failed criterion: exit_code 1 != 0. Error: failed criterion: "
    "exit_code 1 != 0. Captured output from failed node node-1 "
    "(tail): cat: notes/CHANGE_REQUEST.md: No such file or "
    "directory cat: notes/CONTRACT.md: No such file or directory "
    "Instruction: Produce a delta plan. Do not repeat a recorded "
    "failed approach: repeats are detected structurally, by "
    "capability and targets, never by wording. NODE SHAPE -- "
    "every node MUST be a PlanNode object. FIELD LENGTHS (hard "
    "limits): keep each node's objective at most 400 characters "
    "and hypothesis at most 400 characters. JSON Output: "
)
DEGENERATE_PROMPT_ECHO = (
    '{"nodes": [{"id": "step_1", "objective": "Read the existing '
    'notes store and server to ground the edits", "hypothesis": '
    '"Reading the current files reveals the exact code to edit '
    'and the baseline behaviors to preserve.. ' + PROMPT_ECHO_BLOCK * 40
)

# Healthy control at the accepted records' scale (run 6 attempt 1
# began with exactly this step_1 objective; its hypotheses were
# single short sentences).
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


def _node_props(schema):
    return schema["properties"]["nodes"]["items"]["properties"]


class DegenerateFixtureTests(unittest.TestCase):
    def test_prose_loop_fixture_is_flagged(self) -> None:
        self.assertGreater(len(DEGENERATE_PROSE_LOOP), 30_000)
        detail = _response_repetition_detail(DEGENERATE_PROSE_LOOP)
        self.assertIsNotNone(detail)
        self.assertIn("shingles repeat", detail)

    def test_prompt_echo_fixture_is_flagged(self) -> None:
        self.assertGreater(len(DEGENERATE_PROMPT_ECHO), 10_000)
        detail = _response_repetition_detail(DEGENERATE_PROMPT_ECHO)
        self.assertIsNotNone(detail)
        self.assertIn("shingles repeat", detail)

    def test_healthy_control_is_not_flagged(self) -> None:
        self.assertIsNone(_response_repetition_detail(VALID))
        node = json.loads(VALID)["nodes"][0]
        self.assertLessEqual(
            len(node["hypothesis"]), _PROSE_FIELD_CAPS["hypothesis"]
        )
        self.assertLessEqual(
            len(node["objective"]), _PROSE_FIELD_CAPS["objective"]
        )


class CappedSchemaTests(unittest.TestCase):
    def test_capped_variant_types_the_validator_caps(self) -> None:
        props = _node_props(plan_envelope_schema(cap_prose_fields=True))
        self.assertEqual(
            props["objective"]["maxLength"],
            _PROSE_FIELD_CAPS["objective"],
        )
        self.assertEqual(
            props["hypothesis"]["maxLength"],
            _PROSE_FIELD_CAPS["hypothesis"],
        )
        self.assertEqual(
            props["acceptance"]["items"]["maxLength"],
            _ACCEPTANCE_ENTRY_CAP,
        )

    def test_default_schema_has_no_prose_maxlength(self) -> None:
        # SUPERSEDED by QUEUE #184 sweep P2: the caps are now the
        # envelope default on every variant (the audit named the
        # uncapped full-plan / formatter / contract re-ask callers
        # as the class this slice closes). The explicit opt-out
        # cap_prose_fields=False keeps the pre-P2 shape.
        for schema in (
            plan_envelope_schema(cap_prose_fields=False),
            plan_envelope_schema(cap_prose_fields=False, strict_nodes=True),
            plan_envelope_schema(cap_prose_fields=False, require_contract=True),
        ):
            props = _node_props(schema)
            self.assertNotIn("maxLength", props["objective"])
            self.assertNotIn("maxLength", props["hypothesis"])
            self.assertNotIn("maxLength", props["acceptance"]["items"])

    def test_capped_variant_otherwise_matches_default(self) -> None:
        default = plan_envelope_schema()
        capped = plan_envelope_schema(cap_prose_fields=True)
        self.assertEqual(
            capped["properties"]["nodes"]["items"]["required"],
            default["properties"]["nodes"]["items"]["required"],
        )
        self.assertEqual(capped["required"], default["required"])


class ReplanWiringTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def _brief(self):
        # Shaped like the b93c68b runs' briefs (see #179's tests).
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

    def test_replan_call_carries_capped_schema(self) -> None:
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
        props = _node_props(schema)
        self.assertEqual(
            props["hypothesis"]["maxLength"],
            _PROSE_FIELD_CAPS["hypothesis"],
        )
        self.assertEqual(
            props["objective"]["maxLength"],
            _PROSE_FIELD_CAPS["objective"],
        )
        self.assertEqual(
            props["acceptance"]["items"]["maxLength"],
            _ACCEPTANCE_ENTRY_CAP,
        )


if __name__ == "__main__":
    unittest.main()
