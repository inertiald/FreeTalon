"""Two-pass planner emission (2026-12-15).

Product test 3 at f53182d: the strict envelope eliminated the
empty-claw / missing-criteria / missing-clause classes, and the
residual rejections were claw-conditional `inputs` fields and
criterion payloads emitted hollow (bash command empty ×17,
scaffold target missing ×18, content_intent absent ×18,
file_exists path empty ×18) — requirements JSON Schema can only
express via if/then, which Ollama's schema→GBNF conversion does
not reliably support. Pass 2 completes exactly those fields:
after pass 1 emits a node, code knows its claw, so a short call
per deficient node carries a claw-specific schema in which the
required fields are simply `required`.

These tests pin: the deficiency mirrors (they must track the
validators), the fill-value gate (a fill can never introduce a
new defect of the class it completes), the merge (assembled plan
accepted, fills present, metadata stamped), the degradation
contract (a failed or unusable pass-2 call leaves the emission
byte-identical), and the pass-1/pass-2 persistence records.
"""

from __future__ import annotations

import json
import unittest
from unittest.mock import patch

from freetalon.orchestrator import planner as planner_module
from freetalon.orchestrator.contract_clauses import clause_coverage_errors
from freetalon.orchestrator.intake import LLMSettings
from freetalon.orchestrator.models import PlanNode


def _settings(**overrides) -> LLMSettings:
    base = {
        "backend": "ollama",
        "base_url": "http://localhost:11434",
        "model": "test",
    }
    base.update(overrides)
    return LLMSettings(**base)


class TestDeficiencyMirrors(unittest.TestCase):
    def test_bash_command_missing(self) -> None:
        missing = planner_module._node_inputs_missing
        self.assertEqual(
            missing(
                {"assigned_claw": "bash", "inputs": {}},
                skeleton_phase=False,
            ),
            ["command"],
        )
        self.assertEqual(
            missing(
                {"assigned_claw": "bash", "inputs": {"command": "ls"}},
                skeleton_phase=False,
            ),
            [],
        )
        # The cmd alias satisfies the validator the same way.
        self.assertEqual(
            missing(
                {"assigned_claw": "shell_exec", "inputs": {"cmd": "ls"}},
                skeleton_phase=False,
            ),
            [],
        )

    def test_scaffold_target_and_intent(self) -> None:
        missing = planner_module._node_inputs_missing
        node = {"assigned_claw": "scaffold", "inputs": {}}
        self.assertEqual(
            missing(node, skeleton_phase=True),
            ["file_path", "content_intent"],
        )
        # Off the skeleton phase the intent rule does not fire —
        # the basic rule is a skeleton-phase rule.
        self.assertEqual(missing(node, skeleton_phase=False), ["file_path"])
        # inputs.outputs names a target, exactly as the validator reads it.
        self.assertEqual(
            missing(
                {
                    "assigned_claw": "file_writer",
                    "inputs": {"outputs": ["x.py"], "content_intent": "create"},
                },
                skeleton_phase=True,
            ),
            [],
        )
        # A node carrying content needs no intent declaration.
        self.assertEqual(
            missing(
                {
                    "assigned_claw": "scaffold",
                    "inputs": {"file_path": "x.py", "content": "..."},
                },
                skeleton_phase=True,
            ),
            [],
        )

    def test_criterion_payloads(self) -> None:
        missing = planner_module._criterion_payload_missing
        self.assertEqual(missing({"type": "file_exists", "path": ""}), ["path"])
        self.assertEqual(missing({"type": "file_exists", "path": "a.py"}), [])
        self.assertEqual(
            missing({"type": "file_matches", "path": "a.py"}), ["pattern"]
        )
        self.assertEqual(
            missing({"type": "file_matches", "path": "", "pattern": "x"}),
            ["path"],
        )
        self.assertEqual(
            missing({"type": "metric", "name": "", "op": "~~", "value": "3"}),
            ["name", "op", "value"],
        )
        self.assertEqual(
            missing({"type": "metric", "name": "n", "op": ">=", "value": 3}),
            [],
        )
        self.assertEqual(missing({"type": "tests_pass", "suite": ""}), ["suite"])
        self.assertEqual(missing({"type": "custom_check"}), ["name"])
        # A bare exit_code criterion is valid; an empty-string
        # command is the defect.
        self.assertEqual(missing({"type": "exit_code"}), [])
        self.assertEqual(missing({"type": "exit_code", "command": ""}), ["command"])
        # Unknown / typeless criteria are the envelope's business,
        # not pass 2's.
        self.assertEqual(missing({"type": "nope", "path": ""}), [])
        self.assertEqual(missing({"path": ""}), [])
        self.assertEqual(missing("not a dict"), [])

    def test_fill_value_gate(self) -> None:
        ok = planner_module._two_pass_field_value_ok
        self.assertTrue(ok("command", "ls -la"))
        self.assertFalse(ok("command", "   "))
        self.assertFalse(ok("command", 42))
        self.assertTrue(ok("content_intent", "create"))
        self.assertFalse(ok("content_intent", "rewrite"))
        self.assertTrue(ok("op", ">="))
        self.assertFalse(ok("op", "equals"))
        self.assertTrue(ok("value", 3.5))
        self.assertFalse(ok("value", True))
        self.assertFalse(ok("value", "3"))
        self.assertTrue(ok("pattern", "a.*b"))
        self.assertFalse(ok("pattern", "(["))
        self.assertTrue(ok("json_keys", ["a", "b"]))
        self.assertFalse(ok("json_keys", []))
        self.assertFalse(ok("json_keys", ["a", ""]))


