"""BACKLOG #113: re-plan clause-ID drift fix (diagnosis #112).

Regression shape, reproduced from run-20261206T162514Z-5eb898:
initial planning froze BARE clause ids from a single goal-named
spec; the run then created a second goal-named file (DECISIONS.md),
and the re-plan path re-extracted specs against the current
worktree — suddenly two specs, so every clause id gained a stem
prefix and the verdict gate (judging the stamped bare list) found
no coverage for the non-probe clauses.

Fixes covered here:
A. the re-plan reuses the stamped frozen list (loop stamps it into
   the brief; planner prefers it), plus prefixed-id normalization
   as defense in depth;
B. planner validation mirrors #96 — a presence-only node cannot
   satisfy "verifies" for a probe-less clause;
C. the "no success measures declared" headline is suppressed when
   the clause gate decides the verdict.

No GPU is touched: every LLM call is mocked.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from freetalon.orchestrator import planner as planner_module
from freetalon.orchestrator.contract_clauses import (
    clause_coverage_errors,
    clause_delta_errors,
    clause_states,
    clauses_for_specs,
    normalize_clause_id_declarations,
)
from freetalon.orchestrator.intake import LLMSettings
from freetalon.orchestrator.loop import LoopRunner
from freetalon.orchestrator.memory import ExperimentStore
from freetalon.orchestrator.models import (
    ExecutionPlan,
    GoalContract,
    PlanNode,
    PlanStatus,
    TaskIntent,
)
from freetalon.orchestrator.repo_index import goal_named_specs
from freetalon.orchestrator.run_store import RunStore
from freetalon.orchestrator.state_store import ExecutionPlanStateStore
from freetalon.orchestrator.tool_registry import (
    ToolRegistry,
    register_default_claws,
)

SETTINGS = LLMSettings(
    backend="ollama", base_url="http://localhost:11434", model="test"
)

GOAL = (
    "Implement the waitlist service per freetalon/waitlist/CONTRACT.md "
    "and freetalon/waitlist/DECISIONS.md."
)

CONTRACT_TEXT = """# Waitlist contract (fixture)

The waitlist service holds queue positions.

## Alpha

Alpha behaviour is pinned here in prose only.

## Beta

Beta behaviour is pinned here in prose only.

## Gamma

Gamma behaviour is pinned here in prose only.

## Delta

Delta behaviour is pinned here in prose only.

## Epsilon

Epsilon behaviour is pinned here in prose only.

## Zeta

Zeta behaviour is pinned here in prose only.
"""

DECISIONS_TEXT = """# Decisions (fixture)

## Scope

Scope decided as recorded here.

## Naming

