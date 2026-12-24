"""Re-plan completion reach: replays of the blocked/oscillation family.

Diagnosis: stewbert/tracking/blocked-oscillation-diagnosis-2026-12-23.md.
Four runs (Task B 100/106/107, Task C 43) died in the re-planning
layer over one invented verifier command that entered in the first
re-plan fragment and was re-emitted by every stateless whole-fragment
repair, while the deterministic machinery that could have grounded
it was fenced off from the whole-plan path:

  * the unittest-module completion was consulted only on delta
    merges, and there without the run's accumulated writes -- so
    run 107 inv 2 #1, whose fragment declares no test file while
    an earlier plan version in the same run created
    tests/test_notes_change_request.py, was unrepairable;
  * _module_resolves walked intermediate path segments against
    the disk only, so run 106 #2's module -- under a directory
    the plan's own declared write creates -- never resolved, and
    the steering named the rejected module itself as the fix
    (the self-seal);
  * nothing carried a won field forward: run 43 inv 1 oscillated
    A/B/A/B because the attempt that cleared clause_coverage
    (#2, step_2 implements [C01-records]) was re-sampled away by
    the next attempt (#3, implements [] again).

These tests replay the RECORDED candidates (planner_attempts.jsonl
response_text, file bodies slimmed out) against the fixed code.
Every replay test FAILS on unmodified de86be2 and PASSES with the
fix; the run 104/105 shapes are regression guards for the shapes
that already completed. Fixture trees reproduce only the on-disk
facts the validators consult (package directories); the heldout
worktrees the commands cd into are not recreated.
"""

from __future__ import annotations

import copy
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from freetalon.orchestrator import planner as planner_module
from freetalon.orchestrator.contract_clauses import delta_clause_coverage
from freetalon.orchestrator.intake import LLMResponseError
from freetalon.orchestrator.localized_recovery import (
    LOCALIZED_RECOVERY_ENABLED_ENV,
)
from freetalon.orchestrator.models import PlanNode
from freetalon.orchestrator.stagnation import RunStagnationBudget

# NOTE: the freeze / accounting symbols (ReplanFreeze, freeze_apply,
# freeze_observe, attach_completion_accounting) are imported inside
# the tests that use them, so this module also imports cleanly on
# the pre-fix code and every replay fails on its own merits in the
# fail-before run, not on an import error.

SETTINGS = mock.Mock()
SETTINGS.model = "test-model"
SETTINGS.base_url = "http://localhost"
SETTINGS.api_key = "test"
SETTINGS.context_window = 8192

BAD_MODULE = "freetalon.notes.tests.test_change_request"
GROUNDED_MODULE = "tests.test_notes_change_request"
TASK_B_CLAUSES = [
    "C01-1-tags-on-notes",
    "C02-2-filtered-listing",
    "C03-3-bulk-create",
    "C04-4-what-does-not-change",
]
TASK_C_CLAUSES = [
    "C01-records",
    "C02-level-vocabulary-exact-strings-no-synonyms",
    "C03-public-view",
    "C04-clock-seam",
    "C05-windows",
    "C06-store-api-store-py-and-exceptions",
    "C07-persistence",
    "C08-http-api-server-py",
    "C09-server-construction-server-py",
    "C10-configuration-env-only",
]
RUN107_PRODUCED_FILES = [
    "freetalon/notes/server.py",
    "freetalon/notes/store.py",
    "tests/test_notes_change_request.py",
]