PASS1 = json.dumps(
    {
        "nodes": [
            {
                "id": "step_1",
                "objective": "Write the notes module",
                "assigned_claw": "scaffold",
                "inputs": {},
                "outputs": ["notes.py"],
                "criteria": [{"type": "file_exists", "path": ""}],
            },
            {
                "id": "step_2",
                "objective": "Run the notes tests",
                "assigned_claw": "bash",
                "inputs": {},
                "depends_on": ["step_1"],
                "criteria": [{"type": "exit_code"}],
            },
        ]
    }
)


def _fill_router(system, user, settings=None):
    schema = settings.format_schema or {}
    if "nodes" in (schema.get("properties") or {}):
        return PASS1
    required = schema.get("required") or []
    if "file_path" in required:
        return json.dumps({"file_path": "notes.py"})
    if "command" in required:
        return json.dumps(
            {"command": "./.venv/bin/python -m unittest tests.test_notes"}
        )
    if "path" in required:
        return json.dumps({"type": "file_exists", "path": "notes.py"})
    return "{}"


class TestTwoPassComplete(unittest.TestCase):
    def test_merge_and_records(self) -> None:
        records: list[dict] = []
        with patch.object(
            planner_module, "call_llm", side_effect=_fill_router
        ), patch.object(
            planner_module,
            "_record_planner_attempt",
            side_effect=lambda **kw: records.append(kw),
        ):
            text, stats = planner_module._two_pass_complete(
                PASS1,
                settings=_settings(),
                goal_text="Add notes",
                skeleton_phase=False,
                phase="plan",
                attempt=1,
            )
        self.assertEqual(
            stats, {"calls": 3, "fields_filled": 3, "nodes_completed": 2}
        )
        payload = json.loads(text)
        self.assertEqual(
            payload["nodes"][0]["inputs"]["file_path"], "notes.py"
        )
        self.assertEqual(
            payload["nodes"][0]["criteria"][0]["path"], "notes.py"
        )
        self.assertIn("command", payload["nodes"][1]["inputs"])
        phases = [r["phase"] for r in records]
        self.assertEqual(phases[0], "plan/pass1")
        self.assertEqual(phases.count("plan/pass2"), 3)
        # The pass-1 record carries the RAW emission, before fills.
        self.assertEqual(records[0]["response_text"], PASS1)

    def test_unusable_fill_leaves_emission_byte_identical(self) -> None:
        def garbage(system, user, settings=None):
            return "no json here"

        with patch.object(
            planner_module, "call_llm", side_effect=garbage
        ), patch.object(planner_module, "_record_planner_attempt", lambda **kw: None):
            text, stats = planner_module._two_pass_complete(
                PASS1,
                settings=_settings(),
                goal_text=None,
                skeleton_phase=False,
                phase="plan",
                attempt=1,
            )
        self.assertEqual(text, PASS1)
        self.assertEqual(stats["fields_filled"], 0)
        self.assertEqual(stats["calls"], 3)

    def test_complete_plan_makes_no_calls(self) -> None:
        complete = json.dumps(
            {
                "nodes": [
                    {
                        "id": "step_1",
                        "objective": "List files",
                        "assigned_claw": "bash",
                        "inputs": {"command": "ls"},
                        "criteria": [{"type": "exit_code"}],
                    }
                ]
            }
        )
        calls: list = []
        with patch.object(
            planner_module,
            "call_llm",
            side_effect=lambda *a, **kw: calls.append(1) or "{}",
        ), patch.object(planner_module, "_record_planner_attempt", lambda **kw: None):
            text, stats = planner_module._two_pass_complete(
                complete,
                settings=_settings(),
                goal_text=None,
                skeleton_phase=False,
                phase="plan",
                attempt=1,
            )
        self.assertEqual(calls, [])
        self.assertEqual(text, complete)
        self.assertEqual(stats["calls"], 0)


