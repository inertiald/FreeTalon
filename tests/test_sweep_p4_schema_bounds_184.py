"""QUEUE #184 sweep P4: grammar bounds for the small schema'd surfaces.

The #184 audit (emission-surface-sweep-2026-12-17, at e41f907)
found grammar-enforced bounds on only 2/19 live surfaces. Its
P4 row named the schema'd small surfaces whose main fields were
unbounded in the grammar:

  #9  two-pass field completion — _TWO_PASS_FIELD_SCHEMAS were
      bare {"type": "string"}; bounds existed only as enums on
      op / content_intent, plus the 512 num_predict fuse.
  #17 critic verdict — critic_verdict_schema bounded only the
      verdict enum; reason and evidence strings unbounded.
  #12/#14 content fill (+ #13 chunked, which inherits fill
      settings) — no grammar at all: _content_fill_settings
      forced format_mode="json", so no field could be bounded.

P4 makes the bounds a property of the shared schema builders,
so every caller inherits them at build time: the two-pass field
schema dict (used by the inputs branch, the criterion branch,
and the clause companion), critic_verdict_schema(), and the
new _fill_payload_schema() installed by _content_fill_settings
(the one settings derivation both fill paths share).

Caps are named constants beside each builder. Payload-carrying
strings (fill content / search / replace) deliberately carry
NO maxLength — a whole file has no field-length contract; the
num_predict fuse and the truncation-repair budgets bound them.
These tests pin the bounded shapes per audit row, the wiring
(settings -> transport payload), and the deliberate exceptions.
"""

from __future__ import annotations

import unittest

from freetalon.orchestrator import planner as planner_module
from freetalon.orchestrator.critic import critic_verdict_schema
from freetalon.orchestrator.intake import LLMSettings
from freetalon.orchestrator.planner import (
    _FILL_ANCHOR_CAP,
    _FILL_EDITS_MAX_ITEMS,
    _TWO_PASS_FIELD_CAPS,
    _TWO_PASS_FIELD_SCHEMAS,
    _TWO_PASS_JSON_KEY_CAP,
    _TWO_PASS_JSON_KEYS_MAX_ITEMS,
    _fill_payload_schema,
)


class TestTwoPassFieldSchemaBounds(unittest.TestCase):
    """Audit #9: every bare string field gains a maxLength."""

    def test_every_string_field_is_capped(self) -> None:
        for field, cap in _TWO_PASS_FIELD_CAPS.items():
            schema = _TWO_PASS_FIELD_SCHEMAS[field]
            self.assertEqual(schema["type"], "string", field)
            self.assertEqual(schema["maxLength"], cap, field)

    def test_no_bare_string_field_remains(self) -> None:
        for field, schema in _TWO_PASS_FIELD_SCHEMAS.items():
            if schema.get("type") == "string" and "enum" not in schema:
                self.assertIn("maxLength", schema, field)

    def test_sha256_cap_is_the_digest_length(self) -> None:
        # A sha256 hex digest is exactly 64 chars: the grammar
        # bound is the field's own contract, not a round number.
        self.assertEqual(_TWO_PASS_FIELD_SCHEMAS["sha256"]["maxLength"], 64)

    def test_json_keys_bounded_in_count_and_item_length(self) -> None:
        schema = _TWO_PASS_FIELD_SCHEMAS["json_keys"]
        self.assertEqual(schema["maxItems"], _TWO_PASS_JSON_KEYS_MAX_ITEMS)
        self.assertEqual(schema["items"]["maxLength"], _TWO_PASS_JSON_KEY_CAP)

    def test_enum_and_number_fields_unchanged(self) -> None:
        # Value bounds already present stay exactly as they were;
        # P4 adds length bounds, it does not re-decide enums.
        self.assertIn("enum", _TWO_PASS_FIELD_SCHEMAS["op"])
        self.assertNotIn("maxLength", _TWO_PASS_FIELD_SCHEMAS["op"])
        self.assertEqual(_TWO_PASS_FIELD_SCHEMAS["value"], {"type": "number"})

    def test_assembled_call_schemas_carry_the_bounds(self) -> None:
        # The shape _two_pass_complete actually sends: a per-call
        # object assembled from the shared dict (inputs branch).
        schema = {
            "type": "object",
            "properties": {
                field: dict(_TWO_PASS_FIELD_SCHEMAS[field])
                for field in ("command", "file_path")
            },
            "required": ["command", "file_path"],
        }
        self.assertEqual(
            schema["properties"]["command"]["maxLength"],
            _TWO_PASS_FIELD_CAPS["command"],
        )
        self.assertEqual(
            schema["properties"]["file_path"]["maxLength"],
            _TWO_PASS_FIELD_CAPS["file_path"],
        )