FIXTURES = {'RUN106_1': [{'id': 'step_1', 'objective': 'Apply the change request to the notes store: tags field with normalization/validation/dedup, tag-filtered listing, all-or-nothing bulk create, and baseline-file migration.', 'assigned_claw': 'scaffold', 'outputs': ['freetalon/notes/store.py'], 'criteria': [{'type': 'file_exists', 'path': 'freetalon/notes/store.py'}], 'inputs': {'clauses': {'implements': ['C01-1-tags-on-notes', 'C02-2-filtered-listing', 'C03-3-bulk-create', 'C04-4-what-does-not-change'], 'verifies': []}, 'file_path': 'freetalon/notes/store.py', 'content_intent': 'edit'}}, {'id': 'step_2', 'objective': 'Wire the HTTP layer: GET /notes?tag= filter, POST /notes/bulk route, and the full closed method surface (GET/POST/PUT/DELETE/PATCH/HEAD/OPTIONS) with 405 on wrong method.', 'assigned_claw': 'scaffold', 'outputs': ['freetalon/notes/server.py'], 'criteria': [{'type': 'file_exists', 'path': 'freetalon/notes/server.py'}], 'inputs': {'clauses': {'implements': ['C01-1-tags-on-notes', 'C02-2-filtered-listing', 'C03-3-bulk-create', 'C04-4-what-does-not-change'], 'verifies': []}, 'file_path': 'freetalon/notes/server.py', 'content_intent': 'edit'}}, {'id': 'step_3', 'objective': "Write a new test module exercising the change request's pinned behaviors: tag validation/normalization/dedup, filtered listing, bulk create all-or-nothing, and baseline migration.", 'assigned_claw': 'scaffold', 'outputs': ['tests/test_notes_change_request.py'], 'criteria': [{'type': 'file_exists', 'path': 'tests/test_notes_change_request.py'}], 'inputs': {'clauses': {'implements': [], 'verifies': ['C01-1-tags-on-notes', 'C02-2-filtered-listing', 'C03-3-bulk-create', 'C04-4-what-does-not-change']}, 'file_path': 'tests/test_notes_change_request.py', 'content_intent': 'create'}}, {'id': 'step_4', 'objective': 'Run the new notes change-request test module in isolation and confirm it passes.', 'assigned_claw': 'bash', 'outputs': [], 'criteria': [{'type': 'exit_code'}], 'inputs': {'clauses': {'implements': [], 'verifies': ['C01-1-tags-on-notes', 'C02-2-filtered-listing', 'C03-3-bulk-create', 'C04-4-what-does-not-change']}, 'command': 'cd /home/seeker/freetalon-workspace/tools/heldout/worktrees/b-de86be27-run106 && ./.venv/bin/python -m unittest freetalon.notes.tests.test_change_request -v'}}], 'RUN106_2': [{'id': 'step_1', 'objective': 'Apply the change request to the notes store: tags field with normalization/validation/dedup, tag-filtered listing, all-or-nothing bulk create, and baseline-file migration.', 'assigned_claw': 'scaffold', 'outputs': ['freetalon/notes/store.py'], 'criteria': [{'type': 'file_exists', 'path': 'freetalon/notes/store.py'}], 'inputs': {'clauses': {'implements': ['C01-1-tags-on-notes', 'C02-2-filtered-listing', 'C03-3-bulk-create', 'C04-4-what-does-not-change'], 'verifies': []}, 'file_path': 'freetalon/notes/store.py', 'content_intent': 'edit'}}, {'id': 'step_2', 'objective': 'Wire the HTTP layer: GET /notes?tag= filter, POST /notes/bulk route, and the full closed method surface (GET/POST/PUT/DELETE/PATCH/HEAD/OPTIONS) with 405 on wrong method.', 'assigned_claw': 'scaffold', 'outputs': ['freetalon/notes/server.py'], 'criteria': [{'type': 'file_exists', 'path': 'freetalon/notes/server.py'}], 'inputs': {'clauses': {'implements': ['C01-1-tags-on-notes', 'C02-2-filtered-listing', 'C03-3-bulk-create', 'C04-4-what-does-not-change'], 'verifies': []}, 'file_path': 'freetalon/notes/server.py', 'content_intent': 'edit'}}, {'id': 'step_3', 'objective': "Write a new test module exercising the change request's pinned behaviors: tag validation/normalization/dedup, filtered listing, bulk create all-or-nothing, and baseline migration.", 'assigned_claw': 'scaffold', 'criteria': [{'type': 'file_exists', 'path': 'freetalon/notes/tests/test_change_request.py'}], 'inputs': {'clauses': {'implements': ['C01-1-tags-on-notes', 'C02-2-filtered-listing', 'C03-3-bulk-create', 'C04-4-what-does-not-change'], 'verifies': []}, 'file_path': 'freetalon/notes/tests/test_change_request.py', 'content_intent': 'create'}}, {'id': 'step_4', 'objective': 'Run the new notes change-request test module in isolation and confirm it passes.', 'assigned_claw': 'bash', 'outputs': [], 'criteria': [{'type': 'exit_code'}], 'inputs': {'clauses': {'implements': [], 'verifies': ['C01-1-tags-on-notes', 'C02-2-filtered-listing', 'C03-3-bulk-create', 'C04-4-what-does-not-change']}, 'command': 'cd /home/seeker/freetalon-workspace/tools/heldout/worktrees/b-de86be27-run106 && ./.venv/bin/python -m unittest freetalon.notes.tests.test_change_request -v'}}], 'RUN107_1': [{'id': 'step_1', 'objective': 'Apply the change request to the notes store: tags field with normalization/validation/dedup/cap, tag-filtered listing, all-or-nothing bulk create, and baseline-file migration.', 'assigned_claw': 'scaffold', 'outputs': ['freetalon/notes/store.py'], 'criteria': [{'type': 'exit_code'}], 'inputs': {'clauses': {'implements': ['C01-1-tags-on-notes', 'C02-2-filtered-listing', 'C03-3-bulk-create', 'C04-4-what-does-not-change'], 'verifies': []}, 'file_path': 'freetalon/notes/store.py', 'content_intent': 'edit'}}, {'id': 'step_2', 'objective': 'Wire the HTTP layer: GET /notes?tag= filter, POST /notes/bulk route, and the full closed method surface (GET/POST/PUT/DELETE/PATCH/HEAD/OPTIONS) so known routes answer 405, never 501.', 'assigned_claw': 'scaffold', 'outputs': ['freetalon/notes/server.py'], 'criteria': [{'type': 'exit_code'}], 'inputs': {'clauses': {'implements': ['C01-1-tags-on-notes', 'C02-2-filtered-listing', 'C03-3-bulk-create', 'C04-4-what-does-not-change'], 'verifies': []}, 'file_path': 'freetalon/notes/server.py', 'content_intent': 'edit'}}, {'id': 'step_3', 'objective': 'Run the existing notes change-request test module in isolation and confirm it passes against the updated store and server.', 'assigned_claw': 'bash', 'outputs': [], 'criteria': [{'type': 'exit_code'}], 'inputs': {'clauses': {'implements': [], 'verifies': ['C01-1-tags-on-notes', 'C02-2-filtered-listing', 'C03-3-bulk-create', 'C04-4-what-does-not-change']}, 'command': 'cd /home/seeker/freetalon-workspace/tools/heldout/worktrees/b-de86be27-run107 && ./.venv/bin/python -m unittest freetalon.notes.tests.test_change_request -v'}}], 'RUN43_1': [{'id': 'step_1', 'objective': 'Create freetalon/logstream/__main__.py so the declared_files probe for C09 passes and python -m freetalon.logstream runs server.main().', 'assigned_claw': 'scaffold', 'outputs': ['freetalon/logstream/__main__.py'], 'criteria': [{'type': 'file_exists', 'path': 'freetalon/logstream/__main__.py'}], 'inputs': {'clauses': {'implements': ['C09-server-construction-server-py'], 'verifies': []}, 'file_path': 'freetalon/logstream/__main__.py', 'content_intent': 'create'}}, {'id': 'step_2', 'objective': 'Run the existing logstream store and server test modules scoped to those two modules to confirm the implementation passes without a full-suite hang.', 'assigned_claw': 'bash', 'outputs': [], 'criteria': [{'type': 'exit_code'}], 'inputs': {'clauses': {'implements': [], 'verifies': ['C01-records', 'C02-level-vocabulary-exact-strings-no-synonyms', 'C03-public-view', 'C04-clock-seam', 'C05-windows', 'C06-store-api-store-py-and-exceptions', 'C07-persistence', 'C08-http-api-server-py', 'C10-configuration-env-only']}, 'command': 'cd /home/seeker/freetalon-workspace/tools/heldout/worktrees/c-31054230-run43 && ./.venv/bin/python -m unittest freetalon.logstream.tests.test_store freetalon.logstream.tests.test_server'}}], 'RUN43_2': [{'id': 'step_1', 'objective': 'Create freetalon/logstream/__main__.py to satisfy the declared_files probe for C09.', 'assigned_claw': 'scaffold', 'outputs': ['freetalon/logstream/__main__.py'], 'criteria': [{'type': 'file_exists', 'path': 'freetalon/logstream/__main__.py'}], 'inputs': {'clauses': {'implements': ['C09-server-construction-server-py'], 'verifies': []}, 'file_path': 'freetalon/logstream/__main__.py', 'content_intent': 'create'}}, {'id': 'step_2', 'objective': 'Run the existing logstream store and server test modules to verify the implementation.', 'assigned_claw': 'bash', 'outputs': [], 'criteria': [{'type': 'exit_code'}], 'inputs': {'clauses': {'implements': ['C01-records'], 'verifies': ['C01-records', 'C02-level-vocabulary-exact-strings-no-synonyms', 'C03-public-view', 'C04-clock-seam', 'C05-windows', 'C06-store-api-store-py-and-exceptions', 'C07-persistence', 'C08-http-api-server-py', 'C09-server-construction-server-py', 'C10-configuration-env-only']}, 'command': "cd /home/seeker/freetalon-workspace/tools/heldout/worktrees/c-31054230-run43 && ./.venv/bin/python -m unittest discover -s freetalon/logstream/tests -p 'test_*.py' -v"}}], 'RUN43_3': [{'id': 'step_1', 'objective': 'Create freetalon/logstream/__main__.py so the declared_files probe for C09 passes.', 'assigned_claw': 'scaffold', 'outputs': ['freetalon/logstream/__main__.py'], 'criteria': [{'type': 'file_exists', 'path': 'freetalon/logstream/__main__.py'}], 'inputs': {'clauses': {'implements': ['C09-server-construction-server-py'], 'verifies': []}, 'file_path': 'freetalon/logstream/__main__.py', 'content_intent': 'create'}}, {'id': 'step_2', 'objective': 'Run the existing logstream store and server test modules to verify the implementation.', 'assigned_claw': 'bash', 'outputs': [], 'criteria': [{'type': 'exit_code'}], 'inputs': {'clauses': {'implements': [], 'verifies': ['C01-records', 'C02-level-vocabulary-exact-strings-no-synonyms', 'C03-public-view', 'C04-clock-seam', 'C05-windows', 'C06-store-api-store-py-and-exceptions', 'C07-persistence', 'C08-http-api-server-py', 'C09-server-construction-server-py', 'C10-configuration-env-only']}, 'command': "cd /home/seeker/freetalon-workspace/tools/heldout/worktrees/c-31054230-run43 && ./.venv/bin/python -m unittest discover -s freetalon/logstream/tests -p 'test_*.py' -v"}}], 'RUN105_1': [{'id': 'step_1', 'objective': 'Read the existing notes store and server to ground the edits.', 'assigned_claw': 'bash', 'outputs': [], 'criteria': [{'type': 'exit_code'}], 'inputs': {'clauses': {'verifies': ['C04-4-what-does-not-change']}, 'command': 'cd /home/seeker/freetalon-workspace/tools/heldout/worktrees/b-31054230-run105 && cat freetalon/notes/CHANGE_REQUEST.md freetalon/notes/CONTRACT.md freetalon/notes/store.py freetalon/notes/server.py'}}, {'id': 'step_2', 'objective': 'Extend the notes store with tags, filtered listing, and bulk create.', 'assigned_claw': 'scaffold', 'outputs': [], 'criteria': [{'type': 'file_exists', 'path': 'freetalon/notes/store.py'}], 'inputs': {'clauses': {'implements': ['C01-1-tags-on-notes', 'C02-2-filtered-listing', 'C03-3-bulk-create', 'C04-4-what-does-not-change']}, 'file_path': 'freetalon/notes/store.py', 'content_intent': 'edit'}}, {'id': 'step_3', 'objective': 'Extend the notes server with the tag query param and the bulk route.', 'assigned_claw': 'scaffold', 'outputs': [], 'criteria': [{'type': 'file_exists', 'path': 'freetalon/notes/server.py'}], 'inputs': {'clauses': {'implements': ['C02-2-filtered-listing', 'C03-3-bulk-create']}, 'file_path': 'freetalon/notes/server.py', 'content_intent': 'edit'}}, {'id': 'step_4', 'objective': "Write a new test module covering the change request's pinned behaviors.", 'assigned_claw': 'scaffold', 'outputs': [], 'criteria': [{'type': 'file_exists', 'path': 'tests/test_change_request.py'}], 'inputs': {'clauses': {'verifies': ['C01-1-tags-on-notes', 'C02-2-filtered-listing', 'C03-3-bulk-create', 'C04-4-what-does-not-change']}, 'file_path': 'tests/test_change_request.py', 'content_intent': 'create'}}, {'id': 'step_5', 'objective': 'Run the new notes change-request test module.', 'assigned_claw': 'bash', 'outputs': [], 'criteria': [{'type': 'exit_code'}], 'inputs': {'clauses': {'verifies': ['C01-1-tags-on-notes', 'C02-2-filtered-listing', 'C03-3-bulk-create', 'C04-4-what-does-not-change']}, 'command': './.venv/bin/python -m unittest -v tests.test_notes_change_request'}}, {'id': 'step_6', 'objective': 'Run the full test suite as the final gate.', 'assigned_claw': 'bash', 'outputs': [], 'criteria': [{'type': 'exit_code'}], 'inputs': {'clauses': {'verifies': ['C04-4-what-does-not-change']}, 'command': './.venv/bin/python -m unittest discover -v'}}]}