class TestPassRecordBuffering(unittest.TestCase):
    def test_subphase_records_buffer_under_the_initial_phase(self) -> None:
        # The driver flow plans before any sink is installed; the
        # initial phases' records wait in the pending buffer for
        # the run's sink. A pass record belongs to its phase, so
        # "plan_skeleton/pass1" must buffer exactly like
        # "plan_skeleton" — otherwise the emissions this build
        # exists to persist never reach planner_attempts.jsonl.
        planner_module._PENDING_ATTEMPTS.clear()
        try:
            planner_module._record_planner_attempt(
                phase="plan_skeleton/pass1",
                attempt=1,
                outcome="pass1",
                response_text="{}",
            )
            planner_module._record_planner_attempt(
                phase="replan_skeleton/pass2",
                attempt=1,
                outcome="pass2",
                response_text="{}",
            )
            phases = [
                record["phase"]
                for record in planner_module._PENDING_ATTEMPTS
            ]
            self.assertEqual(phases, ["plan_skeleton/pass1"])
        finally:
            planner_module._PENDING_ATTEMPTS.clear()


class TestRepairLoopIntegration(unittest.TestCase):
    def test_deficient_emission_accepted_after_pass2(self) -> None:
        with patch.object(
            planner_module, "call_llm", side_effect=_fill_router
        ):
            nodes, metadata = planner_module._call_llm_with_repair(
                "sys", "user", _settings(), goal_text=None, repo_root=None
            )
        by_id = {node.id: node for node in nodes}
        self.assertEqual(
            by_id["node-1"].inputs.get("file_path"), "notes.py"
        )
        self.assertEqual(
            by_id["node-1"].criteria[0].get("path"), "notes.py"
        )
        self.assertTrue(by_id["node-2"].inputs.get("command"))
        self.assertEqual(
            metadata.get("two_pass"),
            {"calls": 3, "fields_filled": 3, "nodes_completed": 2},
        )

    def test_caller_schema_disables_pass2(self) -> None:
        # A caller-supplied schema is respected (planner_schema_owned
        # is False): the deficient emission goes to parse untouched
        # and the repair loop — not pass 2 — owns the rejection.
        seen: list[dict] = []

        def fake(system, user, settings=None):
            seen.append(settings.format_schema or {})
            return PASS1

        with patch.object(planner_module, "call_llm", side_effect=fake):
            with self.assertRaises(Exception):
                planner_module._call_llm_with_repair(
                    "sys",
                    "user",
                    _settings(format_schema={"type": "object"}, format_mode="schema"),
                    goal_text=None,
                    repo_root=None,
                    max_repairs=0,
                    max_free_reprompts=0,
                )
        # Every call carried the caller's schema — no pass-2 schema
        # (which would name single fields, never "nodes") appeared.
        self.assertTrue(seen)
        self.assertTrue(
            all(schema == {"type": "object"} for schema in seen)
        )


