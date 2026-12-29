"""QUEUE W W3-S2: grounded steering for re-plan fragments.

Diagnosis: stewbert/tracking/queue-w-w3-invented-files-diagnosis-
2026-12-29.md, slice W3-S2. In h3-t1 draw 1, 27 re-plan
unittest_module records carried 0 specific steering lines and 25
generic ones: a re-plan fragment does not re-declare the test files
an earlier plan version wrote, so _unittest_module_errors computed
its steering set from the fragment's declared writes alone and
could never name the real modules (tests.test_usageledger_store,
tests.test_usageledger_server). The validator already accepts an
extra_written accumulated-writes set (the delta caller passes it),
but parse_planner_response had no such parameter and
_call_llm_with_repair never forwarded its accumulated_written into
the parse that judges a re-plan fragment -- so the steering path
never saw the accumulated set, and a module an earlier fragment
wrote (not yet on disk in the validation tree, not re-declared by
this fragment) did not count as grounded either.

These tests pin the threaded path: parse_planner_response and
_call_llm_with_repair pass the accumulated writes as extra_written
into the unittest-module steering, a fragment referencing an
accumulated module is accepted, an invented module's rejection
names the accumulated real modules, and genuinely invented or
unrelated references stay rejected.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from freetalon.orchestrator import planner as planner_module
from freetalon.orchestrator.intake import LLMResponseError, LLMSettings

SETTINGS = LLMSettings(
    backend="mock", base_url="http://localhost:11434", model="test"
)

ACCUMULATED = [
    "tests/test_usageledger_store.py",
    "tests/test_usageledger_server.py",
]


def _bash_dict(node_id, command):
    return {
        "id": node_id,
        "objective": f"Run {node_id}",
        "depends_on": [],
        "assigned_claw": "bash",
        "inputs": {"command": command},
        "outputs": [],
        "acceptance": ["The check passes."],
        "criteria": [{"type": "exit_code", "equals": 0}],
        "error": None,
    }


def _envelope(*nodes):
    return json.dumps({"nodes": list(nodes), "metadata": {}})


class _ReplanTreeCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        # Tree shaped like h3-t1: the usageledger package exists,
        # tests/ exists, but neither accumulated test file is on
        # disk in this validation tree and the fragment declares
        # no writes of its own.
        (self.root / "freetalon" / "usageledger").mkdir(parents=True)
        (self.root / "freetalon" / "__init__.py").write_text("")
        (self.root / "freetalon" / "usageledger" / "__init__.py").write_text("")
        (self.root / "freetalon" / "usageledger" / "store.py").write_text("")
        (self.root / "tests").mkdir()

    def _parse(self, payload, **kwargs):
        kwargs.setdefault("repo_root", self.root)
        kwargs.setdefault("replan_skeleton", True)
        return planner_module.parse_planner_response(payload, **kwargs)

    def _rejection(self, payload, **kwargs):
        with self.assertRaises(LLMResponseError) as ctx:
            self._parse(payload, **kwargs)
        return ctx.exception


class TestAccumulatedWritesGroundFragment(_ReplanTreeCase):
    def test_fragment_referencing_accumulated_module_accepted(self):
        payload = _envelope(
            _bash_dict(
                "step_1", "python -m unittest tests.test_usageledger_store"
            ),
            _bash_dict(
                "step_2", "python -m unittest tests.test_usageledger_server"
            ),
        )
        nodes, _metadata = self._parse(payload, extra_written=ACCUMULATED)
        self.assertEqual(len(nodes), 2)

    def test_invented_module_rejection_names_accumulated_modules(self):
        # The h3-t1 draw 1 shape: the fragment runs the invented
        # colocated module; the rejection's steering must name the
        # run's real test modules, not the generic template.
        payload = _envelope(
            _bash_dict(
                "step_1",
                "python -m unittest freetalon.usageledger.test_store",
            )
        )
        exc = self._rejection(payload, extra_written=ACCUMULATED)
        text = str(exc)
        self.assertIn("freetalon.usageledger.test_store", text)
        self.assertIn("tests.test_usageledger_store", text)
        self.assertIn("tests.test_usageledger_server", text)
        codes = [r.code for r in (exc.plan_errors or [])]
        self.assertIn("unittest_module", codes)

    def test_criterion_command_referencing_accumulated_module_accepted(self):
        node = _bash_dict("step_1", "true")
        node["criteria"] = [
            {
                "type": "exit_code",
                "equals": 0,
                "command": "python -m unittest tests.test_usageledger_store",
            }
        ]
        nodes, _metadata = self._parse(
            _envelope(node), extra_written=ACCUMULATED
        )
        self.assertEqual(len(nodes), 1)


class TestAccumulatedWritesSafetyPreserved(_ReplanTreeCase):
    def test_genuinely_invented_module_still_rejected(self):
        payload = _envelope(
            _bash_dict(
                "step_1", "python -m unittest tests.test_usageledger_nope"
            )
        )
        exc = self._rejection(payload, extra_written=ACCUMULATED)
        codes = [r.code for r in (exc.plan_errors or [])]
        self.assertIn("unittest_module", codes)

    def test_genuinely_invented_package_module_still_rejected(self):
        payload = _envelope(
            _bash_dict(
                "step_1",
                "python -m unittest freetalon.usageledger.test_nope",
            )
        )
        exc = self._rejection(payload, extra_written=ACCUMULATED)
        codes = [r.code for r in (exc.plan_errors or [])]
        self.assertIn("unittest_module", codes)

    def test_unrelated_accumulated_write_does_not_ground_reference(self):
        payload = _envelope(
            _bash_dict(
                "step_1", "python -m unittest tests.test_usageledger_store"
            )
        )
        exc = self._rejection(
            payload, extra_written=["tests/test_other.py"]
        )
        codes = [r.code for r in (exc.plan_errors or [])]
        self.assertIn("unittest_module", codes)

    def test_no_extra_written_behaviour_unchanged(self):
        # Without the accumulated set the invented package module
        # is still rejected, with the generic steering (the
        # pre-W3-S2 behaviour for every non-re-plan caller).
        payload = _envelope(
            _bash_dict(
                "step_1",
                "python -m unittest freetalon.usageledger.test_store",
            )
        )
        exc = self._rejection(payload)
        text = str(exc)
        self.assertIn("tests.test_<module>", text)
        self.assertNotIn("tests.test_usageledger_store", text)


class TestRepairLoopForwardsAccumulatedWrites(unittest.TestCase):
    def test_call_llm_with_repair_passes_extra_written_to_parse(self):
        seen = {}

        def fake_parse(response_text, **kwargs):
            seen.update(kwargs)
            return ([], {})

        driver_calls = []

        def driver(system_prompt, user_prompt, settings=None):
            driver_calls.append(user_prompt)
            return _envelope(_bash_dict("step_1", "true"))

        def identity_pass2(text, **kwargs):
            return text, {
                "calls": 0,
                "fields_filled": 0,
                "nodes_completed": 0,
            }

        with mock.patch.object(planner_module, "call_llm", driver), (
            mock.patch.object(
                planner_module, "parse_planner_response", fake_parse
            )
        ), mock.patch.object(
            planner_module, "_two_pass_complete", identity_pass2
        ):
            planner_module._call_llm_with_repair(
                "system prompt",
                "user prompt",
                SETTINGS,
                goal_text="Implement the usageledger service",
                repo_root="/tmp",
                skeleton=True,
                clause_mode="delta",
                attempt_phase="replan_skeleton",
                accumulated_written=ACCUMULATED,
            )
        self.assertEqual(seen.get("extra_written"), ACCUMULATED)


if __name__ == "__main__":
    unittest.main()