def _nodes(dicts):
    return [
        PlanNode(
            id=d["id"],
            objective=d.get("objective") or "step",
            depends_on=list(d.get("depends_on") or []),
            assigned_claw=d.get("assigned_claw") or "",
            inputs=copy.deepcopy(d.get("inputs") or {}),
            outputs=list(d.get("outputs") or []),
            acceptance=list(d.get("acceptance") or []),
            criteria=list(d.get("criteria") or []),
        )
        for d in dicts
    ]


def _record(code, message, node_id=None):
    return planner_module.PlanError(
        code=code, message=message, node_id=node_id
    )


def _notes_tree(root: Path) -> Path:
    (root / "freetalon" / "notes").mkdir(parents=True)
    (root / "freetalon" / "__init__.py").write_text("")
    (root / "freetalon" / "notes" / "__init__.py").write_text("")
    (root / "freetalon" / "notes" / "store.py").write_text("x = 1\n")
    (root / "freetalon" / "notes" / "server.py").write_text("x = 1\n")
    (root / "tests").mkdir()
    return root


def _logstream_tree(root: Path) -> Path:
    (root / "freetalon" / "logstream").mkdir(parents=True)
    (root / "freetalon" / "__init__.py").write_text("")
    (root / "freetalon" / "logstream" / "__init__.py").write_text("")
    (root / "freetalon" / "logstream" / "store.py").write_text("x = 1\n")
    (root / "freetalon" / "logstream" / "server.py").write_text("x = 1\n")
    return root


