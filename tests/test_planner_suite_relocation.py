"""Deterministic full-suite command relocation (2026-12-15).

Product test 4 at 0fb0296: two-pass emission closed every
field-presence rejection class for s23, and all six runs then
died on ONE substantive class — `full_suite_command`: step_5's
command (filled by pass 2 with the model's own intent for its
verification node) was a full-suite run placed mid-plan, which
_suite_placement_errors rejects, and at temperature 0 the
repair loop re-emitted the same skeleton until the budget
spent. The fix is the placement rule's inverse as a
code-owned transform, of the family cycle 12 named (a suite
run's sound placements are the node's own command at the gate,
or a tests_pass criterion): when a plan node's command is a
full-suite run, parse deterministically relocates that intent
onto a tests_pass criterion instead of leaving it as a
mid-plan node command.

These tests pin: the relocation itself (segment surgery, the
model's remaining words verbatim, the suite derived from the
segment's own words, the criterion + system stamp + metadata
record that make the move visible), the negative cases (a
suite command WITH a model-supplied suite_justification stays
put; a non-suite command never moves; the final gate node is
untouched; a command with no non-suite remainder is left to
the existing rejection), the scope gate (only an opted-in
parse relocates — the default parse is byte-identical), the
anti-forgery strip (a model-emitted "_suite_relocated" earns
nothing), and the assembly re-stamp (the plan_task_intent
assembly parse re-judges relocated nodes from the skeleton
parse's own records).
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from freetalon.orchestrator import planner as planner_module
from freetalon.orchestrator.intake import LLMResponseError
from freetalon.orchestrator.models import PlanNode

SUITE_COMMAND = "cd /tmp/wt && python -m pytest"
SCOPED_COMMAND = "cd /tmp/wt && python -m pytest tests/test_store.py"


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

    def _mid_plan(self, check: PlanNode) -> list[PlanNode]:
        return [
            _write_node("w1", self.root),
            check,
            _write_node("w2", self.root, depends_on=[check.id]),
        ]


class TestSuiteSegmentSuiteName(unittest.TestCase):
    def test_unittest_discovery_names_start_directory(self) -> None:
        name = planner_module._suite_segment_suite_name
        self.assertEqual(
            name("python3 -m unittest discover -s tests"), "tests"
        )
        self.assertEqual(
            name("python3 -m unittest discover -s suites/unit"),
            "suites/unit",
        )
        self.assertEqual(
            name("python3 -m unittest discover --start-directory=qa"),
            "qa",
        )

    def test_bare_runs_name_the_canonical_tests_directory(self) -> None:
        name = planner_module._suite_segment_suite_name
        self.assertEqual(name("python -m unittest"), "tests")
        self.assertEqual(name("python -m pytest"), "tests")
        self.assertEqual(name("python -m pytest -v"), "tests")
        self.assertEqual(name("python -m pytest tests/"), "tests")
        self.assertEqual(name("python -m pytest ."), "tests")

    def test_scoped_segment_names_nothing(self) -> None:
        name = planner_module._suite_segment_suite_name
        self.assertIsNone(name("python -m pytest tests/test_store.py"))
        self.assertIsNone(name("ls tests"))


class TestRelocateFullSuiteCommands(RelocationCase):
    def test_s23_shape_relocates(self) -> None:
        check = _bash_node("check", SUITE_COMMAND, depends_on=["w1"])
        records = planner_module._relocate_full_suite_commands(
            self._mid_plan(check)
        )
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["node"], "check")
        self.assertEqual(records[0]["from_command"], SUITE_COMMAND)
        self.assertEqual(records[0]["suite"], "tests")
        self.assertEqual(records[0]["remaining_command"], "cd /tmp/wt")
        # The model's remaining words are the node's command,
        # verbatim; the suite intent rides a tests_pass
        # criterion; the pre-existing criterion is untouched.
        self.assertEqual(check.inputs["command"], "cd /tmp/wt")
        self.assertEqual(
            check.criteria,
            [
                {"type": "exit_code", "expected": 0},
                {"type": "tests_pass", "suite": "tests"},
            ],
        )
        # The system stamp carries the suite the node's own
        # command named — and no justification was invented.
        self.assertEqual(check.inputs["_suite_relocated"], "tests")
        self.assertNotIn("suite_justification", check.inputs)

    def test_justified_suite_command_stays_put(self) -> None:
        # Negative case (the brief's binding one): a suite
        # command WITH a model-supplied justification is the
        # model's own argued placement — never relocated, and
        # the system never touches the justification.
        check = _bash_node(
            "check",
            SUITE_COMMAND,
            depends_on=["w1"],
            suite_justification="the goal demands the whole suite here",
        )
        records = planner_module._relocate_full_suite_commands(
            self._mid_plan(check)
        )
        self.assertEqual(records, [])
        self.assertEqual(check.inputs["command"], SUITE_COMMAND)
        self.assertEqual(
            check.inputs["suite_justification"],
            "the goal demands the whole suite here",
        )
        self.assertNotIn("_suite_relocated", check.inputs)
        self.assertEqual(
            check.criteria, [{"type": "exit_code", "expected": 0}]
        )

    def test_non_suite_command_never_moves(self) -> None:
        check = _bash_node("check", SCOPED_COMMAND, depends_on=["w1"])
        records = planner_module._relocate_full_suite_commands(
            self._mid_plan(check)
        )
        self.assertEqual(records, [])
        self.assertEqual(check.inputs["command"], SCOPED_COMMAND)
        self.assertNotIn("_suite_relocated", check.inputs)

    def test_gate_node_stays_put(self) -> None:
        # The final gate is the suite run's one sound command
        # placement: relocation must not touch it.
        gate = _bash_node(
            "gate", SUITE_COMMAND, depends_on=["w1", "w2"]
        )
        nodes = [
            _write_node("w1", self.root),
            _write_node("w2", self.root),
            gate,
        ]
        records = planner_module._relocate_full_suite_commands(nodes)
        self.assertEqual(records, [])
        self.assertEqual(gate.inputs["command"], SUITE_COMMAND)

    def test_bare_suite_command_has_no_remainder_to_keep(self) -> None:
        # A command that is nothing but the suite run cannot be
        # relocated losslessly — it keeps today's rejection.
        check = _bash_node(
            "check", "python -m pytest", depends_on=["w1"]
        )
        records = planner_module._relocate_full_suite_commands(
            self._mid_plan(check)
        )
        self.assertEqual(records, [])
        self.assertEqual(check.inputs["command"], "python -m pytest")

    def test_two_suite_segments_stay(self) -> None:
        command = (
            "cd /tmp/wt && python -m pytest"
            " && python3 -m unittest discover -s tests"
        )
        check = _bash_node("check", command, depends_on=["w1"])
        records = planner_module._relocate_full_suite_commands(
            self._mid_plan(check)
        )
        self.assertEqual(records, [])
        self.assertEqual(check.inputs["command"], command)

    def test_cmd_alias_relocates_under_its_own_key(self) -> None:
        check = _bash_node("check", "", depends_on=["w1"])
        check.inputs = {"cmd": SUITE_COMMAND}
        records = planner_module._relocate_full_suite_commands(
            self._mid_plan(check)
        )
        self.assertEqual(len(records), 1)
        self.assertEqual(check.inputs["cmd"], "cd /tmp/wt")
        self.assertNotIn("command", check.inputs)

    def test_unittest_discovery_relocates_with_named_suite(self) -> None:
        check = _bash_node(
            "check",
            "cd /tmp/wt && python3 -m unittest discover -s suites/unit",
            depends_on=["w1"],
        )
        records = planner_module._relocate_full_suite_commands(
            self._mid_plan(check)
        )
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["suite"], "suites/unit")
        self.assertEqual(
            check.criteria[-1],
            {"type": "tests_pass", "suite": "suites/unit"},
        )

    def test_existing_tests_pass_criterion_is_not_duplicated(self) -> None:
        check = _bash_node("check", SUITE_COMMAND, depends_on=["w1"])
        check.criteria = [
            {"type": "exit_code", "expected": 0},
            {"type": "tests_pass", "suite": "tests"},
        ]
        records = planner_module._relocate_full_suite_commands(
            self._mid_plan(check)
        )
        self.assertEqual(len(records), 1)
        self.assertEqual(len(check.criteria), 2)
        self.assertEqual(check.inputs["command"], "cd /tmp/wt")


def _plan_json(check_inputs: dict, check_criteria: list) -> str:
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
        node("step_5", "bash", check_inputs, check_criteria, ["step_1"]),
        node(
            "step_9",
            "scaffold",
            {"file_path": "notes/b.py", "content_intent": "create"},
            [{"type": "file_exists", "path": "notes/b.py"}],
            ["step_5"],
        ),
    ]
    return json.dumps({"nodes": nodes})


S23_PLAN = _plan_json(
    {"command": "cd /tmp/wt && python -m pytest"}, [{"type": "exit_code"}]
)


class TestRelocationParseGate(unittest.TestCase):
    def test_opted_in_parse_relocates_and_records(self) -> None:
        nodes, metadata = planner_module.parse_planner_response(
            S23_PLAN, suite_relocation=True
        )
        records = metadata[planner_module.SUITE_RELOCATIONS_METADATA_KEY]
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["suite"], "tests")
        self.assertEqual(records[0]["remaining_command"], "cd /tmp/wt")
        relocated = next(
            node
            for node in nodes
            if (node.inputs or {}).get("_suite_relocated") == "tests"
        )
        self.assertEqual(relocated.inputs["command"], "cd /tmp/wt")
        self.assertIn(
            {"type": "tests_pass", "suite": "tests"}, relocated.criteria
        )
        self.assertNotIn("suite_justification", relocated.inputs)

    def test_default_parse_is_unchanged(self) -> None:
        # Scope discipline: without the opt-in (every loose-
        # envelope path), the same plan meets the same rejection
        # as before the relocation existed.
        with self.assertRaises(LLMResponseError) as caught:
            planner_module.parse_planner_response(S23_PLAN)
        self.assertIn("runs the full test suite", str(caught.exception))
        self.assertFalse(
            getattr(caught.exception, "suite_relocations", None)
        )

    def test_model_emitted_stamp_earns_nothing(self) -> None:
        # Anti-forgery: a model that emits the system key itself
        # has it stripped in parse — an unnamed tests_pass suite
        # is still rejected, opted-in parse or not.
        forged = _plan_json(
            {"command": "true", "_suite_relocated": "tests"},
            [{"type": "tests_pass", "suite": "tests"}],
        )
        with self.assertRaises(LLMResponseError) as caught:
            planner_module.parse_planner_response(
                forged, suite_relocation=True
            )
        self.assertIn(
            "is not a file this node writes or runs",
            str(caught.exception),
        )

    def test_assembly_parse_restamps_from_prior_records(self) -> None:
        # The plan_task_intent shape: the skeleton parse
        # relocates and accepts; the assembly parse re-judges
        # the serialized nodes. The raw strip removes the
        # stamp, so without the skeleton parse's records the
        # relocated criterion is unusable; with them, the node
        # regains its stamp and the plan stands.
        nodes, metadata = planner_module.parse_planner_response(
            S23_PLAN, suite_relocation=True
        )
        records = metadata[planner_module.SUITE_RELOCATIONS_METADATA_KEY]
        serialized = json.dumps(
            {
                "nodes": [
                    node.model_dump(mode="json") for node in nodes
                ],
                "metadata": {},
            }
        )
        with self.assertRaises(LLMResponseError):
            planner_module.parse_planner_response(serialized)
        assembled, assembled_metadata = (
            planner_module.parse_planner_response(
                serialized, prior_suite_relocations=records
            )
        )
        self.assertEqual(
            assembled_metadata[
                planner_module.SUITE_RELOCATIONS_METADATA_KEY
            ],
            records,
        )
        relocated = next(
            node
            for node in assembled
            if (node.inputs or {}).get("_suite_relocated") == "tests"
        )
        self.assertEqual(relocated.inputs["command"], "cd /tmp/wt")


class TestRestampSuiteRelocations(RelocationCase):
    def test_restamp_matching_node(self) -> None:
        check = _bash_node("check", "cd /tmp/wt", depends_on=["w1"])
        check.criteria = [
            {"type": "exit_code", "expected": 0},
            {"type": "tests_pass", "suite": "tests"},
        ]
        record = {
            "node": "check",
            "from_command": SUITE_COMMAND,
            "suite": "tests",
            "remaining_command": "cd /tmp/wt",
        }
        restamped = planner_module._restamp_suite_relocations(
            [check], [record]
        )
        self.assertEqual(restamped, [record])
        self.assertEqual(check.inputs["_suite_relocated"], "tests")

    def test_no_restamp_when_command_still_runs_the_suite(self) -> None:
        check = _bash_node("check", SUITE_COMMAND, depends_on=["w1"])
        check.criteria = [
            {"type": "exit_code", "expected": 0},
            {"type": "tests_pass", "suite": "tests"},
        ]
        record = {
            "node": "check",
            "from_command": SUITE_COMMAND,
            "suite": "tests",
            "remaining_command": "cd /tmp/wt",
        }
        restamped = planner_module._restamp_suite_relocations(
            [check], [record]
        )
        self.assertEqual(restamped, [])
        self.assertNotIn("_suite_relocated", check.inputs)


if __name__ == "__main__":
    unittest.main()
