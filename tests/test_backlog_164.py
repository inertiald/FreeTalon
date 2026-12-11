"""BACKLOG #164: the four verify7 Diagnosis-A fixes.

A-1 (no-op repair accounting): a repair/re-plan version whose
materialized diff is empty on every declared target counts as a
failed attempt -- noted on the judge, carried into the next
brief as rendered feedback, and into the stagnation record.
Replay: verification #7 run 21 (a #156-noted test repair
re-filled byte-identical content in three consecutive re-plans,
tree shas constant, and no gate counted any of them).

A-2 (fill no-op blast radius): a fill stall escalates per node
first -- the stalling node changes fill strategy -- and the
plan-level abort fires only when a second DISTINCT strategy
stalls on the same node. Replay: run 18 (one node's repeated
no_op_edit fill aborted the whole plan).

A-3 (suspect-determination binding): when the system's
test-suspect determination stands for a failing test, re-plan
deltas that edit the implementation without writing the
suspect test file are rejected at the parse and at the judge's
acceptance gate. Replay: run 17 (~15 implementation-side
attempts against a test-side defect shape).

A-4 (declaration-omission self-repair): a delta rejected
SOLELY for a missing "implements" declaration that is
mechanically derivable (the node's verified clauses that are
frozen, in the brief's uncovered set, and already implemented
by a sibling in the same delta) gets one system annotation +
re-validation before the rejection counts. Replay: run 23
(step_2 verified C05-windows, the open clause its store.py
sibling implemented, and died on the missing label).
"""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from freetalon.orchestrator import planner as planner_module
from freetalon.orchestrator.judge import Judge, RunBudget
from freetalon.orchestrator.lineage import drain_pending_lineage
from freetalon.orchestrator.loop import LoopRunner, _repair_noop_record
from freetalon.orchestrator.memory import ExperimentStore
from freetalon.orchestrator.models import (
    ExecutionPlan,
    GoalContract,
    PlanNode,
    TaskIntent,
)
from freetalon.orchestrator.planner import (
    _collect_plan_error_records,
    _delta_suspect_binding_errors,
    _fill_node_payload,
    _format_brief_for_prompt,
    parse_planner_response,
)
from freetalon.orchestrator.run_store import RunStore
from freetalon.orchestrator.state_store import ExecutionPlanStateStore
from freetalon.orchestrator.tool_registry import ToolRegistry, register_default_claws


# ── A-1: the no-op record helper ────────────────────────────────


class TestRepairNoopRecord(unittest.TestCase):
    def test_identical_bytes_on_every_target_is_a_noop(self):
        record = _repair_noop_record(
            2,
            ["mod.py"],
            {"mod.py": b"A\n"},
            {"mod.py": b"A\n"},
        )
        self.assertIsNotNone(record)
        self.assertEqual(record["version"], 2)
        self.assertEqual(record["targets"], ["mod.py"])
        self.assertTrue(record["materialized_diff_hash"])

    def test_changed_target_is_not_a_noop(self):
        self.assertIsNone(
            _repair_noop_record(
                2, ["mod.py"], {"mod.py": b"A\n"}, {"mod.py": b"B\n"}
            )
        )

    def test_created_target_is_not_a_noop(self):
        self.assertIsNone(
            _repair_noop_record(
                2, ["mod.py"], {"mod.py": None}, {"mod.py": b"B\n"}
            )
        )

    def test_unaccounted_target_defeats_the_proof(self):
        # A target missing from either snapshot cannot be proven
        # unchanged -- the conservative #163 stance.
        self.assertIsNone(
            _repair_noop_record(2, ["mod.py"], {}, {"mod.py": b"A\n"})
        )
        self.assertIsNone(_repair_noop_record(2, [], {}, {}))

    def test_never_materialized_targets_prove_nothing(self):
        self.assertIsNone(
            _repair_noop_record(
                2, ["mod.py"], {"mod.py": None}, {"mod.py": None}
            )
        )


# ── A-1: judge accounting + brief rendering ─────────────────────


