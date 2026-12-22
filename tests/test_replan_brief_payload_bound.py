"""Tests for the re-plan brief payload bound (run 69 / run 26).

Run 69 (2026-12-21) recurred run 26's overflow verbatim: a re-plan
emitted a 50-node plan (all FAIL), the next re-plan brief serialized
at 279,986 bytes — failed_nodes 115,328 chars + memory 85,437
chars — and two replan_skeleton calls were rejected at 28,616 /
28,685 tokens against the 24,576-token window. The brief
construction seam (Judge.build_replan_brief) now bounds the
serialized failed_nodes and memory payloads. These tests reproduce
the run-69 shape and pin the two halves of the contract:

- an oversized input produces a brief under the bound, with the
  decision-relevant failure information preserved (distinct failure
  signatures in full; repeats summarized, never silently dropped);
- a normal-size brief is byte-identical to pre-change behavior
  (no bound stamps, entries untouched).
"""

from __future__ import annotations

import json
import unittest

from freetalon.orchestrator.judge import (
    _REPLAN_FAILED_NODES_MAX_CHARS,
    _REPLAN_MEMORY_MAX_CHARS,
    Judge,
    _bound_failed_entries,
    _serialized_chars,
)
from freetalon.orchestrator.models import (
    ExecutionPlan,
    GoalContract,
    PlanNode,
    PlanStatus,
    RunBudget,
    TaskIntent,
)

_SIGNATURE = "ModuleNotFoundError: No module named 'freetalon.notes.tests'"

_OBJECTIVE = (
    "Running the existing test module by itself reveals the precise "
    "failure so the fix can target it precisely."
)
_HYPOTHESIS = (
    "Running the existing test module by itself reveals the precise "
    "failure so the fix can target it."
)
_COMMAND = (
    "cd /home/seeker/freetalon-workspace/tools/heldout/worktrees/"
    "b-8065096c-run69 && ./.venv/bin/python -m unittest "
    "freetalon.notes.tests.test_change_request -v"
)


def _stderr(signature: str = _SIGNATURE, pad_lines: int = 6) -> str:
    lines = [
        "tests (unittest.loader._FailedTest.tests) ... ERROR",
        "",
        "======================================================================",
        "ERROR: tests (unittest.loader._FailedTest.tests)",
        "----------------------------------------------------------------------",
        "ImportError: Failed to import test module: tests",
        "Traceback (most recent call last):",
        '  File "/usr/lib/python3.12/unittest/loader.py", line 137, in loadTestsFromName',
        "    module = __import__(module_name)",
        signature,
    ]
    lines += [f"noise line {i} " + "x" * 60 for i in range(pad_lines)]
    return "\n".join(lines)


def _measurement(node_id: str) -> dict:
    return {
        "node_id": node_id,
        "verdict": "FAIL",
        "exit_code": 1,
        "duration_s": 0.207,
        "envelope_status": "completed",
        "measured_at": "2026-12-21T21:07:34.347195+00:00",
        "metrics": {},
        "plan_version": 4,
        "results": [
            {
                "criterion": {"type": "exit_code"},
                "detail": "exit_code 1 != 0",
                "measured": True,
                "passed": False,
            }
        ],
    }


def _failed_node(index: int, signature: str = _SIGNATURE) -> PlanNode:
    node_id = f"node-{index}"
    node = PlanNode(
        id=node_id,
        objective=_OBJECTIVE,
        assigned_claw="bash",
        hypothesis=_HYPOTHESIS,
        inputs={
            "command": _COMMAND,
            "clauses": {
                "implements": [],
                "verifies": [
                    "C01-1-tags-on-notes",
                    "C02-2-filtered-listing",
                    "C03-3-bulk-create",
                    "C04-4-what-does-not-change",
                ],
            },
            "exit_code": 1,
            "stderr": _stderr(signature),
            "stdout": "",
        },
        measurement=_measurement(node_id),
        error="failed criterion: exit_code 1 != 0",
    )
    node.status = PlanStatus.FAILED
    return node