# ── Clause coverage producer (2026-12-16) ────────────────────────
#
# The incumbent batch at 9834dfc died on clause_coverage 21/21
# cycles: inputs.clauses was owned by no phase (the strict
# skeleton emits no inputs; pass 2 filled only per-node payloads).
# Pass 2 now produces the declarations: the deficiency is computed
# from the frozen list by the validator's own rule, one
# schema-constrained call per deficient clause picks the nodes,
# and the merge validates the picks (frozen ids only, a real
# roster node, no presence-only verifier for a probe-less clause)
# and only adds declarations for missing clause-roles.

CLAUSES = [
    {
        "id": "C01-alpha-behaviour",
        "heading": "Alpha behaviour",
        "declared_files": ["alpha.py"],
        "method_surface": False,
    },
    {
        "id": "C02-beta-behaviour",
        "heading": "Beta behaviour",
        "declared_files": [],
        "method_surface": False,
    },
]

CLAUSE_PASS1 = json.dumps(
    {
        "nodes": [
            {
                "id": "step_1",
                "objective": "Write the alpha module",
                "assigned_claw": "scaffold",
                "inputs": {"file_path": "alpha.py"},
                "criteria": [{"type": "file_exists", "path": "alpha.py"}],
            },
            {
                "id": "step_2",
                "objective": "Run the alpha checks",
                "assigned_claw": "bash",
                "inputs": {"command": "python3 -m unittest tests.test_alpha"},
                "depends_on": ["step_1"],
                "criteria": [{"type": "exit_code"}],
            },
        ]
    }
)


def _clause_router(system, user, settings=None):
    schema = settings.format_schema or {}
    if "nodes" in (schema.get("properties") or {}):
        return CLAUSE_PASS1
    if "Contract clause: C01" in user or "Contract clause: C02" in user:
        return json.dumps({"implements": "step_1", "verifies": "step_2"})
    return "{}"


def _coverage_errors(payload, clauses=CLAUSES):
    nodes = [
        PlanNode(
            id=node["id"],
            objective=node["objective"],
            assigned_claw=node.get("assigned_claw", ""),
            inputs=node.get("inputs") or {},
            criteria=node.get("criteria") or [],
        )
        for node in payload["nodes"]
    ]
    return clause_coverage_errors(nodes, clauses)


def _dict_nodes(text):
    return json.loads(text)["nodes"]


class TestClauseDeficiencyMirror(unittest.TestCase):
    def test_uncovered_clauses_deficient_in_both_roles(self) -> None:
        deficient = planner_module._two_pass_clause_deficiencies(
            _dict_nodes(CLAUSE_PASS1), CLAUSES
        )
        self.assertEqual(
            [(clause["id"], roles) for clause, roles in deficient],
            [
                ("C01-alpha-behaviour", ["implements", "verifies"]),
                ("C02-beta-behaviour", ["implements", "verifies"]),
            ],
        )

    def test_covered_clause_is_not_deficient(self) -> None:
        nodes = _dict_nodes(CLAUSE_PASS1)
        nodes[0]["inputs"]["clauses"] = {
            "implements": ["C01-alpha-behaviour", "C02-beta-behaviour"]
        }
        nodes[1]["inputs"]["clauses"] = {
            "verifies": ["C01-alpha-behaviour", "C02-beta-behaviour"]
        }
        self.assertEqual(
            planner_module._two_pass_clause_deficiencies(nodes, CLAUSES),
            [],
        )

    def test_presence_only_verifier_deficient_only_without_probes(
        self,
    ) -> None:
        nodes = _dict_nodes(CLAUSE_PASS1)
        # step_1's only criterion is file_exists (presence-only);
        # step_2 implements both clauses.
        nodes[0]["inputs"]["clauses"] = {
            "verifies": ["C01-alpha-behaviour", "C02-beta-behaviour"]
        }
        nodes[1]["inputs"]["clauses"] = {
            "implements": ["C01-alpha-behaviour", "C02-beta-behaviour"]
        }
        deficient = planner_module._two_pass_clause_deficiencies(
            nodes, CLAUSES
        )
        # C01 declares files, so the system's probes check it and a
        # presence-only verifier satisfies the rule; C02 has no
        # probe, so its verifies role is still deficient.
        self.assertEqual(
            [(clause["id"], roles) for clause, roles in deficient],
            [("C02-beta-behaviour", ["verifies"])],
        )

    def test_no_clauses_no_deficiency(self) -> None:
        nodes = _dict_nodes(CLAUSE_PASS1)
        self.assertEqual(
            planner_module._two_pass_clause_deficiencies(nodes, None), []
        )
        self.assertEqual(
            planner_module._two_pass_clause_deficiencies(nodes, []), []
        )