class TestRepairNoopJudgeAccounting(unittest.TestCase):
    def _failed_node(self) -> PlanNode:
        return PlanNode(
            id="node-t",
            objective="Run the store tests",
            assigned_claw="bash",
            inputs={
                "command": "python -m unittest tests.test_mod",
                "stderr": (
                    "FAIL: test_window (tests.test_mod.TestMod.test_window)\n"
                    "AssertionError\n"
                ),
            },
            criteria=[{"type": "exit_code", "equals": 0}],
        )

    def _plan(self, node: PlanNode) -> ExecutionPlan:
        return ExecutionPlan(
            plan_id="plan-164",
            intent=TaskIntent(goal="goal"),
            nodes=[node],
            metadata={},
        )

    def test_brief_carries_the_accounting_and_feedback(self):
        judge = Judge(RunBudget(max_replans=3))
        node = self._failed_node()
        plan = self._plan(node)
        judge._anchoring_fields(plan, 1, [node])
        judge.note_repair_noop(
            version=2,
            targets=["tests/test_mod.py"],
            materialized_diff_hash="deadbeef",
        )
        fields = judge._anchoring_fields(plan, 2, [node])
        self.assertEqual(fields["repair_noop"]["version"], 2)
        self.assertEqual(fields["repair_noop"]["targets"], ["tests/test_mod.py"])
        self.assertEqual(fields["repair_noop"]["count"], 1)
        self.assertEqual(fields["repair_noop"]["versions"], [2])
        self.assertIn("FAILED repair attempt", fields["repair_noop_feedback"])
        self.assertIn("tests/test_mod.py", fields["repair_noop_feedback"])
        # The stagnation record (identical failing set across the
        # two briefs) carries the same accounting.
        self.assertEqual(fields["stagnation"]["repair_noop_versions"], [2])
        self.assertEqual(
            fields["stagnation"]["materialized_diff_hash"], "deadbeef"
        )

    def test_no_noop_no_fields(self):
        judge = Judge(RunBudget(max_replans=3))
        node = self._failed_node()
        fields = judge._anchoring_fields(self._plan(node), 1, [node])
        self.assertNotIn("repair_noop", fields)
        self.assertNotIn("repair_noop_feedback", fields)

    def test_brief_prompt_renders_the_feedback(self):
        brief = {
            "repair_noop_feedback": (
                "Repair no-op (system, BACKLOG #164): the re-plan "
                "that produced plan version 2 declared write "
                "target(s) tests/test_mod.py but materialized NO "
                "change."
            )
        }
        rendered = _format_brief_for_prompt(brief)
        self.assertIn("Repair no-op (system, BACKLOG #164)", rendered)
        self.assertNotIn(
            "Repair no-op", _format_brief_for_prompt({})
        )


# ── A-1: the loop replay (run 21's shape) ───────────────────────


class _AuditCapture:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []

    def log(self, event: str, **fields) -> None:
        self.events.append((event, fields))


def _loop_runner(tmp: str, audit: _AuditCapture) -> LoopRunner:
    store = ExecutionPlanStateStore(db_path=Path(tmp) / "state.db")
    registry = ToolRegistry(strict=True)
    register_default_claws(registry)
    return LoopRunner(
        store,
        registry,
        run_store=RunStore(Path(tmp) / "runs"),
        memory_store=ExperimentStore(Path(tmp) / "memory.db"),
        audit_logger=audit,
    )


def _write_node(content: str) -> PlanNode:
    return PlanNode(
        id="node-w",
        objective="Write the module",
        assigned_claw="scaffold",
        inputs={"file_path": "mod.py", "content": content},
        criteria=[{"type": "exit_code", "equals": 0}],
        hypothesis="the module is written",
    )


def _bash_node(command: str) -> PlanNode:
    return PlanNode(
        id="node-t",
        objective="Run the marker check",
        assigned_claw="bash",
        inputs={"command": command},
        criteria=[{"type": "exit_code", "equals": 0}],
        hypothesis="the marker check passes",
    )


