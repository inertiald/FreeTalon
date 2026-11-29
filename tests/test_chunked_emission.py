"""Chunked plan emission (2026-11-29 panel design).

The panel's convergent answer to the 48K-truncation death
(planner-emission failures 3/16 on 2026-11-28): (a) a
skeleton/manifest first — file list + intent per file, no
payloads; (b) each file's payload in a separate bounded turn;
(c) atomicity over salvage — a plan is never partially applied;
if any chunk fails or truncates, nothing is applied and only
the failed plan's RECORD survives.

Behind FREETALON_CHUNKED_EMISSION_ENABLED (default off). Tested
here at the levels it operates:

- the flag's env parsing (the house truthy style);
- the manifest: built from skeleton nodes (and from raw node
  dicts), carrying file + intent and NO payload values, and
  validated (payload keys, missing files, duplicate ids);
- the assembler: bounded chunks (oversized refused), truncated
  chunks (not one complete JSON object) recorded as failures,
  assembly returning every payload in manifest order only when
  complete — and raising, returning nothing, when any chunk
  failed, truncated, or is missing;
- the planner wiring in _fill_plan_contents, with
  _fill_node_payload mocked: flag ON, a pre-filled skeleton node
  does NOT stand — it is stripped and re-filled in its own turn
  (one bounded turn per file, two files = two turns), and a
  failure in the second file's turn aborts the whole fill with
  ChunkedEmissionError (zero application: no filled dicts are
  returned); flag OFF, the same pre-filled plan returns None
  exactly as before this plumbing existed and no fill is called.
"""

from __future__ import annotations

import contextlib
import json
import os
import unittest
from pathlib import Path
from unittest.mock import patch

from freetalon.orchestrator.chunked_emission import (
    ChunkedEmissionError,
    ChunkedPlanAssembler,
    assemble_chunked_payloads,
    build_plan_manifest,
    chunked_emission_enabled,
    validate_plan_manifest,
)
from freetalon.orchestrator.intake import LLMResponseError
from freetalon.orchestrator.models import PlanNode
from freetalon.orchestrator import planner as planner_module


@contextlib.contextmanager
def _flag(value):
    with patch.dict(os.environ, {}, clear=False):
        os.environ.pop("FREETALON_CHUNKED_EMISSION_ENABLED", None)
        if value is not None:
            os.environ["FREETALON_CHUNKED_EMISSION_ENABLED"] = value
        yield


def _write_node(node_id: str, target: str, content=None) -> PlanNode:
    inputs: dict = {"file_path": target, "content_intent": "create"}
    if content is not None:
        inputs["content"] = content
    return PlanNode(
        id=node_id,
        objective=f"Write {target}.",
        assigned_claw="scaffold",
        inputs=inputs,
        criteria=[{"type": "file_exists", "path": target}],
    )


class ChunkedFlagTests(unittest.TestCase):
    def test_env_parsing_matches_the_house_switch_style(self) -> None:
        with _flag(None):
            self.assertFalse(chunked_emission_enabled())
        for truthy in ("1", "true", "TRUE", "yes", "on", " On "):
            with _flag(truthy):
                self.assertTrue(chunked_emission_enabled(), truthy)
        for falsy in ("0", "false", "off", "", "banana"):
            with _flag(falsy):
                self.assertFalse(chunked_emission_enabled(), falsy)

    def test_error_is_an_llm_response_error(self) -> None:
        # Callers that catch LLMResponseError (plan_task_intent's
        # recorded-failure path above all) must see chunked
        # failures unchanged in kind.
        self.assertTrue(issubclass(ChunkedEmissionError, LLMResponseError))


class ManifestTests(unittest.TestCase):
    def test_manifest_is_file_list_and_intent_with_no_payloads(self) -> None:
        nodes = [
            _write_node("step_1", "app.py", content="SECRET PAYLOAD"),
            _write_node("step_2", "test_app.py", content="OTHER PAYLOAD"),
            PlanNode(
                id="step_3",
                objective="Run the tests.",
                assigned_claw="bash",
                inputs={"command": "python -m unittest"},
            ),
        ]
        manifest = build_plan_manifest(nodes)
        self.assertEqual(
            [(e["node_id"], e.get("file_path"), e.get("content_intent")) for e in manifest],
            [
                ("step_1", "app.py", "create"),
                ("step_2", "test_app.py", "create"),
                ("step_3", None, None),
            ],
        )
        rendered = json.dumps(manifest)
        self.assertNotIn("SECRET PAYLOAD", rendered)
        self.assertNotIn("OTHER PAYLOAD", rendered)
        for entry in manifest:
            for key in ("content", "edits", "anchor"):
                self.assertNotIn(key, entry)
        self.assertEqual(validate_plan_manifest(manifest), [])

    def test_manifest_from_raw_dicts_matches(self) -> None:
        manifest = build_plan_manifest(
            [
                {
                    "id": "step_1",
                    "objective": "Write app.py.",
                    "assigned_claw": "scaffold",
                    "inputs": {
                        "file_path": "app.py",
                        "content_intent": "create",
                        "content": "PAYLOAD",
                    },
                }
            ]
        )
        self.assertEqual(manifest[0]["file_path"], "app.py")
        self.assertNotIn("PAYLOAD", json.dumps(manifest))

    def test_manifest_validation_rejects_payloads_and_missing_files(self) -> None:
        bad = [
            {"node_id": "a", "kind": "write", "file_path": "x.py", "content": "p"},
            {"node_id": "a", "kind": "write", "file_path": "y.py"},
            {"node_id": "b", "kind": "write", "file_path": ""},
        ]
        errors = validate_plan_manifest(bad)
        self.assertTrue(any("payload key" in e for e in errors), errors)
        self.assertTrue(any("duplicate" in e for e in errors), errors)
        self.assertTrue(any("names no file" in e for e in errors), errors)
        self.assertTrue(any("empty" in e for e in validate_plan_manifest([])))


