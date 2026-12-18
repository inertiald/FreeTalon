"""Tracker #184 P5: shared repetition census on unconstrained seams.

The #184 audit (emission-surface-sweep-2026-12-17, at e41f907)
found the shared whole-response census
(llm_guards.response_repetition_detail) consulted ONLY on
replies that had already failed to parse (planner parse, intake)
-- never on the happy path, and not at all on the
deliberately-unconstrained seams:

  #15 local repair        -- no repetition detector
  #16 scoped-edit repair  -- no repetition detector
  #19 llm_synthesis claw  -- no repetition detector; output
                             returned raw as the claw's result
  #20 bootstrap codegen   -- no repetition detector; output
                             handed to the scaffolder as content

P5 installs ONE shared census (llm_guards
.response_repetition_census, same thresholds, unchanged) on
every response at those four seams. Named failure shape: the
r2-02 attempt-6 loop (2026-12-12) -- a response degenerating
into a two-paragraph loop past 3,000 chars, invisible to
per-field detectors. On the seams, a census hit declines /
rejects under the stable "repetition_census" reason with NO
shape re-ask (a loop is a degeneration failure, not a shape
failure).

No GPU is touched: every LLM call is mocked or scripted.
"""

from __future__ import annotations

import asyncio
import unittest
from unittest import mock

from freetalon import bootstrap as bootstrap_module
from freetalon.orchestrator import planner as planner_module
from freetalon.orchestrator import tool_registry as registry_module
from freetalon.orchestrator.intake import LLMSettings
from freetalon.orchestrator.llm_guards import (
    REPETITION_CENSUS_PREFIX,
    response_repetition_census,
)
from freetalon.orchestrator.tool_registry import (
    ToolRegistry,
    register_default_claws,
)
from tests.test_campaign_build13 import ScriptedProbeSeamCase, _scripted
from tests.test_campaign_build3 import HandlerCase

SETTINGS = LLMSettings(
    backend="ollama", base_url="http://localhost:11434", model="test"
)

# The r2-02 loop shape: one paragraph repeated until the reply
# is far past the census floor (3,000 chars / 240-char shingles).
DEGENERATE = (
    "The store module provides the persistence layer for the "
    "waitlist and guarantees that records are written durably "
    "and read back exactly as they were stored. "
) * 60

# A long, healthy response: >3,000 chars, no repeated shingles.
HEALTHY_LONG = "\n".join(
    f"def handler_{i}(inputs):\n    return {{'value': {i}}}"
    for i in range(120)
)


class TestSharedCensus(unittest.TestCase):
    def test_degenerate_loop_is_flagged_with_surface_prefix(self):
        detail = response_repetition_census(DEGENERATE, "local_repair")
        self.assertIsNotNone(detail)
        self.assertTrue(detail.startswith(REPETITION_CENSUS_PREFIX))
        self.assertIn("[local_repair]", detail)
        self.assertIn("shingles repeat", detail)

    def test_healthy_long_response_is_clean(self):
        self.assertGreater(len(HEALTHY_LONG), 3000)
        self.assertIsNone(response_repetition_census(HEALTHY_LONG, "x"))

    def test_short_loop_is_below_the_floor(self):
        self.assertIsNone(response_repetition_census("abc " * 100, "x"))


class TestScopedEditCensus(ScriptedProbeSeamCase):
    def test_degenerate_first_response_declines_without_reask(self):
        result, calls, declines, records = self._run_scripted([DEGENERATE])
        self.assertIsNone(result)
        # No shape re-ask is spent on a degeneration failure.
        self.assertEqual(len(calls), 1)
        self.assertEqual([d["reason"] for d in declines], ["repetition_census"])
        self.assertIn(REPETITION_CENSUS_PREFIX, declines[0]["detail"])
        self.assertEqual(records[0]["decline_reason"], "repetition_census")
        self.assertEqual(records[0]["outcome"], "rejected")


class TestLocalRepairCensus(HandlerCase):
    def test_degenerate_first_response_declines_without_reask(self):
        from tests.test_campaign_build13 import LOCAL_DIAGNOSTICS

        nodes = [
            self._write_node("node-1"),
            self._run_node(
                "node-2",
                LOCAL_DIAGNOSTICS.format(path=self.handler_path),
            ),
        ]
        plan = self._plan(nodes)
        brief = self._brief(LOCAL_DIAGNOSTICS.format(path=self.handler_path))
        fake, calls = _scripted([DEGENERATE])
        declines: list[dict] = []
        records: list[dict] = []
        with (
            mock.patch.object(planner_module, "call_llm", fake),
            planner_module.planner_attempt_sink(records.append),
        ):
            result = planner_module.try_local_repair(
                plan, brief, SETTINGS, declines=declines
            )
        self.assertIsNone(result)
        self.assertEqual(len(calls), 1)
        self.assertEqual([d["reason"] for d in declines], ["repetition_census"])
        self.assertEqual(records[0]["decline_reason"], "repetition_census")


class TestSynthesisCensus(unittest.TestCase):
    def _handler(self):
        registry = ToolRegistry(strict=False)
        register_default_claws(registry)
        return registry._handlers["llm_synthesis"]

    def test_degenerate_summary_is_rejected_not_returned(self):
        handler = self._handler()
        with mock.patch.object(
            registry_module, "call_llm", return_value=DEGENERATE
        ):
            out = asyncio.run(
                handler({"context": "some findings", "instruction": "Sum up"})
            )
        self.assertEqual(out["status"], "rejected")
        self.assertEqual(out["summary"], "")
        self.assertEqual(out["metrics"]["summary_chars"], 0)
        self.assertIn(REPETITION_CENSUS_PREFIX, out["repetition"])
        self.assertIn("[llm_synthesis]", out["repetition"])

    def test_healthy_summary_still_succeeds(self):
        handler = self._handler()
        with mock.patch.object(
            registry_module, "call_llm", return_value="A concise summary."
        ):
            out = asyncio.run(
                handler({"context": "some findings", "instruction": "Sum up"})
            )
        self.assertEqual(out["status"], "success")
        self.assertEqual(out["summary"], "A concise summary.")


class TestBootstrapCodegenCensus(unittest.TestCase):
    def _backend(self):
        _registry, scaffolder = bootstrap_module.initialize_orchestrator()
        return scaffolder._codegen_backend

    def test_degenerate_codegen_raises_census_error(self):
        backend = self._backend()
        with mock.patch.object(
            bootstrap_module, "call_llm", return_value=DEGENERATE
        ):
            with self.assertRaises(ValueError) as caught:
                backend("some_capability", {})
        self.assertIn(REPETITION_CENSUS_PREFIX, str(caught.exception))
        self.assertIn("[bootstrap_codegen]", str(caught.exception))

    def test_healthy_codegen_passes_through(self):
        backend = self._backend()
        code = "def handle(inputs):\n    return {'ok': True}\n"
        with mock.patch.object(
            bootstrap_module, "call_llm", return_value=code
        ):
            self.assertEqual(backend("some_capability", {}), code)


if __name__ == "__main__":
    unittest.main()