class TestRepairNoopLoopReplay(unittest.TestCase):
    def test_byte_identical_repair_counts_as_failed_attempt(self):
        with tempfile.TemporaryDirectory() as tmp:
            audit = _AuditCapture()
            runner = _loop_runner(tmp, audit)
            tree = Path(tmp) / "tree"
            tree.mkdir()
            plan = ExecutionPlan(
                plan_id="plan-164-noop",
                intent=TaskIntent(goal="noop goal"),
                nodes=[_write_node("A\n"), _bash_node("exit 1")],
                metadata={"repo_root": str(tree)},
            )
            runner._store.save(plan)
            contract = GoalContract(
                objective="noop goal", budget=RunBudget(max_replans=3)
            )
            briefs: list[dict] = []

            def replan_fn(brief):
                briefs.append(brief)
                if brief["plan_version"] == 1:
                    # Run 21's shape: the repair re-fills the
                    # target byte-identically.
                    return [_write_node("A\n"), _bash_node("exit 2")]
                return [_write_node("B\n"), _bash_node("true")]

            result = runner.run_plan(plan, contract, replan_fn=replan_fn)
            self.assertEqual(result.plan_versions, 3)
            self.assertEqual(len(briefs), 2)
            self.assertNotIn("repair_noop", briefs[0])
            self.assertEqual(briefs[1]["repair_noop"]["version"], 2)
            self.assertEqual(briefs[1]["repair_noop"]["targets"], ["mod.py"])
            self.assertIn("mod.py", briefs[1]["repair_noop_feedback"])
            self.assertIn(
                "loop.replan.repair_noop",
                [event for event, _fields in audit.events],
            )
            self.assertEqual(
                (tree / "mod.py").read_text(encoding="utf-8"), "B\n"
            )

    def test_real_repair_diff_counts_normally(self):
        with tempfile.TemporaryDirectory() as tmp:
            audit = _AuditCapture()
            runner = _loop_runner(tmp, audit)
            tree = Path(tmp) / "tree"
            tree.mkdir()
            plan = ExecutionPlan(
                plan_id="plan-164-real",
                intent=TaskIntent(goal="real goal"),
                nodes=[_write_node("A\n"), _bash_node("exit 1")],
                metadata={"repo_root": str(tree)},
            )
            runner._store.save(plan)
            contract = GoalContract(
                objective="real goal", budget=RunBudget(max_replans=3)
            )
            briefs: list[dict] = []

            def replan_fn(brief):
                briefs.append(brief)
                if brief["plan_version"] == 1:
                    return [_write_node("B\n"), _bash_node("exit 2")]
                return [_write_node("C\n"), _bash_node("true")]

            result = runner.run_plan(plan, contract, replan_fn=replan_fn)
            self.assertEqual(result.plan_versions, 3)
            self.assertNotIn("repair_noop", briefs[1])
            self.assertNotIn(
                "loop.replan.repair_noop",
                [event for event, _fields in audit.events],
            )


# ── A-2: fill strategy change (run 18's shape) ──────────────────


@contextlib.contextmanager
def _flag(value):
    with patch.dict(os.environ, {}, clear=False):
        os.environ.pop("FREETALON_FILL_STAGNATION_ENABLED", None)
        os.environ.pop("FREETALON_FILL_STAGNATION_LIMIT", None)
        if value is not None:
            os.environ["FREETALON_FILL_STAGNATION_ENABLED"] = value
        yield


def _run_fill(node, intent, responses, existing_source, phase="content_fill"):
    prompts: list[str] = []
    records: list[dict] = []

    def fake_call(system, prompt, settings=None):
        prompts.append(prompt)
        return responses[min(len(prompts) - 1, len(responses) - 1)]

    def fake_record(**kwargs):
        records.append(kwargs)

    with patch(
        "freetalon.orchestrator.planner.call_llm", side_effect=fake_call
    ), patch(
        "freetalon.orchestrator.planner._record_planner_attempt",
        side_effect=fake_record,
    ):
        try:
            candidate, attempts = _fill_node_payload(
                node,
                intent,
                settings=None,
                skeleton_json="[]",
                obligations="",
                spec_section="",
                inventory_section="",
                existing_source=existing_source,
                prior_dicts=[],
                repo_root=None,
                goal_text="goal",
                attempt_phase=phase,
            )
            return prompts, records, candidate, attempts, None
        except Exception as exc:  # noqa: BLE001 -- the harness returns it
            return prompts, records, None, None, exc


