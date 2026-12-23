"""S1 (Track M, 2026-12-22): module-existence grounding for verification commands.

Track L's diagnosis (criteria-leg-diagnosis-2026-12-22.md, Head 1
mechanism 1): across the 12 localization-oracle runs, every plan's
test-run node invoked ``python -m unittest freetalon.notes.<...>``
with an invented module — 41/41 explicit module arguments wrong;
the planner's own test files sat at ``tests/test_*.py`` and no plan
ever named one. Each command could only fail with
ModuleNotFoundError, and the failing node was the plan's executing
verifier, whose failure vetoes every clause it verifies.

These tests pin the validator: the preserved run 84/86 command
shapes (verbatim module arguments, extracted from plan-v*.json) are
caught pre-execution against a tree shaped like the oracle
worktrees, and the sound shapes (the plan's own test module, an
on-disk module, discovery, an attribute path, an out-of-tree module)
pass unjudged or resolved.

QUEUE M2 (2026-12-22): priced smoke run 100 at 5eb92dd escaped
S1 three ways — a module argument behind a ``-v`` flag, invented
discovery start directories, and re-plan fragments whose test
file an earlier version wrote. TestRun100Replay pins run 100's
preserved v1/v2 commands (plan-v001.json / plan-v002.json of
run-20261223T023016Z-4ae31d) against the widened validator.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from freetalon.orchestrator.models import PlanNode
from freetalon.orchestrator.planner import (
    _collect_plan_error_records,
    _unittest_module_errors,
)

# The five verification commands preserved in runs 84/86 plan-v*.json
# (module argument verbatim; the worktree prefix is the runs' own).
RUN_84_86_COMMANDS = [
    "./.venv/bin/python -m unittest freetalon.notes.test_notes_tags -v",
    "./.venv/bin/python -m unittest freetalon.notes.tests.test_tags -v",
    "./.venv/bin/python -m unittest freetalon.notes.tests.test_notes",
    "./.venv/bin/python -m unittest freetalon.notes.test_notes",
    "./.venv/bin/python -m unittest freetalon.notes.tests.test_change_request -v",
]


def _node(node_id, claw, inputs=None, criteria=None):
    return PlanNode(
        id=node_id,
        objective="x",
        assigned_claw=claw,
        inputs=inputs or {},
        criteria=criteria or [],
    )


class UnittestModuleGroundingCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        # A tree shaped like the oracle worktrees: the notes package
        # exists, tests/ exists, but no test module is on disk yet —
        # the plan writes its own test file.
        (self.root / "freetalon" / "notes").mkdir(parents=True)
        (self.root / "freetalon" / "__init__.py").write_text("")
        (self.root / "freetalon" / "notes" / "__init__.py").write_text("")
        (self.root / "freetalon" / "notes" / "store.py").write_text("")
        (self.root / "tests").mkdir()
        self.write_node = _node(
            "node-2",
            "scaffold",
            {"file_path": "tests/test_notes_tags.py", "content": "# tests\n"},
        )

    def errors_for(self, command, extra_nodes=()):
        nodes = [
            self.write_node,
            _node("node-4", "bash", {"command": command}),
            *extra_nodes,
        ]
        return _unittest_module_errors(nodes, self.root)


class TestPreservedShapesCaught(UnittestModuleGroundingCase):
    def test_run_84_86_commands_all_caught(self):
        for command in RUN_84_86_COMMANDS:
            errors = self.errors_for(command)
            self.assertEqual(len(errors), 1, command)
            self.assertIn("node-4", errors[0])
            self.assertIn("ModuleNotFoundError", errors[0])
            # The steering names the plan's own test module.
            self.assertIn("tests.test_notes_tags", errors[0])

    def test_collector_emits_unittest_module_code(self):
        nodes = [
            self.write_node,
            _node("node-4", "bash", {"command": RUN_84_86_COMMANDS[0]}),
        ]
        records, _cheap = _collect_plan_error_records(nodes, self.root)
        codes = [r.code for r in records if r.code == "unittest_module"]
        self.assertEqual(len(codes), 1)
        record = [r for r in records if r.code == "unittest_module"][0]
        self.assertEqual(record.node_id, "node-4")


class TestSoundShapesPass(UnittestModuleGroundingCase):
    def test_plans_own_test_module_resolves_via_declared_write(self):
        self.assertEqual(
            self.errors_for("./.venv/bin/python -m unittest tests.test_notes_tags -v"),
            [],
        )

    def test_on_disk_module_resolves(self):
        self.assertEqual(
            self.errors_for("python3 -m unittest freetalon.notes.store"),
            [],
        )

    def test_attribute_path_resolves(self):
        self.assertEqual(
            self.errors_for(
                "python -m unittest tests.test_notes_tags.TagsTest.test_create"
            ),
            [],
        )

    def test_discovery_run_names_no_module(self):
        self.assertEqual(
            self.errors_for("python -m unittest discover -s tests"),
            [],
        )

    def test_absolute_path_argument_not_judged(self):
        # The retry18 fixture shape (fleet gate at 71e26e9): a
        # path-style argument naming a file in another checkout by
        # absolute path is outside this tree's presentation.
        self.assertEqual(
            self.errors_for(
                "python -m unittest "
                "/home/seeker/projects/FreeTalon/freetalon/tests/test_api.py"
            ),
            [],
        )

    def test_relative_path_argument_judged_in_dotted_form(self):
        errors = self.errors_for(
            "python -m unittest freetalon/notes/tests/test_nope.py"
        )
        self.assertEqual(len(errors), 1)
        self.assertIn("freetalon.notes.tests.test_nope", errors[0])

    def test_out_of_tree_module_not_judged(self):
        self.assertEqual(
            self.errors_for("python -m unittest somepkg.test_whatever"),
            [],
        )

    def test_existing_test_file_on_disk_resolves_without_write_node(self):
        (self.root / "tests" / "test_notes_tags.py").write_text("")
        nodes = [_node("node-4", "bash", {"command": "python -m unittest tests.test_notes_tags"})]
        self.assertEqual(_unittest_module_errors(nodes, self.root), [])


class TestCriterionCommandsJudged(UnittestModuleGroundingCase):
    def test_criterion_command_with_invented_module_caught(self):
        node = _node(
            "node-5",
            "bash",
            {"command": "true"},
            criteria=[
                {
                    "type": "exit_code",
                    "command": "python -m unittest freetalon.notes.tests.test_notes",
                }
            ],
        )
        errors = _unittest_module_errors([self.write_node, node], self.root)
        self.assertEqual(len(errors), 1)
        self.assertIn("node-5", errors[0])


if __name__ == "__main__":
    unittest.main()


class TestNoOwnTestWriteNotJudged(UnittestModuleGroundingCase):
    def test_plan_without_test_write_not_judged(self):
        # Gate evidence at 394b865: fictional-project fixtures
        # (tests.test_alpha / tests.test_example) write only
        # implementation files; their unittest targets belong to
        # a pre-existing tree the validator does not see whole.
        # The M2 widening keeps this exemption for targets under a
        # non-package test root in a plan that writes no test file.
        nodes = [
            _node(
                "step_1",
                "scaffold",
                {"file_path": "alpha.py", "content": "X = 1\n"},
            ),
            _node(
                "step_2",
                "bash",
                {"command": "python3 -m unittest tests.test_alpha"},
            ),
        ]
        self.assertEqual(_unittest_module_errors(nodes, self.root), [])


# Run 100's preserved verification commands (plan-v001.json and
# plan-v002.json of run-20261223T023016Z-4ae31d, verbatim).
RUN_100_V1_COMMAND = (
    "./.venv/bin/python -m unittest -v tests.test_notes_change_request"
)
RUN_100_INVENTED_MODULE_COMMAND = (
    "./.venv/bin/python -m unittest freetalon.notes.tests.test_change_request -v"
)
RUN_100_INVENTED_DISCOVER_COMMAND = (
    "./.venv/bin/python -m unittest discover -s freetalon/notes/tests -v"
)
RUN_100_SOUND_DISCOVER_COMMAND = (
    "./.venv/bin/python -m unittest discover -s freetalon/notes "
    "-p 'test_*.py' -v"
)


class TestRun100Replay(UnittestModuleGroundingCase):
    """QUEUE M2 replay: run 100's preserved commands, caught pre-execution."""

    def test_v1_flag_before_module_caught(self):
        # Run 100 v1 wrote tests/test_change_request.py, then ran
        # the invented module behind a -v flag; the landed parser
        # stopped at the flag and never judged the module.
        nodes = [
            _node(
                "node-4",
                "scaffold",
                {"file_path": "tests/test_change_request.py", "content": "# t\n"},
            ),
            _node("node-5", "bash", {"command": RUN_100_V1_COMMAND}),
        ]
        errors = _unittest_module_errors(nodes, self.root)
        self.assertEqual(len(errors), 1)
        self.assertIn("tests.test_notes_change_request", errors[0])
        self.assertIn("tests.test_change_request", errors[0])

    def test_v1_bare_discovery_passes(self):
        self.assertEqual(
            self.errors_for("./.venv/bin/python -m unittest discover -v"),
            [],
        )

    def test_invented_module_caught_without_own_test_write(self):
        # The re-plan shape: the fragment writes no test file (an
        # earlier version wrote freetalon/notes/test_notes.py,
        # standing on disk here), but the target's top segment is
        # a package of the tree, so it is judged regardless of who
        # writes the test file.
        (self.root / "freetalon" / "notes" / "test_notes.py").write_text("")
        nodes = [
            _node("node-3", "bash", {"command": RUN_100_INVENTED_MODULE_COMMAND}),
        ]
        errors = _unittest_module_errors(nodes, self.root)
        self.assertEqual(len(errors), 1)
        self.assertIn("freetalon.notes.tests.test_change_request", errors[0])

    def test_invented_discover_dir_caught(self):
        nodes = [
            self.write_node,
            _node("node-4", "bash", {"command": RUN_100_INVENTED_DISCOVER_COMMAND}),
        ]
        errors = _unittest_module_errors(nodes, self.root)
        self.assertEqual(len(errors), 1)
        self.assertIn("freetalon/notes/tests", errors[0])
        self.assertIn("ImportError", errors[0])

    def test_sound_discover_dir_passes(self):
        self.assertEqual(
            self.errors_for(RUN_100_SOUND_DISCOVER_COMMAND),
            [],
        )

    def test_earlier_versions_test_module_resolves(self):
        (self.root / "freetalon" / "notes" / "test_notes.py").write_text("")
        nodes = [
            _node(
                "node-3",
                "bash",
                {"command": "./.venv/bin/python -m unittest freetalon.notes.test_notes"},
            ),
        ]
        self.assertEqual(_unittest_module_errors(nodes, self.root), [])


class TestDeltaModeJudged(UnittestModuleGroundingCase):
    def test_delta_fragment_package_target_judged(self):
        # QUEUE M2 reverses the 0ad4748 delta exemption for
        # package targets: run 100's re-plans were delta fragments
        # whose invented modules the exemption let through. The
        # validator resolves against the worktree at validation,
        # so an earlier version's real write still resolves (see
        # TestRun100Replay.test_earlier_versions_test_module_resolves).
        nodes = [
            _node("node-3", "bash", {"command": RUN_100_INVENTED_MODULE_COMMAND}),
        ]
        records, _cheap = _collect_plan_error_records(
            nodes, self.root, clause_mode="delta"
        )
        codes = [r.code for r in records if r.code == "unittest_module"]
        self.assertEqual(len(codes), 1)

    def test_delta_fragment_fictional_test_root_still_exempt(self):
        nodes = [
            _node(
                "step_2",
                "bash",
                {"command": "python3 -m unittest tests.test_alpha"},
            ),
        ]
        records, _cheap = _collect_plan_error_records(
            nodes, self.root, clause_mode="delta"
        )
        self.assertEqual(
            [r for r in records if r.code == "unittest_module"], []
        )