class _FixtureCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()


class TestRun106ResolutionAndSteering(_FixtureCase):
    """Slice B: run 106 inv 1 #1/#2 (run-20261223T232056Z-e0a8b4)."""

    def setUp(self):
        super().setUp()
        _notes_tree(self.root)

    def test_attempt2_candidate_validates(self):
        # #2 moved the test file under the invented module's own
        # path (freetalon/notes/tests/, a directory no earlier
        # version created on disk). The declared write implies
        # the directory, so the module resolves and the candidate
        # draws NO unittest_module rejection. On de86be2 this
        # returned exactly one error -- the rejection that sealed
        # the run.
        errors = planner_module._unittest_module_errors(
            _nodes(FIXTURES["RUN106_2"]), self.root
        )
        self.assertEqual(errors, [])

    def test_attempt1_steering_names_the_grounded_module(self):
        # #1's fragment declares tests/test_notes_change_request.py
        # and the steering names it -- the correct steering the
        # model then followed into the #2 trap.
        errors = planner_module._unittest_module_errors(
            _nodes(FIXTURES["RUN106_1"]), self.root
        )
        self.assertEqual(len(errors), 1)
        self.assertIn(GROUNDED_MODULE, errors[0])
        self.assertIn("the plan's own test file is run as", errors[0])

    def test_attempt1_multi_code_rejection_not_completed(self):
        # #1 was rejected with {test_write_in_delta,
        # unittest_module}: the completion's sole-code fence
        # stands -- a multi-code rejection is never rewritten.
        nodes = copy.deepcopy(FIXTURES["RUN106_1"])
        errors = planner_module._unittest_module_errors(
            _nodes(nodes), self.root
        )
        records = [
            _record("test_write_in_delta", "declared test write", "step_3"),
            _record("unittest_module", errors[0], "step_4"),
        ]
        before = copy.deepcopy(nodes)
        completed = planner_module._complete_unittest_module_delta(
            nodes, records, repo_root=self.root
        )
        self.assertEqual(completed, [])
        self.assertEqual(nodes, before)

    def test_steering_never_names_an_unresolvable_module(self):
        # B.2: two declared test files -- one grounded, one whose
        # path contains a '..' segment so its dotted form can
        # never resolve. Steering names ONLY the grounded one.
        # On de86be2 the steering named both.
        candidate = [
            {
                "id": "step_1",
                "objective": "write the grounded test",
                "depends_on": [],
                "assigned_claw": "scaffold",
                "inputs": {
                    "file_path": "tests/test_grounded.py",
                    "content_intent": "create",
                },
                "outputs": ["tests/test_grounded.py"],
                "acceptance": [],
                "criteria": [],
            },
            {
                "id": "step_2",
                "objective": "write the unresolvable test",
                "depends_on": [],
                "assigned_claw": "scaffold",
                "inputs": {
                    "file_path": "tests/../tests/test_sneaky.py",
                    "content_intent": "create",
                },
                "outputs": ["tests/../tests/test_sneaky.py"],
                "acceptance": [],
                "criteria": [],
            },
            {
                "id": "step_3",
                "objective": "run the invented module",
                "depends_on": ["step_1"],
                "assigned_claw": "bash",
                "inputs": {
                    "command": (
                        "./.venv/bin/python -m unittest " + BAD_MODULE
                    )
                },
                "outputs": [],
                "acceptance": [],
                "criteria": [],
            },
        ]
        errors = planner_module._unittest_module_errors(
            _nodes(candidate), self.root
        )
        self.assertEqual(len(errors), 1)
        self.assertIn("tests.test_grounded", errors[0])
        self.assertNotIn("test_sneaky", errors[0])


