"""QUEUE #184 sweep P2: cap_prose_fields on ALL envelope callers.

The #184 audit (emission-surface-sweep-2026-12-17, at e41f907)
found 22 surfaces, 19 live: grammar-enforced bounds on only
2/19. For the plan envelope specifically, cap_prose_fields was
installed at exactly one condition -- attempt_phase ==
"replan_skeleton" (#181) -- while the audit's P2 row named the
uncapped envelope callers:

  #3 full plan        (_call_llm_with_repair, clause_mode="full")
  #4 initial skeleton (same caller, skeleton phase)
  #5 delta re-plan    (same caller, clause_mode="delta")
  #7 formatter        (reformat_plan_output, default schema)
  #8 contract re-ask  (_contract_constrained_reask,
                       plan_envelope_schema(require_contract=True))

(#6 re-plan skeleton was already capped by #181.)

P2 makes the caps a property of the shared machinery:
plan_envelope_schema defaults cap_prose_fields=True, and
_call_llm_with_repair passes True for every phase. A new
envelope caller now inherits the caps at build time. The
explicit cap_prose_fields=False opt-out remains in the
machinery; no production caller uses it.

These tests pin, per audit row: the capped shape on every
schema variant, that capping changes ONLY the three prose
maxLength entries, and the wiring of the three production
call sites (repair caller full-plan phase, formatter,
contract re-ask).
"""

from __future__ import annotations

import copy
import json
import unittest
from unittest import mock

from freetalon.orchestrator import planner as planner_module
from freetalon.orchestrator.intake import LLMSettings
from freetalon.orchestrator.planner import (
    _ACCEPTANCE_ENTRY_CAP,
    _PROSE_FIELD_CAPS,
    FormatterSettings,
    plan_envelope_schema,
)

SETTINGS = LLMSettings(
    backend="ollama", base_url="http://localhost:11434", model="test"
)

VALID = json.dumps(
    {
        "nodes": [
            {
                "id": "step_1",
                "objective": "Read the existing notes store to ground the edits",
                "hypothesis": "The files exist and reading them grounds the edits.",
                "depends_on": [],
                "assigned_claw": "bash",
                "inputs": {"command": "true"},
                "outputs": [],
                "acceptance": ["The step's effect holds."],
                "criteria": [{"type": "exit_code", "equals": 0}],
                "error": None,
            }
        ],
        "metadata": {},
    }
)


def _node_props(schema):
    return schema["properties"]["nodes"]["items"]["properties"]


def _assert_capped(test, schema):
    props = _node_props(schema)
    test.assertEqual(
        props["objective"]["maxLength"], _PROSE_FIELD_CAPS["objective"]
    )
    test.assertEqual(
        props["hypothesis"]["maxLength"], _PROSE_FIELD_CAPS["hypothesis"]
    )
    test.assertEqual(
        props["acceptance"]["items"]["maxLength"], _ACCEPTANCE_ENTRY_CAP
    )


def _strip_maxlength(schema):
    schema = copy.deepcopy(schema)
    props = _node_props(schema)
    for field in ("objective", "hypothesis"):
        props[field].pop("maxLength", None)
    props["acceptance"]["items"].pop("maxLength", None)
    return schema


class DefaultCappedSchemaTests(unittest.TestCase):
    def test_every_variant_is_capped_by_default(self) -> None:
        # Audit rows #3/#4/#5 ride the plain and strict variants;
        # #7 the plain default; #8 the require_contract variant.
        for schema in (
            plan_envelope_schema(),
            plan_envelope_schema(strict_nodes=True),
            plan_envelope_schema(require_contract=True),
            plan_envelope_schema(strict_nodes=True, require_contract=True),
        ):
            _assert_capped(self, schema)

    def test_capping_changes_only_the_three_prose_maxlengths(self) -> None:
        for kwargs in (
            {},
            {"strict_nodes": True},
            {"require_contract": True},
        ):
            capped = plan_envelope_schema(**kwargs)
            uncapped = plan_envelope_schema(cap_prose_fields=False, **kwargs)
            self.assertEqual(_strip_maxlength(capped), uncapped)

    def test_explicit_opt_out_still_uncapped(self) -> None:
        props = _node_props(plan_envelope_schema(cap_prose_fields=False))
        self.assertNotIn("maxLength", props["objective"])
        self.assertNotIn("maxLength", props["hypothesis"])
        self.assertNotIn("maxLength", props["acceptance"]["items"])


class RepairCallerWiringTests(unittest.TestCase):
    def test_full_plan_phase_carries_capped_schema(self) -> None:
        seen = []

        def fake_call_llm(system_prompt, user_prompt, settings=None):
            seen.append(settings)
            return VALID

        with mock.patch.object(planner_module, "call_llm", fake_call_llm):
            nodes, _metadata = planner_module._call_llm_with_repair(
                "system", "plan this", SETTINGS
            )
        self.assertEqual(len(nodes), 1)
        self.assertEqual(len(seen), 1)
        _assert_capped(self, seen[0].format_schema)


class FormatterWiringTests(unittest.TestCase):
    def test_formatter_reemission_carries_capped_schema(self) -> None:
        seen = []

        def fake_call_llm(system_prompt, user_prompt, settings=None):
            seen.append(settings)
            return VALID

        with mock.patch.object(planner_module, "call_llm", fake_call_llm):
            out = planner_module.reformat_plan_output(
                VALID, SETTINGS, FormatterSettings()
            )
        self.assertEqual(out, VALID)
        self.assertEqual(len(seen), 1)
        _assert_capped(self, seen[0].format_schema)


class ContractReaskWiringTests(unittest.TestCase):
    def test_contract_reask_carries_capped_schema(self) -> None:
        seen = []

        def fake_call_llm(system_prompt, user_prompt, settings=None):
            seen.append(settings)
            return "not json"

        with mock.patch.object(planner_module, "call_llm", fake_call_llm):
            _adopted, record = planner_module._contract_constrained_reask(
                "system",
                "plan this",
                SETTINGS,
                omitted=["freetalon/probe_reask/endpoint.py"],
                goal_text=None,
                workspace=None,
                repo_root=None,
                formatter=None,
                baseline_paths=None,
                baseline_installs=False,
                endorsed_paths=set(),
            )
        self.assertEqual(record["outcome"], "rejected")
        self.assertEqual(len(seen), 1)
        _assert_capped(self, seen[0].format_schema)
        self.assertEqual(
            seen[0].format_schema,
            plan_envelope_schema(require_contract=True),
        )


if __name__ == "__main__":
    unittest.main()