def _memory_record(index: int) -> dict:
    return {
        "run_id": "run-20261221T203852Z-e086c1",
        "goal_key": "95fae518bcbef07b",
        "domain": "python, bash, analysis, general, python, bash, analysis, general",
        "node_id": f"node-{index}",
        "ts": "2026-12-21T21:07:34+00:00",
        "hypothesis": _HYPOTHESIS,
        "approach": {
            "capability": "bash",
            "data_window": "",
            "key_params": {
                "command": _COMMAND,
                "exit_code": 1,
                "stderr": _stderr(),
                "stdout": "",
            },
        },
        "measurement": _measurement(f"node-{index}"),
        "decision": "REPLAN",
        "lesson": (
            f"Lesson {index}: the test module import failed before any "
            "test ran; the delta must fix the module path, not the tests. "
            "Recorded from the node's own captured output in this run."
        ),
    }


def _run69_shape():
    """50 failed nodes sharing one signature + 50 memory records."""
    nodes = [_failed_node(i) for i in range(1, 51)]
    plan = ExecutionPlan(
        plan_id="plan-37aff8300572",
        intent=TaskIntent(goal="g"),
        nodes=nodes,
        status=PlanStatus.FAILED,
    )
    memory = [_memory_record(i) for i in range(1, 51)]
    measurements = [_measurement(f"node-{i}") for i in range(1, 51)]
    return plan, memory, measurements


def _brief(plan, memory, measurements, version=4):
    judge = Judge(RunBudget())
    return judge.build_replan_brief(
        GoalContract(objective="notes store with tags"),
        plan,
        measurements,
        memory,
        plan_version=version,
    )