class TestRun107AccumulatedWrites(_FixtureCase):
    """Slice A: run 107 inv 2 #1 (run-20261223T234305Z-7b2352)."""

    def setUp(self):
        super().setUp()
        _notes_tree(self.root)

    def test_fragment_declares_no_test_file(self):
        errors = planner_module._unittest_module_errors(
            _nodes(FIXTURES["RUN107_1"]), self.root
        )
        self.assertEqual(len(errors), 1)
        # Generic steering: the fragment itself declares no test
        # file, so no "plan's own test file" steering exists.
        self.assertNotIn("the plan's own test file is run as", errors[0])

    def test_completion_needs_the_accumulated_writes(self):
        # Without the run's accumulated writes the completion
        # cannot fire -- the de86be2 delta-callsite behaviour,
        # and the reason the run died: the only grounded test
        # module in the run lived in an earlier plan version.
        nodes = copy.deepcopy(FIXTURES["RUN107_1"])
        errors = planner_module._unittest_module_errors(
            _nodes(nodes), self.root
        )
        record = _record("unittest_module", errors[0], "step_3")
        completed = planner_module._complete_unittest_module_delta(
            nodes, [record], repo_root=self.root
        )
        self.assertEqual(completed, [])

    def test_completion_fires_with_accumulated_writes(self):
        nodes = copy.deepcopy(FIXTURES["RUN107_1"])
        errors = planner_module._unittest_module_errors(
            _nodes(nodes), self.root
        )
        record = _record("unittest_module", errors[0], "step_3")
        completed = planner_module._complete_unittest_module_delta(
            nodes,
            [record],
            repo_root=self.root,
            extra_written=RUN107_PRODUCED_FILES,
        )
        self.assertEqual(len(completed), 1)
        self.assertEqual(completed[0]["node"], "step_3")
        self.assertEqual(completed[0]["replacement"], GROUNDED_MODULE)
        step_3 = next(n for n in nodes if n["id"] == "step_3")
        self.assertIn(GROUNDED_MODULE, step_3["inputs"]["command"])
        self.assertNotIn(BAD_MODULE, step_3["inputs"]["command"])
        # The repaired candidate now validates.
        self.assertEqual(
            planner_module._unittest_module_errors(
                _nodes(nodes), self.root
            ),
            [],
        )


