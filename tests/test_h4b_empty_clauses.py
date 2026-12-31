"""H4-B (2026-12-31): empty frozen clause list = unsupplied.

h4-p1 died in planning: its change request has no ``## `` headings,
so clauses_for_specs returned [], the prompt carried no frozen IDs,
the model invented IDs for its seven numbered items, and the
clause-coverage validator -- gated on "a list was supplied", not
"the list is non-empty" -- rejected every ID against () three
rounds in a row. An empty supplied list must behave exactly like
the _CLAUSES_UNSUPPLIED sentinel, and a planner-family freeze
preflight must warn/refuse on a zero-length frozen list.
No GPU: every check here is a pure function / mocked parse.
"""
from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from freetalon.orchestrator import planner as planner_module
from freetalon.orchestrator.contract_clauses import (
    FrozenClausePreflightError,
    clauses_for_specs,
    frozen_clause_preflight_warnings,
    require_nonempty_frozen_clauses,
)
from freetalon.orchestrator.models import PlanNode
from freetalon.orchestrator.planner import parse_planner_response
from freetalon.orchestrator.repo_index import SpecDocument

GOAL = "Implement the change in freetalon/orchardcrates/CHANGE_REQUEST.md."

HEADINGLESS = (
    "# Orchard crate change request\n\n"
    "1. Add an orchard field.\n2. Add a weight_kg field.\n"
    "3. Add a total field.\n"
)
HEADED = (
    "# Orchard crate change request\n\n"
    "## 1. Orchard field\n\nAdd an orchard field.\n\n"
    "## 2. Weight field\n\nAdd a weight_kg field.\n"
)


def _spec(text, path="freetalon/orchardcrates/CHANGE_REQUEST.md"):
    raw = text.encode("utf-8")
    return SpecDocument(path=path, sha256=hashlib.sha256(raw).hexdigest(),
                        byte_count=len(raw), text=text)


def _node(node_id, clauses_inputs=None):
    inputs = {}
    if clauses_inputs is not None:
        inputs["clauses"] = clauses_inputs
    return PlanNode(id=node_id, objective=f"Node {node_id}",
                    assigned_claw="bash", inputs=inputs,
                    criteria=[{"type": "exit_code", "equals": 0}])


class TestEmptyListIsUnsupplied(unittest.TestCase):
    def test_extractor_shape_pin_headingless_is_empty(self):
        self.assertEqual(clauses_for_specs([_spec(HEADINGLESS)]), [])
        self.assertEqual(len(clauses_for_specs([_spec(HEADED)])), 2)

    def test_collect_with_empty_clauses_no_clause_coverage(self):
        nodes = [_node("step_1", {"implements": ["orchard_field"],
                                  "verifies": ["orchard_field"]})]
        records, _cheap = planner_module._collect_plan_error_records(
            nodes, None, GOAL, workspace=None, clauses=[])
        self.assertNotIn("clause_coverage", [r.code for r in records])

    def test_collect_delta_with_empty_clauses_no_clause_coverage(self):
        nodes = [_node("step_1", {"implements": ["orchard_field"]})]
        records, _cheap = planner_module._collect_plan_error_records(
            nodes, None, GOAL, workspace=None, clauses=[],
            clause_mode="delta")
        self.assertNotIn("clause_coverage", [r.code for r in records])

    def test_parse_headingless_shape_plans_without_rejection(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            module_path = root / "pkg" / "mod.py"
            raw_nodes = [{
                "id": "step_1", "objective": "Write the module",
                "depends_on": [], "assigned_claw": "scaffold",
                "inputs": {
                    "file_path": str(module_path),
                    "content": '"""Fixture."""\n\n\ndef compute():\n    return 1\n',
                    "clauses": {"implements": ["orchard_field"],
                                "verifies": ["orchard_field"]},
                },
                "outputs": [str(module_path)],
                "acceptance": ["The module exists."],
                "criteria": [{"type": "file_exists", "path": str(module_path)}],
                "error": None,
            }]
            nodes, _meta = parse_planner_response(
                json.dumps({"nodes": raw_nodes}), goal_text=GOAL,
                workspace=str(root), repo_root=root, clauses=[])
            self.assertEqual(len(nodes), 1)


class TestFreezePreflight(unittest.TestCase):
    def test_warns_on_zero_length_for_planner_family(self):
        warnings = frozen_clause_preflight_warnings([_spec(HEADINGLESS)])
        self.assertEqual(len(warnings), 1)
        self.assertIn("CHANGE_REQUEST.md", warnings[0])
        self.assertIn("0", warnings[0])

    def test_no_warning_when_clauses_exist(self):
        self.assertEqual(frozen_clause_preflight_warnings([_spec(HEADED)]), [])

    def test_no_warning_without_specs_or_for_non_planner_family(self):
        self.assertEqual(frozen_clause_preflight_warnings([]), [])
        self.assertEqual(
            frozen_clause_preflight_warnings(
                [_spec(HEADINGLESS)], planner_family=False), [])

    def test_require_nonempty_refuses_headingless(self):
        with self.assertRaises(FrozenClausePreflightError):
            require_nonempty_frozen_clauses(
                [_spec(HEADINGLESS)], task_label="h4-p1")

    def test_require_nonempty_returns_clauses_for_headed(self):
        clauses = require_nonempty_frozen_clauses([_spec(HEADED)])
        self.assertEqual(len(clauses), 2)


if __name__ == "__main__":
    unittest.main()
