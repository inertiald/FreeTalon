"""BACKLOG #93: verification-node timeout / re-plan regression.

r2-01-apikeys at 6c1d169: node-8 (a unittest verification node) timed
out twice at 120s and reached the re-plan brief with NO diagnostics
excerpt; the v2 re-plan then regressed node-1 to exit 127 because its
`timeout 10 ./.venv/bin/python ...` command was never interpreter-
resolved. These tests pin the three loop-layer fixes:

- the executor waits node-timeout + grace for the bash handler's own
  timeout result, so the handler's partial output survives and lands
  on the node (and in _failure_diagnostics);
- _failure_diagnostics falls back to node.error, and
  timeout_diagnostics records carry diagnostics + error;
- the grounded-interpreter resolver rewrites an interpreter behind a
  `timeout` wrapper prefix.
"""

from __future__ import annotations

import asyncio
import sys
import tempfile
import unittest
from pathlib import Path

from freetalon.orchestrator.executor import (
    Executor,
    _resolve_grounded_interpreter,
)
from freetalon.orchestrator.judge import (
    Judge,
    _failure_diagnostics,
    timeout_diagnostics,
)
from freetalon.orchestrator.models import (
    ExecutionPlan,
    RunBudget,
    PlanNode,
    PlanStatus,
    TaskIntent,
)
from freetalon.orchestrator.state_store import ExecutionPlanStateStore
from freetalon.orchestrator.tool_registry import ToolRegistry, register_default_claws


def _node(node_id: str, **kwargs) -> PlanNode:
    base = dict(
        id=node_id,
        objective="verify",
        assigned_claw="bash",
        inputs={"command": "echo ok"},
        criteria=[{"type": "exit_code", "equals": 0}],
        timeout_s=30.0,
    )
    base.update(kwargs)
    return PlanNode(**base)


class TestTimeoutDiagnosticsPreserved(unittest.TestCase):
    def test_failure_diagnostics_falls_back_to_error(self) -> None:
        node = _node("node-8", inputs={"command": "run tests"})
        node.error = "Node timed out after 120.0s."
        self.assertEqual(_failure_diagnostics(node), "Node timed out after 120.0s.")

    def test_failure_diagnostics_prefers_captured_output(self) -> None:
        node = _node("node-8", inputs={"command": "x", "stderr": "partial failure text"})
        node.error = "Node timed out after 120.0s."
        self.assertEqual(_failure_diagnostics(node), "partial failure text")

    def test_timeout_diagnostics_carry_excerpt_and_error(self) -> None:
        node = _node(
            "node-8",
            inputs={"command": "x", "stderr": "last test started, then silence"},
        )
        node.status = PlanStatus.FAILED
        node.error = "Node timed out after 120.0s."
        node.measurement = {"envelope_status": "timeout", "duration_s": 120.0}
        plan = ExecutionPlan(
            plan_id="p93", intent=TaskIntent(goal="g"), nodes=[node]
        )
        records = timeout_diagnostics(plan, Judge(RunBudget()))
        self.assertEqual(len(records), 1)
        self.assertIn("last test started", records[0]["diagnostics"])
        self.assertEqual(records[0]["error"], "Node timed out after 120.0s.")


class TestTimeoutPrefixedInterpreterResolution(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)  # no .venv under this root

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_timeout_prefixed_interpreter_rewritten(self) -> None:
        command = "cd /x && timeout 10 ./.venv/bin/python -c \"print(1)\""
        resolved, subs = _resolve_grounded_interpreter(command, self.root)
        self.assertEqual(len(subs), 1)
        self.assertIn(f"timeout 10 {sys.executable} -c", resolved)
        self.assertNotIn("./.venv/bin/python", resolved)

    def test_timeout_flag_and_suffix_forms_rewritten(self) -> None:
        for command in (
            "timeout -s KILL 10 ./.venv/bin/python -m unittest t",
            "timeout --signal=KILL 10s ./.venv/bin/python -m unittest t",
            "timeout 10 ./.venv/bin/python -m unittest t",
        ):
            resolved, subs = _resolve_grounded_interpreter(command, self.root)
            self.assertEqual(len(subs), 1, command)
            self.assertNotIn("./.venv/bin/python", resolved)

    def test_timeout_wrapping_other_binary_untouched(self) -> None:
        command = "timeout 10 make test"
        resolved, subs = _resolve_grounded_interpreter(command, self.root)
        self.assertEqual(resolved, command)
        self.assertEqual(subs, [])


class TestExecutorTimeoutPreservesPartialOutput(unittest.TestCase):
    def test_timed_out_bash_node_keeps_partial_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = ExecutionPlanStateStore(db_path=Path(tmp) / "exec.db")
            registry = ToolRegistry()
            register_default_claws(registry)
            node = _node(
                "node-8",
                inputs={"command": "echo partial-diagnostics-line; sleep 30"},
                timeout_s=1.0,
            )
            plan = ExecutionPlan(
                plan_id="p93-timeout",
                intent=TaskIntent(goal="g"),
                nodes=[node],
            )
            store.save(plan)
            executor = Executor(store, registry)
            import time as _time
            started = _time.monotonic()
            result = asyncio.run(executor.run("p93-timeout"))
            elapsed = _time.monotonic() - started
            failed = result.nodes[0]
            self.assertEqual(failed.status, PlanStatus.FAILED)
            # The handler's own timeout path returned within the grace
            # period, so its partial output is on the node -- before
            # #93 the executor's identical wait_for discarded it.
            self.assertLess(elapsed, 20.0)
            self.assertIn("partial-diagnostics-line", failed.inputs.get("stdout", ""))
            self.assertIn(
                "partial-diagnostics-line", _failure_diagnostics(failed)
            )


if __name__ == "__main__":
    unittest.main()
