"""BACKLOG #143 Bundle 2 (diagnosis #142, item C): system-side
verify-node classification for the re-plan clause split, plus
re-plan brief preservation.

Task C run 2 at ba672f1 (diagnosis #142 section 2): nodes 1-7
PASSed — including node-2, which implemented the store clauses
C01-C07 — and node-8, the combined test run verifying every
clause, FAILed. The #135 collateral split never reclassified
C01-C07: the brief entries arrived in a form its string/field
matching does not recognise (a shared full-suite verifier is
out-of-scope evidence in clause_states, so the entries carry
reasons ["verification node has not passed"] and verify_nodes []).
The planner's honest verifies-only declaration was rejected
("not implemented by any node"), and its honest implements
declaration (a store.py node) was rejected as scope_widening.

Bundle 2 fixes the split at its input: the judge stamps
clause_system_facts — computed from the failed plan version's own
clause declarations and node outcomes — and the split classifies
a clause verify-only when its implementation node(s) PASSed, no
probe failed it, and its failed verifier is shared with another
required clause, regardless of reasons spelling. The loop also
preserves the re-plan brief into the run dir.
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from freetalon.orchestrator import planner as planner_module
from freetalon.orchestrator.contract_clauses import (
    clause_system_facts,
    uncovered_clauses,
)
from freetalon.orchestrator.judge import Judge
from freetalon.orchestrator.models import (
    ExecutionPlan,
    GoalContract,
    PlanNode,
    PlanStatus,
    RunBudget,
    TaskIntent,
)
from freetalon.orchestrator.run_store import RunStore

GOAL = "Implement the logstream service described by SPEC.md."
STORE = [f"C0{i}-store" for i in range(1, 8)]
SERVER = ["C08-http", "C09-construction", "C10-config"]
ALL = STORE + SERVER
CLAUSES = [
    {"id": cid, "spec": "pkg/SPEC.md", "heading": cid, "text": f"## {cid}\n",
     "declared_files": [], "method_surface": False}
    for cid in ALL
]


def _node(node_id, clauses_inputs, status, verdict=None, command=None):
    inputs: dict = {"clauses": clauses_inputs}
    if command is not None:
        inputs["command"] = command
    node = PlanNode(
        id=node_id, objective=f"Node {node_id}", assigned_claw="bash",
        inputs=inputs, criteria=[{"type": "exit_code", "equals": 0}],
    )
    node.status = status
    if verdict is not None:
        node.measurement = {"verdict": verdict}
    return node


def _run2_nodes(store_status=PlanStatus.COMPLETED):
    """The #142 run-2 shape: implementation PASSed, one shared
    verifier (a full-suite test run) FAILed."""
    return [
        _node("node-2", {"implements": STORE, "verifies": []},
              store_status, verdict="PASS" if store_status == PlanStatus.COMPLETED else "FAIL"),
        _node("node-5", {"implements": SERVER, "verifies": []},
              PlanStatus.COMPLETED, verdict="PASS"),
        _node("node-8", {"implements": [], "verifies": ALL},
              PlanStatus.FAILED, verdict="FAIL",
              command="python -m unittest discover -s tests"),
    ]


def _run2_brief(with_facts=True, probes=()):
    nodes = _run2_nodes()
    brief = {
        "uncovered_clauses": uncovered_clauses(CLAUSES, nodes, list(probes)),
        "contract_probe_failures": list(probes),
    }
    if with_facts:
        brief["clause_system_facts"] = clause_system_facts(
            CLAUSES, nodes, list(probes)
        )
    return brief


class TestRun2ShapeReproduction(unittest.TestCase):
    def test_brief_entries_arrive_in_the_unrecognised_form(self):
        # The pre-fix input shape: clause_states treats the failed
        # full-suite verifier as out-of-scope, so the entries carry
        # neither the exact collateral reason nor verify nodes.
        brief = _run2_brief(with_facts=False)
        entries = {e["id"]: e for e in brief["uncovered_clauses"]}
        self.assertEqual(sorted(entries), sorted(ALL))
        for cid in ALL:
            self.assertEqual(entries[cid]["verify_nodes"], [], entries[cid])
            self.assertEqual(
                entries[cid]["reasons"],
                ["verification node has not passed"],
                entries[cid],
            )

    def test_without_facts_the_honest_declaration_is_rejected(self):
        # Legacy behaviour, kept as the regression baseline: with
        # only brief-entry fields to trust, C01-C07 stay
        # must-implement — the run-2 rejection.
        brief = _run2_brief(with_facts=False)
        must, verify_only = planner_module._replan_required_clause_split(
            brief, CLAUSES
        )
        self.assertEqual(must, ALL)
        self.assertEqual(verify_only, [])

    def test_with_facts_store_clauses_are_verify_only(self):
        brief = _run2_brief()
        must, verify_only = planner_module._replan_required_clause_split(
            brief, CLAUSES
        )
        for cid in STORE:
            self.assertIn(cid, verify_only)
        self.assertEqual(must, [])
        self.assertEqual(verify_only, ALL)

    def test_reasons_spelling_is_irrelevant_with_facts(self):
        brief = _run2_brief()
        for entry in brief["uncovered_clauses"]:
            entry["reasons"] = ["some unrecognised spelling"]
            entry["verify_nodes"] = []
        must, verify_only = planner_module._replan_required_clause_split(
            brief, CLAUSES
        )
        self.assertEqual(must, [])
        self.assertEqual(verify_only, ALL)


class TestSystemFactsGuards(unittest.TestCase):
    def test_failed_implementation_stays_must_implement(self):
        nodes = _run2_nodes(store_status=PlanStatus.FAILED)
        brief = {
            "uncovered_clauses": uncovered_clauses(CLAUSES, nodes, []),
            "contract_probe_failures": [],
            "clause_system_facts": clause_system_facts(CLAUSES, nodes, []),
        }
        must, verify_only = planner_module._replan_required_clause_split(
            brief, CLAUSES
        )
        self.assertEqual(must, STORE)
        self.assertEqual(verify_only, SERVER)

    def test_probe_failed_clause_stays_must_implement(self):
        probes = [{"clause_id": "C03-store", "probe": "p", "ok": False,
                   "detail": "x"}]
        brief = _run2_brief(probes=probes)
        must, verify_only = planner_module._replan_required_clause_split(
            brief, CLAUSES
        )
        self.assertIn("C03-store", must)
        self.assertNotIn("C03-store", verify_only)
        for cid in STORE:
            if cid != "C03-store":
                self.assertIn(cid, verify_only)

    def test_solo_failed_verifier_stays_must_implement(self):
        clauses = [CLAUSES[0]]
        nodes = [
            _node("node-2", {"implements": ["C01-store"], "verifies": []},
                  PlanStatus.COMPLETED, verdict="PASS"),
            _node("node-7", {"implements": [], "verifies": ["C01-store"]},
                  PlanStatus.FAILED, verdict="FAIL"),
        ]
        brief = {
            "uncovered_clauses": uncovered_clauses(clauses, nodes, []),
            "contract_probe_failures": [],
            "clause_system_facts": clause_system_facts(clauses, nodes, []),
        }
        must, verify_only = planner_module._replan_required_clause_split(
            brief, clauses
        )
        self.assertEqual(must, ["C01-store"])
        self.assertEqual(verify_only, [])


class TestJudgeStampsFacts(unittest.TestCase):
    def test_brief_carries_system_facts_from_the_plan(self):
        judge = Judge(RunBudget(max_replans=3))
        contract = GoalContract(objective=GOAL)
        plan = ExecutionPlan(
            plan_id="plan-run2",
            intent=TaskIntent(goal=GOAL),
            nodes=_run2_nodes(),
            metadata={"contract_clauses": CLAUSES},
        )
        brief = judge.build_replan_brief(contract, plan, [], [], plan_version=1)
        facts = brief["clause_system_facts"]
        self.assertEqual(facts["C01-store"]["implement_nodes"], ["node-2"])
        self.assertEqual(facts["C01-store"]["verify_nodes"], ["node-8"])
        self.assertEqual(facts["C01-store"]["failed_verify_nodes"], ["node-8"])
        self.assertTrue(facts["C01-store"]["implement_passed"])
        self.assertFalse(facts["C01-store"]["probe_failed"])
        must, verify_only = planner_module._replan_required_clause_split(
            brief, CLAUSES
        )
        self.assertEqual(must, [])
        self.assertEqual(verify_only, ALL)


class TestBriefPreservation(unittest.TestCase):
    def test_write_replan_brief_round_trips(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = RunStore(Path(tmp) / "runs")
            store.create_run("run-test", {"objective": GOAL})
            brief = _run2_brief()
            path = store.write_replan_brief("run-test", 2, brief)
            self.assertEqual(path.name, "replan-brief-v002.json")
            loaded = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(
                [e["id"] for e in loaded["uncovered_clauses"]], ALL
            )
            self.assertEqual(
                loaded["clause_system_facts"]["C01-store"]["failed_verify_nodes"],
                ["node-8"],
            )


if __name__ == "__main__":
    unittest.main()
