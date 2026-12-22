"""S4 (Track M, 2026-12-22): criterion evaluation off the event loop.

Track L's diagnosis (residual fingerprint 1): in runs 84/86,
node-4 was recorded as a 120s timeout although its preserved
stderr is an import error that completes in ~0.1s — its deadline
expired while a sibling node's tests_pass criterion burned 120s
in a synchronous subprocess.run on the executor's event loop.
S4 runs measure-and-record via asyncio.to_thread from
_execute_node, so one node's criterion cannot phantom-timeout a
sibling.

The behavioural test proves the loop stays alive during a slow
criterion measurement: a ticker coroutine must keep advancing
while a ~2s suite is measured through the async path. The
structural test pins _execute_node to the async variant.
"""

from __future__ import annotations

import asyncio
import inspect
import tempfile
import unittest
from pathlib import Path

from freetalon.orchestrator.executor import Executor
from freetalon.orchestrator.measure import build_envelope
from freetalon.orchestrator.models import PlanNode
from freetalon.orchestrator.tool_registry import ToolRegistry

SLOW_SUITE = (
    "import time, unittest\n\n\nclass T(unittest.TestCase):\n"
    "    def test_slow(self):\n        time.sleep(2.0)\n"
)


class TestCriterionOffLoop(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        suite = self.root / "tests"
        suite.mkdir()
        (suite / "test_slow.py").write_text(SLOW_SUITE)
        self.executor = Executor(store=None, registry=ToolRegistry())

    def test_event_loop_stays_alive_during_slow_criterion(self):
        node = PlanNode(
            id="node-5",
            objective="suite gate",
            assigned_claw="bash",
            criteria=[{"type": "tests_pass", "suite": str(self.root / "tests")}],
        )
        envelope = build_envelope("node-5", {}, duration_s=0.1)

        async def scenario():
            ticks = 0
            stopped = False

            async def ticker():
                nonlocal ticks
                while not stopped:
                    ticks += 1
                    await asyncio.sleep(0.02)

            task = asyncio.create_task(ticker())
            measurement = await self.executor._measure_and_record_async(
                node, envelope
            )
            stopped = True
            await task
            return measurement, ticks

        measurement, ticks = asyncio.run(scenario())
        self.assertEqual(measurement["verdict"], "PASS", measurement)
        # ~2s of measurement at a 20ms tick: a blocked loop would
        # leave the ticker at ~0-1 ticks.
        self.assertGreaterEqual(ticks, 20)

    def test_execute_node_uses_async_measurement(self):
        source = inspect.getsource(Executor._execute_node)
        self.assertIn("_measure_and_record_async", source)
        self.assertNotIn("self._measure_and_record(target", source)


if __name__ == "__main__":
    unittest.main()