class TestTwoPassClauseFill(unittest.TestCase):
    def test_clause_fill_completes_coverage(self) -> None:
        records: list[dict] = []
        with patch.object(
            planner_module, "call_llm", side_effect=_clause_router
        ), patch.object(
            planner_module,
            "_record_planner_attempt",
            side_effect=lambda **kw: records.append(kw),
        ):
            text, stats = planner_module._two_pass_complete(
                CLAUSE_PASS1,
                settings=_settings(),
                goal_text="Add alpha",
                skeleton_phase=False,
                phase="plan",
                attempt=1,
                clauses=CLAUSES,
            )
        self.assertEqual(
            stats, {"calls": 2, "fields_filled": 2, "nodes_completed": 2}
        )
        payload = json.loads(text)
        self.assertEqual(
            payload["nodes"][0]["inputs"]["clauses"],
            {
                "implements": [
                    "C01-alpha-behaviour",
                    "C02-beta-behaviour",
                ]
            },
        )
        self.assertEqual(
            payload["nodes"][1]["inputs"]["clauses"],
            {
                "verifies": [
                    "C01-alpha-behaviour",
                    "C02-beta-behaviour",
                ]
            },
        )
        # The validator itself judges the assembled plan covered.
        self.assertEqual(_coverage_errors(payload), [])
        phases = [r["phase"] for r in records]
        self.assertEqual(phases[0], "plan/pass1")
        self.assertEqual(records[0]["response_text"], CLAUSE_PASS1)
        targets = [r["target"] for r in records if r["phase"] == "plan/pass2"]
        self.assertEqual(
            targets,
            ["clauses:C01-alpha-behaviour", "clauses:C02-beta-behaviour"],
        )

    def test_invalid_picks_never_land(self) -> None:
        def router(system, user, settings=None):
            schema = settings.format_schema or {}
            if "nodes" in (schema.get("properties") or {}):
                return CLAUSE_PASS1
            if "Contract clause: C01" in user:
                # implements names a node that does not exist.
                return json.dumps(
                    {"implements": "step_9", "verifies": "step_2"}
                )
            if "Contract clause: C02" in user:
                # verifies names step_1: presence-only, and C02 has
                # no system probe -- the validator rejects exactly
                # that declaration.
                return json.dumps(
                    {"implements": "step_1", "verifies": "step_1"}
                )
            return "{}"

        with patch.object(
            planner_module, "call_llm", side_effect=router
        ), patch.object(planner_module, "_record_planner_attempt", lambda **kw: None):
            text, stats = planner_module._two_pass_complete(
                CLAUSE_PASS1,
                settings=_settings(),
                goal_text=None,
                skeleton_phase=False,
                phase="plan",
                attempt=1,
                clauses=CLAUSES,
            )
        payload = json.loads(text)
        self.assertEqual(
            payload["nodes"][0]["inputs"]["clauses"],
            {"implements": ["C02-beta-behaviour"]},
        )
        self.assertEqual(
            payload["nodes"][1]["inputs"]["clauses"],
            {"verifies": ["C01-alpha-behaviour"]},
        )
        self.assertEqual(stats["calls"], 2)
        self.assertEqual(stats["fields_filled"], 2)
        # The rejected picks completed nothing: the validator
        # still reports exactly the two unfilled roles.
        errors = _coverage_errors(payload)
        self.assertTrue(
            any(
                "C01-alpha-behaviour" in error
                and "no implementation node" in error
                for error in errors
            )
        )
        self.assertTrue(
            any(
                "C02-beta-behaviour" in error
                and "no verification node" in error
                for error in errors
            )
        )

    def test_existing_declarations_preserved_and_extended(self) -> None:
        nodes = _dict_nodes(CLAUSE_PASS1)
        nodes[0]["inputs"]["clauses"] = {
            "implements": ["C01-alpha-behaviour"]
        }
        emission = json.dumps({"nodes": nodes})
        with patch.object(
            planner_module, "call_llm", side_effect=_clause_router
        ), patch.object(planner_module, "_record_planner_attempt", lambda **kw: None):
            text, stats = planner_module._two_pass_complete(
                emission,
                settings=_settings(),
                goal_text=None,
                skeleton_phase=False,
                phase="plan",
                attempt=1,
                clauses=CLAUSES,
            )
        payload = json.loads(text)
        # The model's own declaration survives verbatim; the fill
        # appends only the missing clause.
        self.assertEqual(
            payload["nodes"][0]["inputs"]["clauses"]["implements"],
            ["C01-alpha-behaviour", "C02-beta-behaviour"],
        )
        self.assertEqual(_coverage_errors(payload), [])
        self.assertEqual(stats["calls"], 2)

    def test_no_clauses_makes_no_calls(self) -> None:
        calls: list = []
        with patch.object(
            planner_module,
            "call_llm",
            side_effect=lambda *a, **kw: calls.append(1) or "{}",
        ), patch.object(planner_module, "_record_planner_attempt", lambda **kw: None):
            for clauses in (None, []):
                text, stats = planner_module._two_pass_complete(
                    CLAUSE_PASS1,
                    settings=_settings(),
                    goal_text=None,
                    skeleton_phase=False,
                    phase="plan",
                    attempt=1,
                    clauses=clauses,
                )
                self.assertEqual(text, CLAUSE_PASS1)
                self.assertEqual(stats["calls"], 0)
        self.assertEqual(calls, [])

    def test_unusable_clause_fill_leaves_emission_byte_identical(
        self,
    ) -> None:
        def garbage(system, user, settings=None):
            return "no json here"

        with patch.object(
            planner_module, "call_llm", side_effect=garbage
        ), patch.object(planner_module, "_record_planner_attempt", lambda **kw: None):
            text, stats = planner_module._two_pass_complete(
                CLAUSE_PASS1,
                settings=_settings(),
                goal_text=None,
                skeleton_phase=False,
                phase="plan",
                attempt=1,
                clauses=CLAUSES,
            )
        self.assertEqual(text, CLAUSE_PASS1)
        self.assertEqual(stats["calls"], 2)
        self.assertEqual(stats["fields_filled"], 0)


