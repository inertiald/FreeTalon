"""QUEUE #175: criterion-false-failure strand (diagnosis #173).

Fix 1 -- Judge.validate_delta_plan adjudicates in-run repeats by
substance (assess_approach_repeat over the brief's own failures):
a changed-content rewrite of the same file is a new approach; a
substantively identical payload still vetoes.

Fix 2 -- scoped_edit_repair mints a repair note for a
criterion-only failure of a write node: the failed criteria are
the diagnostics, the failed node itself is the target.

Fix 3 (criterion satisfiability at fill time) was NOT taken: it
rewrites planner-declared criteria, a wider surface than this
strand needs; Fixes 1+2 make the failure survivable. See the
#175 report.

Test 5 replays the preserved 8280b92 runs 1 and 6 offline (no
GPU): the re-plan delta's server.py payload is reconstructed from
the run's own accepted replan_content_fill response (scoped edits
applied to the v1 content with the planner's own materializer
inputs) and re-adjudicated against the preserved brief.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from freetalon.orchestrator import planner as planner_module
from freetalon.orchestrator.intake import LLMSettings
from freetalon.orchestrator.judge import Judge
from freetalon.orchestrator.models import (
    ExecutionPlan,
    PlanNode,
    PlanStatus,
    RunBudget,
    TaskIntent,
)

SETTINGS = LLMSettings(
    backend="ollama", base_url="http://localhost:11434", model="test"
)

SERVER_V1 = (
    "class Handler:\n"
    "    def do_POST(self):\n"
    "        parts = [p for p in self.path.split('/') if p]\n"
    "        if parts == [\"notes\", \"bulk\"]:\n"
    "            return self._bulk()\n"
)
# Same route, materially different substance: an added literal
# route table the criterion's pattern can match.
SERVER_V2 = (
    "ROUTES = [\"notes/bulk\"]\n"
    "\n"
    "\n"
    "class Handler:\n"
    "    def do_POST(self):\n"
    "        parts = [p for p in self.path.split('/') if p]\n"
    "        if parts == [\"notes\", \"bulk\"]:\n"
    "            return self._bulk()\n"
    "        return self._not_found()\n"
)

MEASUREMENT = {
    "verdict": "FAIL",
    "results": [
        {
            "criterion": {"type": "file_exists", "path": "pkg/server.py"},
            "detail": "pkg/server.py exists",
            "measured": True,
            "passed": True,
        },
        {
            "criterion": {
                "type": "file_matches",
                "path": "pkg/server.py",
                "pattern": "notes/bulk",
            },
            "detail": "pattern 'notes/bulk' not found in pkg/server.py",
            "measured": True,
            "passed": False,
        },
    ],
}


def _failed_node(content=SERVER_V1):
    return PlanNode(
        id="node-3",
        objective="Write the notes server",
        hypothesis="the server routes",
        assigned_claw="scaffold",
        inputs={"file_path": "pkg/server.py", "content": content},
        status=PlanStatus.FAILED,
        measurement=dict(MEASUREMENT),
        criteria=[
            {"type": "file_exists", "path": "pkg/server.py"},
            {
                "type": "file_matches",
                "path": "pkg/server.py",
                "pattern": "notes/bulk",
            },
        ],
    )


def _brief():
    return {
        "failed_nodes": [
            {
                "id": "node-3",
                "objective": "Write the notes server",
                "hypothesis": "the server routes",
                "assigned_claw": "scaffold",
                "inputs": {
                    "file_path": "pkg/server.py",
                    "content": SERVER_V1,
                },
                "measurement": dict(MEASUREMENT),
                "error": "criterion failed",
            }
        ]
    }


def _delta(content, node_id="node-3"):
    return PlanNode(
        id=node_id,
        objective="Write the notes server",
        assigned_claw="scaffold",
        inputs={"file_path": "pkg/server.py", "content": content},
    )


def _judge():
    return Judge(RunBudget())


class TestInRunSubstanceCheck(unittest.TestCase):
    def test_delta_rewrite_with_changed_content_is_not_a_repeat(self):
        judge = _judge()
        result = judge.validate_delta_plan(_brief(), [_delta(SERVER_V2)])
        self.assertIsNone(result)
        self.assertTrue(judge.repeat_warnings)

    def test_delta_identical_payload_rewrite_still_rejected(self):
        judge = _judge()
        result = judge.validate_delta_plan(_brief(), [_delta(SERVER_V1)])
        self.assertIsNotNone(result)
        self.assertIn("repeats failed approach", result)


def _block(search: str, replace: str) -> str:
    return (
        "<<<<<<< SEARCH\n"
        f"{search}\n"
        "=======\n"
        f"{replace}\n"
        ">>>>>>> REPLACE\n"
    )


class TestCriterionRepairNote(unittest.TestCase):
    def test_criterion_only_write_node_failure_mints_repair_note(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            server = root / "pkg" / "server.py"
            server.parent.mkdir(parents=True)
            server.write_text(SERVER_V1, encoding="utf-8")
            plan = ExecutionPlan(
                plan_id="plan-175",
                intent=TaskIntent(
                    goal="notes server",
                    constraints={"workspace": str(root)},
                ),
                nodes=[_failed_node()],
                metadata={"repo_root": str(root)},
            )
            brief = {
                "goal": {"objective": "notes server"},
                "plan_id": "plan-175",
                "plan_version": 1,
                "failing_tests": [],
                "produced_files": ["pkg/server.py"],
                "failed_nodes": _brief()["failed_nodes"],
                "measurements": [],
                "remaining_budget": {"replans": 2},
            }
            declines: list[dict] = []
            response = _block(
                '        if parts == ["notes", "bulk"]:',
                '        if parts == ["notes", "bulk"]:  # notes/bulk',
            )
            with mock.patch.object(
                planner_module, "call_llm", return_value=response
            ):
                result = planner_module.try_scoped_edit_repair(
                    plan, brief, SETTINGS, declines
                )
            self.assertIsNotNone(result, declines)
            self.assertEqual(declines, [])
            by_id = {node.id: node for node in result}
            repaired = by_id["node-3"]
            self.assertIn("scoped-edit repair", repaired.differs_by or "")
            self.assertIn("notes/bulk", repaired.inputs["content"])
            # And the minted note carries the delta past the gate.
            judge = _judge()
            self.assertIsNone(
                judge.validate_delta_plan(_brief(), list(result))
            )


class TestSegmentedRouteCriterion(unittest.TestCase):
    def test_segmented_route_shape_is_the_fixture(self):
        # Fix 3 not taken (see module docstring): this pins the
        # fixture shape itself -- the segmented route carries no
        # literal 'notes/bulk', which is why the criterion false-
        # failed; Fixes 1+2 above are what make it survivable.
        self.assertNotIn("notes/bulk", SERVER_V1)
        self.assertIn('parts == ["notes", "bulk"]', SERVER_V1)


RUNS_ROOT = Path(
    os.environ.get(
        "FREETALON_RUNS_ROOT", "/home/seeker/freetalon-workspace/runs"
    )
)
PRESERVED = {
    "run-20261214T193712Z-084ca3": "node-2",
    "run-20261214T203133Z-629a06": "node-3",
}


def _replay_delta_content(run_dir: Path, fill_node_id: str) -> str | None:
    plan = json.loads((run_dir / "plan-v001.json").read_text())
    v1 = {
        node["id"]: (node.get("inputs") or {}).get("content")
        for node in plan["nodes"]
    }
    base = v1["node-3"]
    response = None
    for line in (run_dir / "planner_attempts.jsonl").read_text().splitlines():
        attempt = json.loads(line)
        if (
            attempt.get("phase") == "replan_content_fill"
            and attempt.get("node_id") == fill_node_id
            and attempt.get("outcome") == "accepted"
        ):
            response = attempt.get("response_text") or ""
    if response is None:
        return None
    edits = json.loads(response).get("edits") or []
    content = base
    for edit in edits:
        search = edit.get("search")
        replace = edit.get("replace")
        if isinstance(search, str) and isinstance(replace, str):
            if content.count(search) != 1:
                return None
            content = content.replace(search, replace)
        elif edit.get("anchor"):
            return None
    return content


@unittest.skipUnless(
    all((RUNS_ROOT / name).is_dir() for name in PRESERVED),
    "preserved 8280b92 runs not present on this host",
)
class TestOfflineReplay8280b92(unittest.TestCase):
    def test_offline_replay_8280b92_runs_1_and_6(self):
        for run_name, fill_node_id in PRESERVED.items():
            with self.subTest(run=run_name):
                run_dir = RUNS_ROOT / run_name
                brief = json.loads(
                    (run_dir / "replan-brief-v001.json").read_text()
                )
                delta_content = _replay_delta_content(run_dir, fill_node_id)
                self.assertIsNotNone(delta_content)
                failed = brief["failed_nodes"][0]
                target = (failed.get("inputs") or {}).get("file_path")
                delta = PlanNode(
                    id=fill_node_id,
                    objective=failed["objective"],
                    assigned_claw=failed.get("assigned_claw", ""),
                    inputs={
                        "file_path": target,
                        "content": delta_content,
                    },
                )
                judge = _judge()
                result = judge.validate_delta_plan(brief, [delta])
                self.assertIsNone(result)


if __name__ == "__main__":
    unittest.main()