class TestRun43FreezeSequence(_FixtureCase):
    """Slice C: run 43 inv 1 #1->#2->#3 (run-20261223T223413Z-371f68)."""

    def setUp(self):
        super().setUp()
        from freetalon.orchestrator.localized_recovery import (
            ReplanFreeze,
            freeze_apply,
            freeze_observe,
        )

        self.ReplanFreeze = ReplanFreeze
        self.freeze_apply = freeze_apply
        self.freeze_observe = freeze_observe
        _logstream_tree(self.root)

    def _records(self, dicts):
        errors = planner_module._unittest_module_errors(
            _nodes(dicts), self.root
        )
        return [
            _record("unittest_module", message, "step_2")
            for message in errors
        ]

    def test_freeze_ratchets_the_cleared_clause_shape(self):
        freeze = self.ReplanFreeze()
        # #1: {clause_coverage (C01 unimplemented, C09 unverified),
        # unittest_module x2}. Nothing cleared clause_coverage and
        # both bad modules name step_2: nothing freezes.
        records1 = [
            _record(
                "clause_coverage",
                "C01-records is implemented by no node; "
                "C09-server-construction-server-py is verified by "
                "no node",
                "step_2",
            )
        ] + self._records(FIXTURES["RUN43_1"])
        self.assertEqual(len(records1), 3)
        self.freeze_observe(freeze, copy.deepcopy(FIXTURES["RUN43_1"]), records1)
        self.assertFalse(freeze.clause_frozen)
        self.assertEqual(freeze.commands, {})
        # #2: sole unittest_module (the discover directory). The
        # attempt CLEARED clause_coverage with step_2 implements
        # [C01-records] / verifies all ten: that shape freezes.
        # Its command is a discover form -- never judged as a
        # unittest module invocation -- so no command freezes.
        records2 = self._records(FIXTURES["RUN43_2"])
        self.assertEqual(len(records2), 1)
        self.freeze_observe(freeze, copy.deepcopy(FIXTURES["RUN43_2"]), records2)
        self.assertTrue(freeze.clause_frozen)
        frozen = freeze.clause_declarations["step_2"]
        self.assertEqual(list(frozen["implements"]), ["C01-records"])
        self.assertEqual(list(frozen["verifies"]), TASK_C_CLAUSES)
        self.assertEqual(freeze.commands, {})
        # #3 as recorded regressed to implements [] and drew
        # clause_coverage again. With the freeze imposed, #3's
        # judged shape keeps #2's declarations...
        candidate3 = copy.deepcopy(FIXTURES["RUN43_3"])
        applied = self.freeze_apply(freeze, candidate3)
        self.assertEqual(len(applied), 1)
        self.assertEqual(applied[0]["field"], "clauses")
        coverage = delta_clause_coverage(
            _nodes(candidate3),
            [{"id": clause_id} for clause_id in TASK_C_CLAUSES],
        )
        self.assertIn("C01-records", coverage["implements"])
        self.assertIn(
            "C09-server-construction-server-py", coverage["implements"]
        )
        self.assertEqual(coverage["verifies"], TASK_C_CLAUSES)
        # ...and its ONLY remaining rejection is the discover
        # directory -- the one named gap the freeze cannot close
        # (no grounded replacement exists in this run).
        remaining = planner_module._unittest_module_errors(
            _nodes(candidate3), self.root
        )
        self.assertEqual(len(remaining), 1)
        self.assertIn("freetalon/logstream/tests", remaining[0])
        # Without the freeze, the recorded #3 implements nothing
        # for C01 -- the oscillation the run died of.
        raw_coverage = delta_clause_coverage(
            _nodes(FIXTURES["RUN43_3"]),
            [{"id": clause_id} for clause_id in TASK_C_CLAUSES],
        )
        self.assertNotIn("C01-records", raw_coverage["implements"])

    def test_freeze_yields_to_a_named_rejection(self):
        # A frozen value the validator still rejects is dropped,
        # not re-imposed forever.
        freeze = self.ReplanFreeze()
        self.freeze_observe(
            freeze, copy.deepcopy(FIXTURES["RUN43_2"]), self._records(FIXTURES["RUN43_2"])
        )
        self.assertTrue(freeze.clause_frozen)
        candidate = copy.deepcopy(FIXTURES["RUN43_2"])
        self.freeze_apply(freeze, candidate)
        yielded = self.freeze_observe(
            freeze,
            candidate,
            [
                _record(
                    "clause_coverage",
                    "C01-records is implemented by no node",
                    "step_2",
                )
            ],
            imposed_clause=True,
        )
        self.assertEqual(yielded, 1)
        self.assertFalse(freeze.clause_frozen)


class TestRegressionGuards(_FixtureCase):
    """Runs 104/105 shapes: already-completing routes stay intact."""

    def setUp(self):
        super().setUp()
        _notes_tree(self.root)

    def test_run105_completion_fires_once(self):
        nodes = copy.deepcopy(FIXTURES["RUN105_1"])
        errors = planner_module._unittest_module_errors(
            _nodes(nodes), self.root
        )
        self.assertEqual(len(errors), 1)
        self.assertIn("tests.test_change_request", errors[0])
        record = _record("unittest_module", errors[0], "step_5")
        completed = planner_module._complete_unittest_module_delta(
            nodes, [record], repo_root=self.root
        )
        self.assertEqual(len(completed), 1)
        step_5 = next(n for n in nodes if n["id"] == "step_5")
        self.assertEqual(
            step_5["inputs"]["command"],
            "./.venv/bin/python -m unittest -v tests.test_change_request",
        )
        # Re-applying to the completed candidate is a no-op.
        self.assertEqual(
            planner_module._complete_unittest_module_delta(
                nodes, [record], repo_root=self.root
            ),
            [],
        )

    def test_run104_shape_completion(self):
        candidate = [
            {
                "id": "step_4",
                "objective": "write the test module",
                "depends_on": [],
                "assigned_claw": "scaffold",
                "inputs": {
                    "file_path": "tests/test_change_request.py",
                    "content_intent": "create",
                },
                "outputs": ["tests/test_change_request.py"],
                "acceptance": [],
                "criteria": [],
            },
            {
                "id": "step_5",
                "objective": "run the test module",
                "depends_on": ["step_4"],
                "assigned_claw": "bash",
                "inputs": {
                    "command": (
                        "./.venv/bin/python -m unittest -v "
                        "tests.test_notes_change_request"
                    )
                },
                "outputs": [],
                "acceptance": [],
                "criteria": [],
            },
        ]
        errors = planner_module._unittest_module_errors(
            _nodes(candidate), self.root
        )
        self.assertEqual(len(errors), 1)
        record = _record("unittest_module", errors[0], "step_5")
        completed = planner_module._complete_unittest_module_delta(
            candidate, [record], repo_root=self.root
        )
        self.assertEqual(len(completed), 1)
        self.assertEqual(
            candidate[1]["inputs"]["command"],
            "./.venv/bin/python -m unittest -v tests.test_change_request",
        )