class TestClauseFillRepairLoopIntegration(unittest.TestCase):
    def test_coverage_completed_plan_accepted(self) -> None:
        with patch.object(
            planner_module, "call_llm", side_effect=_clause_router
        ):
            nodes, metadata = planner_module._call_llm_with_repair(
                "sys",
                "user",
                _settings(),
                goal_text=None,
                repo_root=None,
                clauses=CLAUSES,
            )
        # The parsed plan carries the produced declarations, and
        # the validator's own rule judges coverage complete.
        self.assertEqual(clause_coverage_errors(nodes, CLAUSES), [])
        self.assertEqual(
            metadata.get("two_pass"),
            {"calls": 2, "fields_filled": 2, "nodes_completed": 2},
        )


# -- Clause verifier companion (TRACKER #186) --------------------
#
# Named shape from the r2-02-waitlist holdout run at e41f907
# (planner_attempts run-20261217T083631Z-574a62): the skeleton
# pass-1 emission is ONE presence-only scaffold node; pass 2 picks
# verifies=step_1 for all eight frozen clauses; the merge gate
# discards the verifies picks for the five probe-less clauses
# (C01/C02/C03/C04/C06 -- no declared files, no method surface),
# the assembled plan is rejected with exactly those five
# clause_coverage errors, and attempts 2/3 re-emit it byte-
# identically until the stall detector fires. When no roster node
# can verify a probe-less clause, pass 2 now synthesizes the
# verification node deterministically instead of asking again.

SINGLE_SCAFFOLD_PASS1 = json.dumps(
    {
        "nodes": [
            {
                "id": "step_1",
                "objective": "Create the package __init__.py",
                "assigned_claw": "scaffold",
                "inputs": {"file_path": "pkg/__init__.py"},
                "criteria": [
                    {"type": "file_exists", "path": "pkg/__init__.py"}
                ],
            }
        ]
    }
)


