"""BACKLOG #159: the three cheap mechanical fixes from the #158 diagnosis.

(F1) THE DEAD LETTER -- loop.py's _replan_with_rebrief (#154c)
stamps brief["replan_failure_feedback"] and spends judge re-plan
units, but at 5d2ec08 nothing in planner.py rendered that key into
the re-plan prompt: verification run 4's rounds 2/3 attempt-1
prompts were byte-identical to round 1's and every response was a
deterministic replay. The feedback now renders through
_format_brief_for_prompt (the sole brief-rendering site, used by
replan_from_brief -- both _replan_with_rebrief call sites in the
loop call it). The test below asserts on the RENDERED prompt
captured from a mocked call_llm inside replan_from_brief -- NOT on
the brief dict handed to a mock replan fn (the test_backlog_154.py
shape that let the dead letter slip).

(F2) Cheap-class `scoped_edit` plan errors: run 4's attempts 2/4
spent both repairs on an ambiguous-search-text scoped edit while
clause-only attempts were free. Scoped-edit records raise at the
materialize stage (_materialize_plan_edits); that stage's cheap
flag now covers scoped_edit, and _collect_plan_error_records
counts the code in its cheap set too.

(F6) Cheap-class `declared_implements_no_impl_write` (#155's
code): run 1's attempts 2/4 spent both repairs on it. It now joins
the #154(b) cheap set in _collect_plan_error_records.

Accounting replay: run 4's A/B oscillation (clause_coverage /
scoped_edit) and run 1's declared shape are replayed through
_call_llm_with_repair with max_repairs=0 -- the call can only
succeed if every rejection before the valid attempt was FREE
(cheap), i.e. the repairs were preserved untouched. A mixed
rejection (a cheap code alongside a real defect) still spends a
repair: it is not a CheapRejectionError.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from freetalon.orchestrator import planner as planner_module
from freetalon.orchestrator.intake import LLMSettings
from freetalon.orchestrator.models import PlanNode

SETTINGS = LLMSettings(
    backend="mock", base_url="http://localhost:11434", model="test"
)

CLAUSES = [{"id": "C01-x", "heading": "X"}]

FEEDBACK = (
    "the previous re-plan attempt in this run failed: Planner "
    "output was rejected with 2 errors -- clause_coverage C09 "
    "C10; answer the brief again, taking that failure as feedback"
)
FEEDBACK_LINE = f"Re-plan failure feedback (system): {FEEDBACK}"

SERVER_TEXT = (
    'def a():\n    return {"error": "invalid start"}\n\n\n'
    'def b():\n    return {"error": "invalid start"}\n'
)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _scaffold(node_id, target, clauses, content="x = 1\n"):
    return PlanNode(
        id=node_id, objective=f"write {target}",
        assigned_claw="scaffold",
        inputs={"file_path": target, "content": content,
                "clauses": clauses},
        criteria=[{"type": "file_exists", "path": target}],
    )


def _bash(node_id, command, clauses):
    return PlanNode(
        id=node_id, objective="verify", assigned_claw="bash",
        inputs={"command": command, "clauses": clauses},
        criteria=[{"type": "exit_code", "equals": 0}],
    )


def _node_json(node_id, target, clauses, **inputs):
    payload_inputs = {"file_path": target, "clauses": clauses}
    payload_inputs.update(inputs)
    return {
        "id": node_id,
        "objective": f"write {target}",
        "depends_on": [],
        "assigned_claw": "scaffold",
        "inputs": payload_inputs,
        "criteria": [{"type": "file_exists", "path": target}],
    }


def _verify_json():
    return {
        "id": "verify_1",
        "objective": "run the tests",
        "depends_on": [],
        "assigned_claw": "bash",
        "inputs": {
            "command": "./.venv/bin/python -m unittest tests.test_x",
            "clauses": {"implements": [], "verifies": ["C01-x"]},
        },
        "criteria": [{"type": "exit_code", "equals": 0}],
    }


def _envelope(nodes):
    return json.dumps({"nodes": nodes, "metadata": {}})


# Run 4 attempt shapes (per the #158 diagnosis table):
# attempts 1/3/5: coverage-complete edits but only C08 declared ->
# clause_coverage for the remaining required clauses. Here the
# required set is the single frozen clause, so the shape is a
# write declaring no implements at all.
CLAUSE_ATTEMPT = _envelope([
    _node_json("step_1", "pkg/mod.py",
               {"implements": [], "verifies": []}, content="x = 1\n"),
])
# Attempts 2/4: complete coverage declaration, one scoped edit
# whose search text is ambiguous (occurs twice in pkg/server.py).
SCOPED_ATTEMPT = _envelope([
    _node_json(
        "step_1", "pkg/server.py",
        {"implements": ["C01-x"], "verifies": []},
        edits=[{"search": '"invalid start"',
                "replace": '"invalid window start"'}],
    ),
])
# The merged shape run 4 never emitted: applicable write +
# complete coverage + a verify node.
VALID_ATTEMPT = _envelope([
    _node_json("step_1", "pkg/mod.py",
               {"implements": ["C01-x"], "verifies": []},
               content="x = 1\n"),
    _verify_json(),
])
# Run 1 attempts 2/4 shape: implements declared on a test-only
# write -> declared_implements_no_impl_write.
DECLARED_ATTEMPT = _envelope([
    _node_json("step_1", "tests/test_x.py",
               {"implements": ["C01-x"], "verifies": []},
               content="import unittest\n"),
])


class TreeCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        _write(self.root / "pkg" / "__init__.py", "")
        _write(self.root / "pkg" / "server.py", SERVER_TEXT)
        _write(self.root / "tests" / "__init__.py", "")

    def _parse(self, payload, **kwargs):
        kwargs.setdefault("repo_root", self.root)
        kwargs.setdefault("clauses", CLAUSES)
        kwargs.setdefault("clause_mode", "delta")
        kwargs.setdefault("clause_required", ["C01-x"])
        return planner_module.parse_planner_response(payload, **kwargs)

    def _rejection(self, payload, **kwargs):
        with self.assertRaises(planner_module.LLMResponseError) as ctx:
            self._parse(payload, **kwargs)
        return ctx.exception


# --- (F1) the dead letter -------------------------------------------


class TestReplanFeedbackRendered159(TreeCase):
    def _brief(self, **overrides):
        brief = {
            "goal": {"objective": "Implement the fixture service."},
            "plan_id": "p1",
            "plan_version": 2,
            "failed_nodes": [],
            "measurements": [],
            "memory": [],
            "remaining_budget": {},
            "workspace": str(self.root),
        }
        brief.update(overrides)
        return brief

    def _capture_prompt(self, brief):
        node = _node_json(
            "step_1", str(self.root / "pkg" / "store_impl.py"),
            {"implements": [], "verifies": []}, content="x = 1\n")
        node["outputs"] = [str(self.root / "pkg" / "store_impl.py")]
        node["criteria"] = [{
            "type": "file_exists",
            "path": str(self.root / "pkg" / "store_impl.py"),
        }]
        calls = []

        def fake_call_llm(system_prompt, user_prompt, settings=None):
            calls.append(user_prompt)
            return json.dumps({"nodes": [node]})

        with mock.patch.object(
                planner_module, "call_llm", fake_call_llm):
            nodes = planner_module.replan_from_brief(
                brief, settings=SETTINGS, repo_root=self.root)
        self.assertEqual(len(nodes), 1)
        self.assertEqual(len(calls), 1)
        return calls[0]

    def test_round2_rendered_prompt_differs_by_exactly_the_feedback(self):
        prompt_round1 = self._capture_prompt(self._brief())
        prompt_round2 = self._capture_prompt(
            self._brief(replan_failure_feedback=FEEDBACK))
        # The dead letter, pinned: round 1 has no feedback line,
        # round 2 carries the feedback verbatim in the prompt the
        # model actually receives.
        self.assertNotIn(FEEDBACK, prompt_round1)
        self.assertIn(FEEDBACK_LINE, prompt_round2)
        # And the difference is EXACTLY that one line: removing it
        # from round 2's rendered prompt reproduces round 1's
        # rendered prompt line for line -- no other prompt content
        # changed, nothing else rode along.
        lines_round2 = prompt_round2.splitlines()
        lines_round2.remove(FEEDBACK_LINE)
        self.assertEqual(lines_round2, prompt_round1.splitlines())
        self.assertNotEqual(prompt_round1, prompt_round2)

    def test_brief_without_feedback_renders_as_before(self):
        text = planner_module._format_brief_for_prompt(self._brief())
        self.assertNotIn("Re-plan failure feedback", text)


# --- (F2) scoped_edit is cheap ---------------------------------------


class TestScopedEditCheap159(TreeCase):
    def test_ambiguous_scoped_edit_rejection_is_cheap(self):
        exc = self._rejection(SCOPED_ATTEMPT)
        self.assertIsInstance(exc, planner_module.CheapRejectionError)
        self.assertEqual(
            {r.code for r in exc.plan_errors}, {"scoped_edit"})

    def test_run4_attempt_shapes_all_cheap(self):
        # The full A/B/A/B/A sequence from run 4, classified at the
        # parse seam: every attempt's rejection is cheap-class now
        # (attempts 2/4 were repair-spending at 5d2ec08).
        for payload in (CLAUSE_ATTEMPT, SCOPED_ATTEMPT, CLAUSE_ATTEMPT,
                        SCOPED_ATTEMPT, CLAUSE_ATTEMPT):
            exc = self._rejection(payload)
            self.assertIsInstance(
                exc, planner_module.CheapRejectionError)

    def test_clause_partner_stays_cheap_at_collect(self):
        # The oscillation partner at the aggregator seam: a plan
        # whose only collected records are clause_coverage stays
        # cheap -- the new scoped/declared counting in the cheap
        # formula must not break the existing #154 classes.
        exc = self._rejection(CLAUSE_ATTEMPT)
        self.assertIsInstance(exc, planner_module.CheapRejectionError)
        self.assertEqual(
            {r.code for r in exc.plan_errors}, {"clause_coverage"})


# --- (F6) declared_implements_no_impl_write is cheap ------------------


class TestDeclaredCheap159(TreeCase):
    def _collect(self, nodes, **kwargs):
        return planner_module._collect_plan_error_records(
            nodes, self.root, clauses=CLAUSES, clause_mode="delta",
            clause_required=["C01-x"], **kwargs)

    def test_declared_only_rejection_is_cheap(self):
        nodes = [
            _scaffold("w1", "tests/test_x.py",
                      {"implements": ["C01-x"], "verifies": []},
                      content="import unittest\n"),
            _bash("v1", "./.venv/bin/python -m unittest tests.test_x",
                  {"implements": [], "verifies": ["C01-x"]}),
        ]
        records, cheap = self._collect(nodes)
        self.assertEqual(
            [r.code for r in records],
            ["declared_implements_no_impl_write"])
        self.assertTrue(cheap)

    def test_declared_attempt_parse_is_cheap(self):
        exc = self._rejection(DECLARED_ATTEMPT)
        self.assertIsInstance(exc, planner_module.CheapRejectionError)
        self.assertIn(
            "declared_implements_no_impl_write",
            {r.code for r in exc.plan_errors})

    def test_mixed_rejection_still_spends_a_repair(self):
        # Repairs preserved: a cheap code alongside a real defect
        # (here an unknown claw) is NOT a cheap rejection.
        nodes = [
            _scaffold("w1", "tests/test_x.py",
                      {"implements": ["C01-x"], "verifies": []},
                      content="import unittest\n"),
            _bash("v1", "./.venv/bin/python -m unittest tests.test_x",
                  {"implements": [], "verifies": ["C01-x"]}),
            PlanNode(
                id="b1", objective="bogus", assigned_claw="nonsense",
                inputs={"clauses": {"implements": [],
                                    "verifies": ["C01-x"]}},
                criteria=[{"type": "exit_code", "equals": 0}]),
        ]
        records, cheap = self._collect(nodes)
        codes = {r.code for r in records}
        self.assertIn("declared_implements_no_impl_write", codes)
        self.assertIn("unknown_claw", codes)
        self.assertFalse(cheap)


# --- accounting replay through the repair loop ------------------------


class TestOscillationAccounting159(TreeCase):
    def _run_sequence(self, responses):
        calls = {"n": 0}

        def fake_call_llm(system_prompt, user_prompt, settings=None):
            idx = min(calls["n"], len(responses) - 1)
            calls["n"] += 1
            return responses[idx]

        with mock.patch.object(
                planner_module, "call_llm", fake_call_llm):
            return planner_module._call_llm_with_repair(
                "system", "user prompt", SETTINGS,
                max_repairs=0, max_free_reprompts=2,
                goal_text="fixture goal",
                repo_root=self.root,
                clauses=CLAUSES, clause_mode="delta",
                clause_required=["C01-x"],
                attempt_phase="replan_skeleton",
            )

    def test_run4_ab_oscillation_repairs_preserved(self):
        # clause (free) -> scoped (free, post-#159) -> valid.
        # max_repairs=0: acceptance is only possible if neither
        # rejection spent a repair.
        nodes, _metadata = self._run_sequence(
            [CLAUSE_ATTEMPT, SCOPED_ATTEMPT, VALID_ATTEMPT])
        self.assertEqual(len(nodes), 2)

    def test_run1_declared_shape_repairs_preserved(self):
        # clause (free) -> declared (free, post-#159) -> valid.
        # (Clause first: it sets the repair scope lock's baseline
        # to pkg/mod.py, which the valid attempt writes.)
        nodes, _metadata = self._run_sequence(
            [CLAUSE_ATTEMPT, DECLARED_ATTEMPT, VALID_ATTEMPT])
        self.assertEqual(len(nodes), 2)


if __name__ == "__main__":
    unittest.main()