class TestCompletionAccountingAttach(unittest.TestCase):
    """Observability rider: counters ride the terminal exception."""

    def test_attach_only_when_counted(self):
        from freetalon.orchestrator.localized_recovery import (
            attach_completion_accounting,
        )

        exc = LLMResponseError("boom")
        attach_completion_accounting(
            exc,
            suite_gate_completions={"fired": 0, "not_fired": 0},
            unittest_module_completions={"fired": 1, "not_fired": 2},
        )
        self.assertFalse(hasattr(exc, "suite_gate_completions"))
        self.assertEqual(
            exc.unittest_module_completions,
            {"fired": 1, "not_fired": 2},
        )


# ---------------------------------------------------------------------------
# Loop-level wiring (mocked LLM + parse, the established pattern from
# tests/test_unittest_module_delta.py).
# ---------------------------------------------------------------------------


def _envelope(*nodes):
    return json.dumps({"nodes": list(nodes), "metadata": {}})


def _rejection(code, message, node_id):
    error = LLMResponseError(message)
    return planner_module._attach_plan_errors(
        error,
        [planner_module.PlanError(code=code, message=message, node_id=node_id)],
    )


class _PlanDriver:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, system_prompt, user_prompt, settings=None):
        self.calls.append(user_prompt)
        if len(self.responses) > 1:
            return self.responses.pop(0)
        return self.responses[0]


class _ParseScript:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.texts = []

    def __call__(self, response_text, **kwargs):
        self.texts.append(response_text)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        if callable(outcome):
            return outcome(response_text)
        return outcome


def _identity_pass2(text, **kwargs):
    return text, {"calls": 0, "fields_filled": 0, "nodes_completed": 0}


class _LoopCase(unittest.TestCase):
    def setUp(self):
        self.addCleanup(
            planner_module.drain_pending_planner_attempts,
            lambda record: None,
        )
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self._saved = os.environ.pop(LOCALIZED_RECOVERY_ENABLED_ENV, None)
        self.addCleanup(self._restore_env)

    def tearDown(self):
        self._tmp.cleanup()

    def _restore_env(self):
        os.environ.pop(LOCALIZED_RECOVERY_ENABLED_ENV, None)
        if self._saved is not None:
            os.environ[LOCALIZED_RECOVERY_ENABLED_ENV] = self._saved

    def _run(self, driver, parse, **kwargs):
        kwargs.setdefault("repo_root", str(self.root))
        with mock.patch.object(planner_module, "call_llm", driver), (
            mock.patch.object(
                planner_module, "parse_planner_response", parse
            )
        ), mock.patch.object(
            planner_module, "_two_pass_complete", _identity_pass2
        ):
            return planner_module._call_llm_with_repair(
                "system prompt",
                "user prompt",
                SETTINGS,
                max_repairs=6,
                goal_text="Add the change-request endpoint",
                **kwargs,
            )


class TestWholePlanConsultation(_LoopCase):
    """Slice A.2/A.3 at the loop: run 107 inv 2 #1's candidate is
    repaired by the machine before any signature is counted."""

    def setUp(self):
        super().setUp()
        _notes_tree(self.root)

    def test_machine_repair_precedes_signature_counting(self):
        os.environ[LOCALIZED_RECOVERY_ENABLED_ENV] = "1"
        candidate = copy.deepcopy(FIXTURES["RUN107_1"])
        errors = planner_module._unittest_module_errors(
            _nodes(candidate), self.root
        )
        self.assertEqual(len(errors), 1)
        driver = _PlanDriver([_envelope(*candidate)])
        parse = _ParseScript(
            [
                _rejection("unittest_module", errors[0], "step_3"),
                ([], {}),
            ]
        )
        budget = RunStagnationBudget()
        _nodes_out, metadata = self._run(
            driver,
            parse,
            attempt_phase="replan_skeleton",
            accumulated_written=RUN107_PRODUCED_FILES,
            run_budget=budget,
        )
        # Accepted from the FIRST emission: the model was never
        # re-asked, and the re-parse judged the repaired text.
        self.assertEqual(len(driver.calls), 1)
        self.assertEqual(len(parse.texts), 2)
        self.assertIn(GROUNDED_MODULE, parse.texts[1])
        self.assertNotIn(BAD_MODULE, parse.texts[1])
        self.assertEqual(
            metadata["unittest_module_completions"],
            {"fired": 1, "not_fired": 0},
        )
        # A.3: the repaired candidate never reached signature
        # counting, so nothing armed a policy switch or a block.
        self.assertEqual(budget.signature_history, [])
        self.assertIsNone(budget.recovery_blocked)

    def test_flag_off_consults_nothing(self):
        # Flag off: no ledger, no consultation -- the candidate is
        # rejected and the model is re-asked, exactly as de86be2.
        candidate = copy.deepcopy(FIXTURES["RUN107_1"])
        errors = planner_module._unittest_module_errors(
            _nodes(candidate), self.root
        )
        driver = _PlanDriver([_envelope(*candidate)])
        parse = _ParseScript(
            [
                _rejection("unittest_module", errors[0], "step_3"),
                _rejection("unittest_module", errors[0], "step_3"),
                ([], {}),
            ]
        )
        _nodes_out, metadata = self._run(
            driver,
            parse,
            attempt_phase="replan_skeleton",
            accumulated_written=RUN107_PRODUCED_FILES,
        )
        self.assertEqual(len(driver.calls), 3)
        self.assertNotIn("unittest_module_completions", metadata)