class AssemblerTests(unittest.TestCase):
    def _manifest(self):
        return build_plan_manifest(
            [_write_node("step_1", "app.py"), _write_node("step_2", "test_app.py")]
        )

    def test_complete_chunks_assemble_in_manifest_order(self) -> None:
        pairs = assemble_chunked_payloads(
            self._manifest(),
            {
                "step_2": json.dumps({"content": "tests"}),
                "step_1": json.dumps({"content": "app"}),
            },
        )
        self.assertEqual(
            pairs,
            [("step_1", {"content": "app"}), ("step_2", {"content": "tests"})],
        )

    def test_truncated_chunk_means_zero_application(self) -> None:
        assembler = ChunkedPlanAssembler(self._manifest())
        self.assertTrue(assembler.add_chunk("step_1", json.dumps({"content": "app"})))
        # The 48K death's shape, in miniature: a turn cut off
        # mid-string is not one complete JSON object.
        self.assertFalse(
            assembler.add_chunk("step_2", '{"content": "def test_')
        )
        with self.assertRaises(ChunkedEmissionError) as caught:
            assembler.assemble()
        # Record-level salvage only: both attempts are on the
        # record, the accepted chunk included — and nothing was
        # returned to apply.
        records = caught.exception.chunk_records
        self.assertEqual([(r.node_id, r.ok) for r in records], [("step_1", True), ("step_2", False)])

    def test_missing_chunk_means_zero_application(self) -> None:
        with self.assertRaises(ChunkedEmissionError):
            assemble_chunked_payloads(
                self._manifest(), {"step_1": json.dumps({"content": "app"})}
            )

    def test_oversized_chunk_is_refused_as_unbounded(self) -> None:
        assembler = ChunkedPlanAssembler(self._manifest(), max_chunk_chars=20)
        self.assertFalse(
            assembler.add_chunk("step_1", json.dumps({"content": "x" * 64}))
        )
        with self.assertRaises(ChunkedEmissionError):
            assembler.assemble()


class PlannerWiringTests(unittest.TestCase):
    """_fill_plan_contents with _fill_node_payload mocked."""

    def _nodes(self):
        return [
            _write_node("step_1", "app.py", content="prefilled app"),
            _write_node("step_2", "test_app.py", content="prefilled tests"),
        ]

    def _fill(self, nodes):
        return planner_module._fill_plan_contents(
            nodes,
            settings=None,
            goal_text="Build the thing.",
            repo_root=None,
            clauses=None,
            spec_section="",
            inventory_section="",
        )

    def test_flag_off_prefilled_plan_stands_exactly_as_before(self) -> None:
        with _flag(None), patch.object(
            planner_module, "_fill_node_payload"
        ) as fill:
            self.assertIsNone(self._fill(self._nodes()))
            fill.assert_not_called()

    def test_flag_on_prefilled_nodes_are_refilled_one_turn_per_file(self) -> None:
        calls = []

        def fake_fill(node, intent, **kwargs):
            calls.append((node.id, (node.inputs or {}).get("content")))
            candidate = node.model_dump(mode="json")
            candidate["inputs"] = {
                "file_path": (node.inputs or {}).get("file_path"),
                "content": f"filled {node.id}",
            }
            return candidate, 1

        with _flag("1"), patch.object(
            planner_module, "_fill_node_payload", side_effect=fake_fill
        ):
            result = self._fill(self._nodes())
        self.assertIsNotNone(result)
        filled_dicts, attempts, prefilled, _rerouted = result
        # One bounded turn per file — and the pre-filled payloads
        # the skeleton turn carried were stripped before the
        # fill saw the nodes, never applied as-is.
        self.assertEqual([c[0] for c in calls], ["step_1", "step_2"])
        self.assertEqual([c[1] for c in calls], [None, None])
        self.assertEqual(prefilled, [])
        self.assertEqual(
            [d["inputs"]["content"] for d in filled_dicts],
            ["filled step_1", "filled step_2"],
        )

    def test_flag_on_second_chunk_failure_applies_nothing(self) -> None:
        def fake_fill(node, intent, **kwargs):
            if node.id == "step_2":
                raise LLMResponseError("chunk truncated at 48K")
            candidate = node.model_dump(mode="json")
            candidate["inputs"] = {
                "file_path": (node.inputs or {}).get("file_path"),
                "content": "filled step_1",
            }
            return candidate, 1

        with _flag("1"), patch.object(
            planner_module, "_fill_node_payload", side_effect=fake_fill
        ):
            with self.assertRaises(ChunkedEmissionError) as caught:
                self._fill(self._nodes())
        self.assertIn("not applied", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