Naming decided as recorded here.
"""

PROBE_CLAUSE = {
    "id": "C01-alpha", "spec": "pkg/SPEC.md", "heading": "Alpha",
    "text": "## Alpha\n", "declared_files": ["pkg/mod.py"],
    "method_surface": False,
}
BARE_CLAUSES = [
    {"id": "C01-alpha", "spec": "pkg/SPEC.md", "heading": "Alpha",
     "text": "## Alpha\n", "declared_files": [], "method_surface": False},
    {"id": "C02-beta", "spec": "pkg/SPEC.md", "heading": "Beta",
     "text": "## Beta\n", "declared_files": [], "method_surface": False},
]


def _node(node_id, clauses_inputs=None, criteria=None):
    inputs = {}
    if clauses_inputs is not None:
        inputs["clauses"] = clauses_inputs
    return PlanNode(
        id=node_id, objective=f"Node {node_id}", assigned_claw="bash",
        inputs=inputs,
        criteria=criteria or [{"type": "exit_code", "equals": 0}],
    )


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


# ── Fix A, defense in depth: prefixed-id normalization ─────────────


class TestPrefixedNormalization(unittest.TestCase):
    def test_stem_prefixed_ids_normalize_to_bare_frozen_ids(self):
        nodes = [
            _node("node-1", {
                "implements": ["contract-C01-alpha"],
                "verifies": ["decisions-C02-beta"],
            })
        ]
        records = normalize_clause_id_declarations(nodes, BARE_CLAUSES)
        self.assertEqual(
            {(r["from"], r["to"]) for r in records},
            {("contract-C01-alpha", "C01-alpha"),
             ("decisions-C02-beta", "C02-beta")},
        )
        impl, ver, err = nodes[0].inputs["clauses"], None, None
        self.assertEqual(impl["implements"], ["C01-alpha"])
        self.assertEqual(impl["verifies"], ["C02-beta"])

    def test_unknown_prefixed_id_is_left_alone(self):
        nodes = [_node("node-1", {"implements": ["contract-C99-nope"]})]
        records = normalize_clause_id_declarations(nodes, BARE_CLAUSES)
        self.assertEqual(records, [])
        self.assertEqual(
            nodes[0].inputs["clauses"]["implements"], ["contract-C99-nope"]
        )


# ── Fix B: presence-only verifier alignment ────────────────────────


class TestPresenceOnlyAlignment(unittest.TestCase):
    def test_presence_only_verifier_rejected_for_probe_less_clause(self):
        nodes = [
            _node("node-1", {"implements": ["C01-alpha", "C02-beta"]}),
            _node(
                "node-2",
                {"verifies": ["C01-alpha", "C02-beta"]},
                criteria=[{"type": "file_exists", "path": "pkg/mod.py"}],
            ),
        ]
        errors = clause_coverage_errors(nodes, BARE_CLAUSES)
        presence = [e for e in errors if "presence-only" in e]
        self.assertEqual(len(presence), 2)
        self.assertTrue(any("runs the tests" in e for e in presence))

    def test_presence_only_verifier_accepted_for_probe_clause(self):
        nodes = [
            _node("node-1", {"implements": ["C01-alpha"]}),
            _node(
                "node-2",
                {"verifies": ["C01-alpha"]},
                criteria=[{"type": "file_exists", "path": "pkg/mod.py"}],
            ),
        ]
        self.assertEqual(clause_coverage_errors(nodes, [PROBE_CLAUSE]), [])

    def test_presence_only_verifier_rejected_in_delta_rule(self):
        nodes = [
            _node("node-1", {"implements": ["C01-alpha"], "verifies": []}),
            _node(
                "node-2",
                {"implements": [], "verifies": ["C01-alpha"]},
                criteria=[{"type": "file_matches", "path": "pkg/mod.py"}],
            ),
        ]
        errors = clause_delta_errors(nodes, BARE_CLAUSES[:1], ["C01-alpha"])
        self.assertTrue(any("presence-only" in e for e in errors))


# ── Fix A, primary: the #112 drift regression, end to end ──────────


class TestReplanDriftRegression(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        _write(self.root / "freetalon" / "__init__.py", "")
        _write(
            self.root / "freetalon" / "waitlist" / "CONTRACT.md",
            CONTRACT_TEXT,
        )
        # Initial planning: DECISIONS.md does not exist yet, so the
        # goal names exactly one spec and the frozen ids are BARE.
        specs = goal_named_specs(GOAL, self.root)
        self.assertEqual(len(specs), 1)
        self.clauses = clauses_for_specs(specs)
        self.assertEqual(len(self.clauses), 6)
        self.assertTrue(
            all(c["id"].startswith("C0") for c in self.clauses)
        )
        self.assertTrue(
            all(not c["declared_files"] and not c["method_surface"]
                for c in self.clauses)
        )
        # The non-probe clauses the #112 run left unverified.
        self.required = [
            c["id"] for c in self.clauses
            if not c["id"].startswith("C05-")
        ]
        self.assertEqual(len(self.required), 5)

    def tearDown(self):
        self._tmp.cleanup()

    def test_replan_judges_the_same_bare_ids_after_decisions_appears(self):
        # The run creates the second goal-named file: re-extraction
        # NOW drifts (the #112 mechanism, asserted so the fixture
        # cannot silently stop reproducing it).
        _write(
            self.root / "freetalon" / "waitlist" / "DECISIONS.md",
            DECISIONS_TEXT,
        )
        drifted = clauses_for_specs(goal_named_specs(GOAL, self.root))
        self.assertTrue(
            any(c["id"].startswith("contract-C01") for c in drifted)
        )

        brief = {
            "goal": {"objective": GOAL},
            "failed_nodes": [],
            "measurements": [],
            "memory": [],
            "remaining_budget": {"replans": 2},
            "workspace": str(self.root / "ws"),
            "uncovered_clauses": [
                {"id": cid, "heading": cid, "reasons": ["unverified"]}
                for cid in self.required
            ],
            # The loop's Fix A stamp: the accepted plan's frozen list.
            "contract_clauses": self.clauses,
        }
        mod_path = str(self.root / "freetalon" / "waitlist" / "mod.py")
        delta = [
            {
                "id": "step-1", "objective": "Write the module",
                "depends_on": [], "assigned_claw": "scaffold",
                "inputs": {
                    "file_path": mod_path,
                    "content": '"""Fixture module."""\n\nVALUE = 1\n',
                    "clauses": {"implements": self.required, "verifies": []},
                },
                "outputs": [mod_path],
                "acceptance": ["The module exists."],
                "criteria": [{"type": "file_exists", "path": mod_path}],
                "error": None,
            },
            {
                "id": "step-2", "objective": "Run the tests",
                "depends_on": ["step-1"], "assigned_claw": "bash",
                "inputs": {
                    "command": f"python3 -c \"import pathlib; "
                               f"assert pathlib.Path(r'{mod_path}').exists()\"",
                    "clauses": {"implements": [], "verifies": self.required},
                },
                "outputs": [],
                "acceptance": ["The tests pass."],
                "criteria": [{"type": "exit_code", "equals": 0}],
                "error": None,
            },
        ]
        calls = []

        def fake_call_llm(system_prompt, user_prompt, settings=None):
            calls.append((system_prompt, user_prompt))
            return json.dumps({"nodes": delta})

        with mock.patch.object(planner_module, "call_llm", fake_call_llm):
            nodes = planner_module.replan_from_brief(
                brief, settings=SETTINGS, repo_root=self.root
            )
        self.assertEqual(len(nodes), 2)
        prompt = calls[0][1]
        for cid in self.required:
            self.assertIn(cid, prompt)
        self.assertNotIn("contract-C01", prompt)
        self.assertNotIn("decisions-C01", prompt)
        coverage = brief["replan_clause_coverage"]
        self.assertEqual(coverage["required"], self.required)
        self.assertEqual(coverage["verifies"], self.required)

        # Verdict side: the SAME bare ids, judged against executed
        # nodes carrying bare declarations, verify.
        for node in nodes:
            node.status = PlanStatus.COMPLETED
            node.measurement = {"verdict": "PASS"}
        states = clause_states(self.clauses, nodes, [])
        for cid in self.required:
            self.assertEqual(states[cid]["state"], "verified", cid)


# ── Fix C: headline suppression when the clause gate decides ───────


class _AuditCapture:
    def __init__(self):
        self.events = []

    def log(self, event, **fields):
        self.events.append((event, fields))


class TestHeadlineSuppression(unittest.TestCase):
    def test_clause_detail_does_not_lead_with_no_measures_phrase(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = ExecutionPlanStateStore(db_path=Path(tmp) / "state.db")
            registry = ToolRegistry(strict=True)
            register_default_claws(registry)
            runner = LoopRunner(
                store, registry,
                run_store=RunStore(Path(tmp) / "runs"),
                memory_store=ExperimentStore(Path(tmp) / "memory.db"),
                audit_logger=_AuditCapture(),
            )
            node = _node(
                "node-1",
                {"implements": ["C01-alpha"], "verifies": ["C01-alpha"]},
            )
            node.status = PlanStatus.COMPLETED
            node.measurement = {"verdict": "PASS"}
            plan = ExecutionPlan(
                plan_id="plan-113",
                intent=TaskIntent(goal="fixture goal"),
                nodes=[node],
                status=PlanStatus.COMPLETED,
                metadata={"contract_clauses": BARE_CLAUSES[:1]},
            )
            verdict, detail = runner._evaluate_goal(
                GoalContract(objective="fixture goal"), plan, [], 1.0, None
            )
            self.assertEqual(verdict, "PASS")
            self.assertNotIn("no success measures declared", detail)
            self.assertIn("contract clauses: 1/1", detail)


if __name__ == "__main__":
    unittest.main()
