"""Deterministic suite relocation at replan emission time (2026-12-20).

Combined-smoke diagnosis (runs 46/47 at 2e9582b): suite_placement
sat in 25/27 rejected replan attempts. The replan skeleton carries
no depends_on, so its pure full-suite node (step_6, ``unittest
discover``) is never the gate the placement rule requires, and the
full-plan relocation never opts in on the replan path (clause_mode
is "delta" there). These tests pin the replan transform: a
full-suite command on a non-final node is rewritten in place to
the targeted module test command the plan itself carries; a
full-suite command on the final node is moved to the single
final gate position (depends_on over every write node) with its
command preserved; a node already at the final gate is preserved;
non-suite commands are untouched; and a non-final suite node in a
plan with no targeted test command keeps today's shape (no
module is invented).
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from freetalon.orchestrator import planner as planner_module
from freetalon.orchestrator.models import PlanNode

TARGETED = "./.venv/bin/python -m unittest -v tests.test_notes_change_request"
SUITE = "./.venv/bin/python -m unittest discover -v"
SUITE_CD = "cd /tmp/wt && ./.venv/bin/python -m unittest discover -v"


def _write_node(node_id: str, root: Path, depends_on=None) -> PlanNode:
    path = root / "pkg" / f"{node_id}.py"
    return PlanNode(
        id=node_id,
        objective=f"Write {node_id}",
        hypothesis="the module computes its values",
        assigned_claw="scaffold",
        inputs={"file_path": str(path), "content": "x = 1\n"},
        outputs=[str(path)],
        acceptance=["The module exists."],
        criteria=[{"type": "file_exists", "path": str(path)}],
        depends_on=depends_on or [],
    )


def _bash_node(node_id: str, command: str, depends_on=None, **extras) -> PlanNode:
    inputs = {"command": command}
    inputs.update(extras)
    return PlanNode(
        id=node_id,
        objective=f"Run {node_id}",
        hypothesis="the check passes",
        assigned_claw="bash",
        inputs=inputs,
        outputs=[],
        acceptance=["The check passes."],
        criteria=[{"type": "exit_code", "expected": 0}],
        depends_on=depends_on or [],
    )


class RelocationCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()


class TestReplanSuiteRelocation(RelocationCase):
    def test_full_suite_on_non_final_node_rewritten_to_targeted(self) -> None:
        targeted_node = _bash_node("step_5", TARGETED)
        suite_node = _bash_node("step_6", SUITE_CD)
        nodes = [
            _write_node("w1", self.root),
            targeted_node,
            suite_node,
            _write_node("w2", self.root, depends_on=["step_6"]),
        ]
        records = planner_module._relocate_replan_suite_commands(nodes)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["node"], "step_6")
        self.assertEqual(records[0]["relocated_to"], "targeted_test")
        # Rewritten in place: this node's own cd prefix, then the
        # targeted module test command the plan itself carries.
        self.assertEqual(
            suite_node.inputs["command"], "cd /tmp/wt && " + TARGETED
        )
        # The rewritten node no longer trips the placement rule.
        self.assertEqual(
            planner_module._suite_placement_errors(nodes, self.root), []
        )

    def test_full_suite_on_final_node_moved_to_final_gate(self) -> None:
        suite_node = _bash_node("step_6", SUITE_CD)
        nodes = [
            _write_node("w1", self.root),
            _bash_node("step_5", TARGETED),
            _write_node("w2", self.root),
            suite_node,
        ]
        records = planner_module._relocate_replan_suite_commands(nodes)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["node"], "step_6")
        self.assertEqual(records[0]["relocated_to"], "final_gate")
        self.assertEqual(records[0]["depends_on"], ["w1", "w2"])
        # Moved to the gate: command preserved verbatim, ancestry
        # is every write node, and the placement rule now passes.
        self.assertEqual(suite_node.inputs["command"], SUITE_CD)
        self.assertEqual(suite_node.depends_on, ["w1", "w2"])
        self.assertEqual(
            planner_module._suite_placement_errors(nodes, self.root), []
        )

    def test_final_gate_full_suite_preserved(self) -> None:
        gate = _bash_node("step_6", SUITE, depends_on=["w1", "w2"])
        nodes = [
            _write_node("w1", self.root),
            _write_node("w2", self.root),
            gate,
        ]
        records = planner_module._relocate_replan_suite_commands(nodes)
        self.assertEqual(records, [])
        self.assertEqual(gate.inputs["command"], SUITE)
        self.assertEqual(gate.depends_on, ["w1", "w2"])

    def test_non_suite_commands_untouched(self) -> None:
        targeted_node = _bash_node("step_5", TARGETED)
        cat_node = _bash_node("step_1", "cat freetalon/notes/store.py")
        nodes = [
            cat_node,
            _write_node("w1", self.root),
            targeted_node,
            _write_node("w2", self.root, depends_on=["step_5"]),
        ]
        records = planner_module._relocate_replan_suite_commands(nodes)
        self.assertEqual(records, [])
        self.assertEqual(targeted_node.inputs["command"], TARGETED)
        self.assertEqual(
            cat_node.inputs["command"], "cat freetalon/notes/store.py"
        )

    def test_non_final_suite_without_targeted_command_unchanged(self) -> None:
        # No targeted test command anywhere in the plan: no module
        # can be named honestly, so nothing is invented and the
        # node keeps today's shape.
        suite_node = _bash_node("step_6", SUITE)
        nodes = [
            _write_node("w1", self.root),
            suite_node,
            _write_node("w2", self.root, depends_on=["step_6"]),
        ]
        records = planner_module._relocate_replan_suite_commands(nodes)
        self.assertEqual(records, [])
        self.assertEqual(suite_node.inputs["command"], SUITE)

    def test_justified_final_suite_not_moved_to_gate(self) -> None:
        suite_node = _bash_node(
            "step_6",
            SUITE,
            suite_justification="the goal demands the whole suite here",
        )
        nodes = [_write_node("w1", self.root), suite_node]
        records = planner_module._relocate_replan_suite_commands(nodes)
        self.assertEqual(records, [])
        self.assertEqual(suite_node.depends_on, [])


def _plan_json() -> str:
    def node(nid, claw, inputs, criteria, deps):
        return {
            "id": nid,
            "objective": f"do {nid}",
            "assigned_claw": claw,
            "inputs": inputs,
            "outputs": [f"{nid}_out"],
            "criteria": criteria,
            "depends_on": deps,
        }

    nodes = [
        node(
            "step_1",
            "scaffold",
            {"file_path": "notes/a.py", "content_intent": "create"},
            [{"type": "file_exists", "path": "notes/a.py"}],
            [],
        ),
        node(
            "step_2",
            "bash",
            {"command": "cd /tmp/wt && python -m pytest tests/test_store.py"},
            [{"type": "exit_code"}],
            ["step_1"],
        ),
        node(
            "step_5",
            "bash",
            {"command": "cd /tmp/wt && python -m pytest"},
            [{"type": "exit_code"}],
            ["step_1"],
        ),
        node(
            "step_9",
            "scaffold",
            {"file_path": "notes/b.py", "content_intent": "create"},
            [{"type": "file_exists", "path": "notes/b.py"}],
            ["step_5"],
        ),
    ]
    return json.dumps({"nodes": nodes})


class TestReplanParseRelocation(unittest.TestCase):
    def test_replan_skeleton_parse_rewrites_non_final_suite(self) -> None:
        nodes, metadata = planner_module.parse_planner_response(
            _plan_json(), replan_skeleton=True
        )
        records = metadata[planner_module.SUITE_RELOCATIONS_METADATA_KEY]
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["relocated_to"], "targeted_test")
        # Parse relabels node ids; the record's id is the node's
        # id at relocation time, so follow it.
        rewritten = next(n for n in nodes if n.id == records[0]["node"])
        # Parse normalizes the interpreter spelling (python ->
        # ./.venv/bin/python) on every command, this one included.
        self.assertEqual(
            rewritten.inputs["command"],
            "cd /tmp/wt && ./.venv/bin/python -m pytest tests/test_store.py",
        )

    def test_default_parse_is_unchanged(self) -> None:
        from freetalon.orchestrator.intake import LLMResponseError

        with self.assertRaises(LLMResponseError) as caught:
            planner_module.parse_planner_response(_plan_json())
        self.assertIn("runs the full test suite", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