class TestFillStrategyChange164(unittest.TestCase):
    def setUp(self) -> None:
        drain_pending_lineage(lambda record: None)

    def tearDown(self) -> None:
        drain_pending_lineage(lambda record: None)

    def test_repair_fill_stall_switches_strategy_and_recovers(self):
        # Run 18's shape, one level down: a repair fill whose
        # scoped-edit payload repeats identically (the search
        # text never lands). At base the second repeat aborted
        # the fill (and with it the plan); the fill now changes
        # strategy to the whole-file representation and the
        # repair lands.
        node = PlanNode(
            id="node-r",
            objective="Repair the module",
            assigned_claw="scaffold",
            inputs={
                "file_path": "mod.py",
                "overwrite_justification": "the standing value is wrong",
            },
            criteria=[{"type": "file_exists", "path": "mod.py"}],
        )
        not_found = json.dumps(
            {"edits": [{"search": "VALUE = 9\n", "replace": "VALUE = 2\n"}]}
        )
        with _flag("1"):
            prompts, records, candidate, attempts, exc = _run_fill(
                node,
                "whole_file",
                [not_found, not_found, json.dumps({"content": "VALUE = 2\n"})],
                existing_source="VALUE = 1\n",
                phase="replan_content_fill",
            )
        self.assertIsNone(exc)
        self.assertIsNotNone(candidate)
        self.assertEqual(candidate["inputs"]["content"], "VALUE = 2\n")
        self.assertEqual(
            [r["outcome"] for r in records],
            ["rejected", "stalled", "accepted"],
        )
        stalled_notes = records[1].get("fill_notes") or ()
        self.assertTrue(
            any(
                n.startswith("fill_strategy_change: edits -> whole_file")
                for n in stalled_notes
            )
        )
        self.assertIn(
            "Fill strategy change (system, BACKLOG #164)", prompts[2]
        )

    def test_first_stall_alone_never_aborts(self):
        # A fill that stalls once and then succeeds under the
        # ORIGINAL strategy's next (different) payload is
        # untouched by the escalation: no switch is forced by a
        # stall that does not repeat. (Preserved shape: differing
        # deltas burn the ordinary path -- see also
        # test_fill_stagnation tests b/d.)
        node = PlanNode(
            id="node-c",
            objective="Write the module",
            assigned_claw="scaffold",
            inputs={"file_path": "mod.py", "content_intent": "create"},
            criteria=[{"type": "file_exists", "path": "mod.py"}],
        )
        with _flag("1"):
            prompts, records, candidate, attempts, exc = _run_fill(
                node,
                "create",
                [json.dumps({"content": 123}), json.dumps({"content": "ok\n"})],
                existing_source=None,
            )
        self.assertIsNone(exc)
        self.assertEqual(candidate["inputs"]["content"], "ok\n")
        self.assertEqual(
            [r["outcome"] for r in records], ["rejected", "accepted"]
        )


# ── A-3: suspect-determination binding (run 17's shape) ─────────

SUSPECT_FILE = "tests/test_logstream_store.py"
SUSPECT_REASON = (
    "the failure traceback's frames live in the test file and in "
    "none of the modules it exercises"
)


def _scaffold(node_id: str, target: str, clauses=None) -> PlanNode:
    inputs: dict = {"file_path": target, "content": "x = 1\n"}
    if clauses is not None:
        inputs["clauses"] = clauses
    return PlanNode(
        id=node_id,
        objective=f"write {target}",
        assigned_claw="scaffold",
        inputs=inputs,
        criteria=[{"type": "file_exists", "path": target}],
    )