class TestRun69ShapeIsBounded(unittest.TestCase):
    def test_oversized_brief_stays_under_the_caps(self):
        plan, memory, measurements = _run69_shape()
        brief = _brief(plan, memory, measurements)
        failed_chars = len(json.dumps(brief["failed_nodes"]))
        memory_chars = len(json.dumps(brief["memory"]))
        self.assertLessEqual(failed_chars, _REPLAN_FAILED_NODES_MAX_CHARS)
        self.assertLessEqual(memory_chars, _REPLAN_MEMORY_MAX_CHARS)
        # The stamps record the bound, with the original sizes.
        self.assertIn("failed_nodes_bound", brief)
        self.assertIn("memory_bound", brief)
        self.assertEqual(brief["failed_nodes_bound"]["original_count"], 50)
        self.assertGreater(
            brief["failed_nodes_bound"]["original_chars"],
            _REPLAN_FAILED_NODES_MAX_CHARS,
        )
        self.assertEqual(brief["memory_bound"]["original_count"], 50)
        self.assertGreater(
            brief["memory_bound"]["original_chars"], _REPLAN_MEMORY_MAX_CHARS
        )
        self.assertEqual(
            brief["memory_bound"]["kept_records"]
            + brief["memory_bound"]["omitted_records"],
            50,
        )

    def test_signature_survives_and_repeats_are_summarized(self):
        plan, memory, measurements = _run69_shape()
        brief = _brief(plan, memory, measurements)
        entries = brief["failed_nodes"]
        # Every failed node is accounted for: kept (full or summary)
        # plus any omitted ids recorded in the stamp.
        stamp = brief["failed_nodes_bound"]
        self.assertEqual(
            len(entries) + len(stamp["omitted_node_ids"]), 50
        )
        # The one distinct failure signature of run 69 survives in
        # full diagnostics on the first entry carrying it.
        full = [e for e in entries if e.get("diagnostics")]
        self.assertTrue(full)
        self.assertIn(_SIGNATURE, full[0]["diagnostics"])
        # Repeats of the same signature do not re-carry the text:
        # they point at the carrier or carry the fingerprint as a
        # summary.
        for entry in entries[1:]:
            if entry.get("diagnostic_same_as"):
                self.assertEqual(entry["diagnostic_same_as"], entries[0]["id"])
                self.assertEqual(entry["diagnostics"], "")
            if entry.get("summarized_by_brief_bound"):
                self.assertEqual(
                    entry.get("diagnostic_fingerprint"), _SIGNATURE
                )
        # Summarized entries keep the signature-bearing inputs the
        # repeat gate needs (command + clause declarations), and no
        # entry — full or summary — carries captured output in its
        # inputs under the bound.
        for entry in entries:
            self.assertNotIn("stderr", entry.get("inputs") or {})
            self.assertNotIn("stdout", entry.get("inputs") or {})
            self.assertEqual(
                (entry.get("inputs") or {}).get("command"), _COMMAND
            )

    def test_bounded_brief_still_rejects_a_repeat_delta(self):
        # The repeat gate reads the bounded brief: 50 failed write
        # nodes (oversized brief) bound, and a delta node repeating
        # a failed write — same target, identical payload — is
        # still rejected as a repeat of the failed approach.
        content = "def store():\n    return None\n" + "# filler\n" * 200
        nodes = []
        for i in range(1, 51):
            node = PlanNode(
                id=f"node-{i}",
                objective=_OBJECTIVE,
                assigned_claw="file_writer",
                hypothesis=_HYPOTHESIS,
                inputs={
                    "file_path": "freetalon/notes/store.py",
                    "content": content,
                    "exit_code": 1,
                    "stderr": _stderr(),
                    "stdout": "",
                },
                measurement=_measurement(f"node-{i}"),
                error="failed criterion: exit_code 1 != 0",
            )
            node.status = PlanStatus.FAILED
            nodes.append(node)
        plan = ExecutionPlan(
            plan_id="p-write",
            intent=TaskIntent(goal="g"),
            nodes=nodes,
            status=PlanStatus.FAILED,
        )
        brief = _brief(plan, [], [_measurement("node-1")], version=2)
        self.assertIn("failed_nodes_bound", brief)
        judge = Judge(RunBudget())
        repeat = PlanNode(
            id="node-1",
            objective=_OBJECTIVE,
            assigned_claw="file_writer",
            hypothesis=_HYPOTHESIS,
            inputs={
                "file_path": "freetalon/notes/store.py",
                "content": content,
            },
        )
        error = judge.validate_delta_plan(brief, [repeat])
        self.assertIsNotNone(error)
        self.assertIn("repeats failed approach", error)

    def test_memory_keeps_newest_and_drops_captured_output(self):
        plan, memory, measurements = _run69_shape()
        brief = _brief(plan, memory, measurements)
        kept = brief["memory"]
        self.assertTrue(kept)
        # Memory arrives newest-first; the kept records are a prefix
        # of the supplied order (the newest), lessons intact.
        self.assertEqual(kept[0]["lesson"], memory[0]["lesson"])
        self.assertEqual(
            [r["node_id"] for r in kept],
            [r["node_id"] for r in memory[: len(kept)]],
        )
        for record in kept:
            key_params = record["approach"]["key_params"]
            self.assertNotIn("stderr", key_params)
            self.assertNotIn("stdout", key_params)
            self.assertEqual(key_params.get("command"), _COMMAND)


class TestNormalBriefUnchanged(unittest.TestCase):
    def test_normal_size_brief_is_byte_identical(self):
        node = _failed_node(1)
        plan = ExecutionPlan(
            plan_id="p1",
            intent=TaskIntent(goal="g"),
            nodes=[node],
            status=PlanStatus.FAILED,
        )
        memory = [_memory_record(1)]
        measurements = [_measurement("node-1")]
        brief = _brief(plan, memory, measurements, version=1)
        # No bound stamps on an under-cap brief.
        self.assertNotIn("failed_nodes_bound", brief)
        self.assertNotIn("memory_bound", brief)
        # The failed entry is exactly the pre-change entry shape:
        # raw inputs (stderr included) and full diagnostics ride.
        self.assertEqual(len(brief["failed_nodes"]), 1)
        entry = brief["failed_nodes"][0]
        self.assertEqual(entry["inputs"]["stderr"], _stderr())
        self.assertEqual(entry["inputs"]["command"], _COMMAND)
        self.assertIn(_SIGNATURE, entry["diagnostics"])
        self.assertNotIn("summarized_by_brief_bound", entry)
        self.assertNotIn("diagnostic_same_as", entry)
        # Memory rides exactly as supplied.
        self.assertEqual(brief["memory"], memory)