class TestLoopFreeze(_LoopCase):
    """Slice C at the loop: run 43 inv 1 #2 -> #3 with the freeze."""

    def setUp(self):
        super().setUp()
        _logstream_tree(self.root)

    def test_frozen_clauses_reach_the_next_candidate(self):
        # The recorded inv 1 sequence, as the machinery processes
        # it: #1 rejected {clause_coverage, unittest_module x2}
        # (frontier = both nodes, so #2's whole-fragment reply
        # applies as a delta and the MERGED plan is judged); #2's
        # merged plan rejected with sole unittest_module (the
        # discover directory) -- that merged candidate is the
        # attempt that CLEARED clause_coverage, and the freeze
        # learns from it; #3 read as a delta over the {step_2}
        # frontier refuses (its step_1 prose mutates the locked
        # node -- the shipped delta_locked_mutation), so the next
        # repair is a whole-plan prompt, the driver repeats #3,
        # and the freeze is imposed on it before parse judges it.
        os.environ[LOCALIZED_RECOVERY_ENABLED_ENV] = "1"
        cand1 = copy.deepcopy(FIXTURES["RUN43_1"])
        cand2 = copy.deepcopy(FIXTURES["RUN43_2"])
        cand3 = copy.deepcopy(FIXTURES["RUN43_3"])
        errors1 = planner_module._unittest_module_errors(
            _nodes(cand1), self.root
        )
        self.assertEqual(len(errors1), 2)
        errors2 = planner_module._unittest_module_errors(
            _nodes(cand2), self.root
        )
        self.assertEqual(len(errors2), 1)

        rejection1 = LLMResponseError("rejected with 3 errors")
        planner_module._attach_plan_errors(
            rejection1,
            [
                _record(
                    "clause_coverage",
                    "open contract clause C01-records (Records) is "
                    "not implemented by any node in this re-plan",
                    None,
                ),
                _record("unittest_module", errors1[0], "step_2"),
                _record("unittest_module", errors1[1], "step_2"),
            ],
        )

        def _accept(text):
            payload = json.loads(text)
            return _nodes(payload["nodes"]), {}

        driver = _PlanDriver(
            [_envelope(*cand1), _envelope(*cand2), _envelope(*cand3)]
        )
        parse = _ParseScript(
            [
                rejection1,
                _rejection("unittest_module", errors2[0], "step_2"),
                _accept,
            ]
        )
        budget = RunStagnationBudget()
        nodes_out, metadata = self._run(
            driver,
            parse,
            attempt_phase="replan_skeleton",
            run_budget=budget,
        )
        # Four attempts: #1 whole-plan, #2 delta merge, #3 delta
        # refusal (no parse), #4 whole-plan with the freeze.
        self.assertEqual(len(driver.calls), 4)
        self.assertEqual(len(parse.texts), 3)
        # The merged plan parse judged at attempt 2 is #2's shape:
        # step_2 implements [C01-records] -- the clearing attempt.
        merged = json.loads(parse.texts[1])
        merged_step_2 = next(
            n for n in merged["nodes"] if n["id"] == "step_2"
        )
        self.assertEqual(
            merged_step_2["inputs"]["clauses"]["implements"],
            ["C01-records"],
        )
        # The candidate parse judged at attempt 4 carries the
        # frozen declarations on step_2 -- not the regressed []
        # the model emitted in #3.
        judged = json.loads(parse.texts[2])
        step_2 = next(n for n in judged["nodes"] if n["id"] == "step_2")
        self.assertEqual(
            step_2["inputs"]["clauses"]["implements"], ["C01-records"]
        )
        self.assertEqual(
            step_2["inputs"]["clauses"]["verifies"], TASK_C_CLAUSES
        )
        self.assertTrue(metadata["replan_freeze"]["clause_frozen"])
        self.assertEqual(
            metadata["replan_freeze"]["imposed"]["clause"], 1
        )
        self.assertIsNotNone(budget.replan_freeze)
        self.assertTrue(budget.replan_freeze.clause_frozen)


if __name__ == "__main__":
    unittest.main()