class TestSuspectBinding164(unittest.TestCase):
    def test_planner_limb_rejects_impl_only_delta(self):
        errors = _delta_suspect_binding_errors(
            [_scaffold("n1", "freetalon/logstream/store.py")],
            {SUSPECT_FILE: SUSPECT_REASON},
        )
        self.assertEqual(len(errors), 1)
        self.assertIn("suspect_determination_binding", errors[0])
        self.assertIn(SUSPECT_FILE, errors[0])

    def test_planner_limb_admits_delta_writing_the_suspect_file(self):
        errors = _delta_suspect_binding_errors(
            [
                _scaffold("n1", "freetalon/logstream/store.py"),
                _scaffold("n2", SUSPECT_FILE),
            ],
            {SUSPECT_FILE: SUSPECT_REASON},
        )
        self.assertEqual(errors, [])

    def test_planner_limb_silent_without_determination(self):
        node = _scaffold("n1", "freetalon/logstream/store.py")
        self.assertEqual(_delta_suspect_binding_errors([node], None), [])
        self.assertEqual(_delta_suspect_binding_errors([node], {}), [])

    def test_planner_limb_ignores_test_only_delta(self):
        errors = _delta_suspect_binding_errors(
            [_scaffold("n1", "tests/test_other.py")],
            {SUSPECT_FILE: SUSPECT_REASON},
        )
        self.assertEqual(errors, [])

    def test_collector_records_the_binding_as_cheap(self):
        records, cheap = _collect_plan_error_records(
            [
                _scaffold(
                    "n1",
                    "freetalon/logstream/store.py",
                    clauses={"implements": [], "verifies": []},
                )
            ],
            clauses=[{"id": "C05-windows", "heading": "Windows"}],
            clause_mode="delta",
            test_suspect_files={SUSPECT_FILE: SUSPECT_REASON},
        )
        codes = [record.code for record in records]
        self.assertIn("suspect_determination_binding", codes)
        self.assertTrue(cheap)

    def test_judge_limb_rejects_impl_only_delta(self):
        judge = Judge(RunBudget(max_replans=3))
        brief = {
            "failing_tests": [],
            "suspect_map": {
                "t": {
                    "file": SUSPECT_FILE,
                    "test_suspect": True,
                    "test_suspect_reason": SUSPECT_REASON,
                }
            },
        }
        rejection = judge.validate_delta_plan(
            brief,
            [_scaffold("n1", "freetalon/logstream/store.py")],
            known_failure_records=[],
            repo_root=None,
        )
        self.assertIsNotNone(rejection)
        self.assertIn("suspect_determination_binding", rejection)

    def test_judge_limb_admits_mixed_delta_and_absent_map(self):
        judge = Judge(RunBudget(max_replans=3))
        impl = _scaffold(
            "n1",
            "freetalon/logstream/store.py",
            clauses={"implements": ["C05"], "verifies": []},
        )
        test = _scaffold(
            "n2",
            SUSPECT_FILE,
            clauses={"implements": ["C05"], "verifies": ["C05"]},
        )
        brief = {
            "failing_tests": [],
            "suspect_map": {
                "t": {
                    "file": SUSPECT_FILE,
                    "test_suspect": True,
                    "test_suspect_reason": SUSPECT_REASON,
                }
            },
        }
        self.assertIsNone(
            judge.validate_delta_plan(
                brief, [impl, test], known_failure_records=[], repo_root=None
            )
        )
        # No determination in the brief: aim is free.
        self.assertIsNone(
            judge.validate_delta_plan(
                {"failing_tests": []},
                [impl],
                known_failure_records=[],
                repo_root=None,
            )
        )


# ── A-4: declaration-omission self-repair (run 23's shape) ──────

CLAUSES_164 = [
    {"id": "C05-windows", "heading": "Windows"},
    {"id": "C06-store-api", "heading": "Store API"},
]
TEST_FILE_164 = "tests/test_logstream_store.py"
TEST_CONTENT_164 = (
    "import unittest\n\n\n"
    "class TestLogStreamStore(unittest.TestCase):\n"
    "    def test_windows_list(self):\n"
    "        self.assertEqual(1, 1)\n"
)


def _raw_scaffold_164(node_id, target, clauses, content="x = 1\n"):
    return {
        "id": node_id,
        "objective": f"write {target}",
        "depends_on": [],
        "assigned_claw": "scaffold",
        "inputs": {
            "file_path": target,
            "content": content,
            "clauses": clauses,
        },
        "outputs": [],
        "acceptance": ["The file exists."],
        "criteria": [{"type": "file_exists", "path": target}],
        "error": None,
    }


def _run23_raw(step2_verifies):
    """Run 23 attempt-1's shape: the store.py sibling implements
    the open clause; the test node verifies it and omits the
    implements label."""
    return [
        _raw_scaffold_164(
            "step_1",
            "freetalon/logstream/store.py",
            {"implements": ["C05-windows"], "verifies": []},
            content="def windows():\n    return []\n",
        ),
        _raw_scaffold_164(
            "step_2",
            TEST_FILE_164,
            {"implements": [], "verifies": step2_verifies},
            content=TEST_CONTENT_164,
        ),
        {
            "id": "step_3",
            "objective": "run the store tests",
            "depends_on": ["step_1", "step_2"],
            "assigned_claw": "bash",
            "inputs": {
                "command": "python -m unittest tests.test_logstream_store",
                "clauses": {"implements": [], "verifies": ["C05-windows"]},
            },
            "outputs": [],
            "acceptance": ["The tests run."],
            "criteria": [{"type": "exit_code", "equals": 0}],
            "error": None,
        },
    ]