class TestCriticVerdictSchemaBounds(unittest.TestCase):
    """Audit #17: reason and evidence gain grammar bounds."""

    def test_reason_capped_at_one_line_convention(self) -> None:
        schema = critic_verdict_schema()
        self.assertEqual(schema["properties"]["reason"]["maxLength"], 400)

    def test_evidence_string_and_items_capped(self) -> None:
        evidence = critic_verdict_schema()["properties"]["evidence"]
        string_form, array_form = evidence["anyOf"]
        self.assertEqual(string_form["maxLength"], 2000)
        self.assertEqual(array_form["maxItems"], 32)
        self.assertEqual(array_form["items"]["maxLength"], 2000)

    def test_verdict_enum_and_required_unchanged(self) -> None:
        schema = critic_verdict_schema()
        self.assertEqual(
            schema["properties"]["verdict"]["enum"], ["substantive", "hollow"]
        )
        self.assertEqual(schema["required"], ["verdict", "reason"])


class TestFillPayloadSchemaBounds(unittest.TestCase):
    """Audit #12/#14 (+#13): fill gains a grammar, with bounds."""

    def test_settings_install_schema_mode_and_payload_schema(self) -> None:
        effective = planner_module._content_fill_settings(
            LLMSettings(format_schema={"type": "object"})
        )
        self.assertEqual(effective.format_mode, "schema")
        self.assertEqual(effective.format_schema, _fill_payload_schema())

    def test_anchor_capped_and_position_enumerated(self) -> None:
        props = _fill_payload_schema()["properties"]
        self.assertEqual(props["anchor"]["maxLength"], _FILL_ANCHOR_CAP)
        self.assertEqual(
            props["position"]["enum"], list(planner_module._EDIT_POSITIONS)
        )

    def test_edits_bounded_in_count_with_pair_shape(self) -> None:
        edits = _fill_payload_schema()["properties"]["edits"]
        self.assertEqual(edits["maxItems"], _FILL_EDITS_MAX_ITEMS)
        self.assertEqual(edits["items"]["required"], ["search", "replace"])

    def test_no_required_keys_shape_judge_unchanged(self) -> None:
        # Which form a payload must take depends on the node's
        # intent; _fill_payload_shape remains that judge. The
        # grammar bounds fields, it does not pick the form.
        self.assertNotIn("required", _fill_payload_schema())

    def test_payload_carriers_deliberately_uncapped(self) -> None:
        # content / search / replace carry whole files and code
        # snippets: no field-length contract exists for them, and
        # a grammar cap would forbid legitimate files. Their
        # bound stays the num_predict fuse + truncation budgets.
        props = _fill_payload_schema()["properties"]
        self.assertNotIn("maxLength", props["content"])
        item_props = props["edits"]["items"]["properties"]
        self.assertNotIn("maxLength", item_props["search"])
        self.assertNotIn("maxLength", item_props["replace"])

    def test_chunked_done_flag_is_speakable(self) -> None:
        # The chunked prose form (#13) answers {content, done}
        # under these same settings; done must be in the schema.
        props = _fill_payload_schema()["properties"]
        self.assertEqual(props["done"], {"type": "boolean"})


if __name__ == "__main__":
    unittest.main()