class TestDistinctSignaturesPrioritized(unittest.TestCase):
    def test_each_distinct_signature_keeps_full_diagnostics(self):
        # 30 nodes with signature A, then 30 with signature B: both
        # signatures must survive in full even though B's carriers
        # come after 30 repeats of A.
        nodes = [_failed_node(i, _SIGNATURE) for i in range(1, 31)]
        other = "ValueError: bulk payload failed shape validation"
        nodes += [_failed_node(i, other) for i in range(31, 61)]
        plan = ExecutionPlan(
            plan_id="p2",
            intent=TaskIntent(goal="g"),
            nodes=nodes,
            status=PlanStatus.FAILED,
        )
        brief = _brief(plan, [], [_measurement("node-1")], version=2)
        entries = brief["failed_nodes"]
        diagnostics_text = "\n".join(e.get("diagnostics") or "" for e in entries)
        self.assertIn(_SIGNATURE, diagnostics_text)
        self.assertIn(other, diagnostics_text)
        self.assertLessEqual(
            len(json.dumps(entries)), _REPLAN_FAILED_NODES_MAX_CHARS
        )



def _entry_exact_size(index: int, size: int) -> dict:
    """One failed entry whose serialized size is exactly ``size``.

    Distinct same-length diagnostics per entry, so the bound keeps
    every signature in full and no de-duplication changes a size.
    """
    entry = {
        "id": f"node-{index:03d}",
        "objective": "objective",
        "hypothesis": "hypothesis",
        "assigned_claw": "bash",
        "inputs": {},
        "measurement": {"node_id": f"node-{index:03d}", "verdict": "FAIL"},
        "error": "failed criterion: exit_code 1 != 0",
        "diagnostics": f"sig-{index:03d}-",
    }
    pad = size - _serialized_chars(entry)
    assert pad >= 0
    entry["diagnostics"] += "x" * pad
    assert _serialized_chars(entry) == size
    return entry


class TestCommaAccountingAtTheBoundary(unittest.TestCase):
    """Run76 v003 shape: the greedy total must count commas.

    Run76 v003 (diagnosis 2026-12-21): 49 failed entries bound to
    32 kept serialized at 36,007 chars -- 7 over the 36,000 cap --
    because the greedy total started at 2 and never counted the
    per-entry comma separators. This shape engineers the same
    arithmetic deterministically: 33 entries of exactly 1,090
    serialized chars fit the cap only if commas are free
    (2 + 33*1090 = 35,972 <= 36,000, but the true serialized size
    adds 32 commas -> 36,004 > 36,000).
    """

    def test_run76_shape_never_exceeds_the_cap(self):
        cap = _REPLAN_FAILED_NODES_MAX_CHARS
        entry_size = 1090
        kept_without_commas = (cap - 2) // entry_size
        self.assertEqual(kept_without_commas, 33)
        self.assertLessEqual(2 + 33 * entry_size, cap)
        self.assertGreater(2 + 33 * entry_size + 32, cap)
        entries = [_entry_exact_size(i, entry_size) for i in range(1, 50)]
        self.assertGreater(_serialized_chars(entries), cap)
        result, stamp = _bound_failed_entries(entries)
        self.assertIsNotNone(stamp)
        self.assertLessEqual(_serialized_chars(result), cap)
        self.assertEqual(
            len(result) + len(stamp["omitted_node_ids"]), len(entries)
        )
        self.assertEqual(
            stamp["full_entries"] + stamp["summarized_entries"], len(result)
        )

    def test_bound_holds_across_entry_sizes(self):
        cap = _REPLAN_FAILED_NODES_MAX_CHARS
        for entry_size in (300, 511, 1090, 2000, 4321):
            entries = [
                _entry_exact_size(i, entry_size) for i in range(1, 50)
            ]
            if _serialized_chars(entries) <= cap:
                continue
            result, stamp = _bound_failed_entries(entries)
            self.assertIsNotNone(stamp)
            self.assertLessEqual(
                _serialized_chars(result),
                cap,
                f"entry_size={entry_size}",
            )


if __name__ == "__main__":
    unittest.main()