def _parse_164(raw_nodes, root, **kwargs):
    return parse_planner_response(
        json.dumps({"nodes": raw_nodes, "metadata": {}}),
        repo_root=root,
        clauses=CLAUSES_164,
        clause_mode="delta",
        skeleton=True,
        **kwargs,
    )


class TestDeclarationSelfRepair164(unittest.TestCase):
    def _root(self, tmp: str) -> Path:
        root = Path(tmp)
        target = root / TEST_FILE_164
        target.parent.mkdir(parents=True)
        target.write_text("import unittest\n", encoding="utf-8")
        return root

    def test_run23_shape_is_self_repaired_and_accepted(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self._root(tmp)
            nodes, metadata = _parse_164(
                _run23_raw(["C05-windows"]),
                root,
                clause_required=["C05-windows"],
            )
            test_node = next(
                node
                for node in nodes
                if (node.inputs or {}).get("file_path") == TEST_FILE_164
            )
            self.assertEqual(
                test_node.inputs["clauses"]["implements"], ["C05-windows"]
            )
            self.assertEqual(
                metadata["declaration_self_repairs"],
                [
                    {
                        "node": "step_2",
                        "implements_added": ["C05-windows"],
                        "derived_from": "verifies",
                    }
                ],
            )

    def test_no_open_set_no_derivation(self):
        # The #156 fixture's term: with no uncovered clauses
        # handed to the parse, the omission is not derivable and
        # the rejection stands exactly as today.
        with tempfile.TemporaryDirectory() as tmp:
            root = self._root(tmp)
            with self.assertRaises(Exception) as caught:
                _parse_164(
                    _run23_raw(["C05-windows"]), root, clause_required=[]
                )
            messages = [
                record.message
                for record in getattr(caught.exception, "plan_errors", [])
            ]
            self.assertTrue(
                any("test_write_in_delta" in m for m in messages), messages
            )

    def test_underivable_omission_still_rejects(self):
        # The test node verifies nothing: there is no declaration
        # to derive, so the rejection stands (and the attempt is
        # not annotated onto the rejection).
        with tempfile.TemporaryDirectory() as tmp:
            root = self._root(tmp)
            with self.assertRaises(Exception) as caught:
                _parse_164(
                    _run23_raw([]),
                    root,
                    clause_required=["C05-windows"],
                )
            messages = [
                record.message
                for record in getattr(caught.exception, "plan_errors", [])
            ]
            self.assertTrue(
                any("test_write_in_delta" in m for m in messages), messages
            )
            self.assertFalse(
                getattr(caught.exception, "declaration_self_repairs", [])
            )

    def test_judge_level_self_repair(self):
        judge = Judge(RunBudget(max_replans=3))
        brief = {
            "failing_tests": [
                "tests.test_logstream_store.TestLogStreamStore.test_windows_list"
            ],
            "uncovered_clauses": [{"id": "C05-windows"}],
        }
        impl = _scaffold(
            "step_1",
            "freetalon/logstream/store.py",
            clauses={"implements": ["C05-windows"], "verifies": []},
        )
        test = _scaffold(
            "step_2",
            TEST_FILE_164,
            clauses={"implements": [], "verifies": ["C05-windows"]},
        )
        nodes = [impl, test]
        rejection = judge.validate_delta_plan(
            brief, nodes, known_failure_records=[], repo_root=None
        )
        self.assertIsNotNone(rejection)
        self.assertIn('declaring no "implements" clauses', rejection)
        annotations = judge.declaration_self_repair(brief, nodes, CLAUSES_164)
        self.assertEqual(
            annotations,
            [
                {
                    "node": "step_2",
                    "implements_added": ["C05-windows"],
                    "derived_from": "verifies",
                }
            ],
        )
        self.assertIsNone(
            judge.validate_delta_plan(
                brief, nodes, known_failure_records=[], repo_root=None
            )
        )

    def test_judge_level_no_uncovered_no_derivation(self):
        judge = Judge(RunBudget(max_replans=3))
        test = _scaffold(
            "step_2",
            TEST_FILE_164,
            clauses={"implements": [], "verifies": ["C05-windows"]},
        )
        self.assertIsNone(
            judge.declaration_self_repair(
                {"failing_tests": [], "uncovered_clauses": []},
                [test],
                CLAUSES_164,
            )
        )


if __name__ == "__main__":
    unittest.main()