def _companion_router(system, user, settings=None):
    if "verify_clauses" in user and "command" in user:
        return json.dumps(
            {"command": "./.venv/bin/python -m unittest tests.test_pkg"}
        )
    if "Contract clause: C01" in user:
        # Probed clause: verifies may land on the presence-only
        # scaffold, exactly as in the holdout record (C05/C07/C08).
        return json.dumps({"implements": "step_1", "verifies": "step_1"})
    if "Contract clause: C02" in user:
        # Probe-less clause: only implements remains to pick -- the
        # verifies role is already declared on the companion.
        return json.dumps({"implements": "step_1"})
    return "{}"


class TestClauseVerifierCompanion(unittest.TestCase):
    def test_unfillable_shape_detected_from_the_record(self) -> None:
        nodes = _dict_nodes(SINGLE_SCAFFOLD_PASS1)
        deficient = planner_module._two_pass_clause_deficiencies(
            nodes, CLAUSES
        )
        unfillable = planner_module._two_pass_verifies_unfillable(
            nodes, deficient
        )
        # C01 carries declared_files (a probe); C02 does not.
        self.assertEqual(
            [clause["id"] for clause in unfillable],
            ["C02-beta-behaviour"],
        )

    def test_no_synthesis_when_an_eligible_verifier_exists(self) -> None:
        nodes = _dict_nodes(CLAUSE_PASS1)
        deficient = planner_module._two_pass_clause_deficiencies(
            nodes, CLAUSES
        )
        self.assertEqual(
            planner_module._two_pass_verifies_unfillable(
                nodes, deficient
            ),
            [],
        )

    def test_companion_completes_the_holdout_shape(self) -> None:
        with patch.object(
            planner_module, "call_llm", side_effect=_companion_router
        ), patch.object(
            planner_module, "_record_planner_attempt", lambda **kw: None
        ):
            text, stats = planner_module._two_pass_complete(
                SINGLE_SCAFFOLD_PASS1,
                settings=_settings(),
                goal_text="Implement the pkg contract",
                skeleton_phase=True,
                phase="plan_skeleton",
                attempt=1,
                clauses=CLAUSES,
            )
        payload = json.loads(text)
        self.assertEqual(len(payload["nodes"]), 2)
        companion = payload["nodes"][1]
        self.assertEqual(companion["id"], "verify_clauses")
        self.assertEqual(companion["assigned_claw"], "bash")
        self.assertEqual(companion["depends_on"], ["step_1"])
        self.assertEqual(
            companion["inputs"]["clauses"],
            {"implements": [], "verifies": ["C02-beta-behaviour"]},
        )
        self.assertEqual(
            companion["inputs"]["command"],
            "./.venv/bin/python -m unittest tests.test_pkg",
        )
        self.assertEqual(
            companion["criteria"], [{"type": "exit_code", "equals": 0}]
        )
        self.assertEqual(
            payload["nodes"][0]["inputs"]["clauses"],
            {
                "implements": [
                    "C01-alpha-behaviour",
                    "C02-beta-behaviour",
                ],
                "verifies": ["C01-alpha-behaviour"],
            },
        )
        # The validator itself judges the assembled plan covered:
        # the exact five-error rejection shape of the holdout run
        # cannot recur for a single-scaffold roster.
        self.assertEqual(_coverage_errors(payload), [])
        self.assertEqual(stats["calls"], 4)

    def test_no_companion_when_roster_has_a_runner(self) -> None:
        with patch.object(
            planner_module, "call_llm", side_effect=_clause_router
        ), patch.object(
            planner_module, "_record_planner_attempt", lambda **kw: None
        ):
            text, _stats = planner_module._two_pass_complete(
                CLAUSE_PASS1,
                settings=_settings(),
                goal_text=None,
                skeleton_phase=False,
                phase="plan",
                attempt=1,
                clauses=CLAUSES,
            )
        payload = json.loads(text)
        self.assertEqual(
            [node["id"] for node in payload["nodes"]],
            ["step_1", "step_2"],
        )


if __name__ == "__main__":
    unittest.main()
