"""W5 extension (Run 342, 2027-01-02): command-aware `assert hasattr(`
verifier-invalid failures are UNVERIFIED, not FAILED.

Diagnosis: stewbert/tracking/taskb-run342-diagnosis-2027-01-02.md
(Task B run 342 at bd3876cc: deterministic grader 17/17, restored v3
probes 20/20, PlanStatus.FAILED).

Run 342's final version v5 C06 verifier was a planner-authored
`python -c` command asserting `hasattr(s, 'Handler')` — a symbol name
in neither the contract (only `make_server(store, host, port)`) nor
the shipped tree (class is `_Handler`). Because `hasattr(...)` returns
False instead of raising AttributeError, the assertion failed as a
bare, messageless `AssertionError` in `<string>`, escaping both W5's
stderr-only interpreter patterns and W6's unittest harness-error
predicate. Clause accounting marked C06 FAILED -> goal verdict
PARTIAL -> restored v3 != final v5 hit the `_partial_restored` seam
exemption -> PlanStatus.FAILED over an all-green tree.

Fix: extend W5 (`verifier_invalid_kind` / `measurement_verifier_invalid`)
with a narrow command-aware predicate requiring ALL three:
  1. bare, messageless `AssertionError` line in stderr_tail
  2. deepest traceback frame is `<string>` (raised in inline `-c`, not
     inside product or test code)
  3. node command contains `assert hasattr(`

Controls:
  - bare AssertionError with no command (`command=None`) -> NOT invalid
  - bare AssertionError in `<string>` without `assert hasattr(` -> FAILED
  - bare AssertionError raised inside product code -> FAILED
  - bare AssertionError raised inside a test file -> FAILED
  - messaged `AssertionError: ...` even with `assert hasattr(` -> FAILED
  - `tests_pass` suite failure -> NEVER verifier-invalid
"""

from __future__ import annotations

import unittest

from freetalon.orchestrator.contract_clauses import clause_states
from freetalon.orchestrator.measure import (
    measurement_suite_harness_error,
    measurement_verifier_invalid,
    verifier_invalid_kind,
)
from freetalon.orchestrator.models import PlanNode, PlanStatus

C06 = "contract-C06-server-construction-server-py"
CLAUSES = [{"id": C06, "heading": C06}]

RUN342_NODE5_COMMAND = (
    "./.venv/bin/python -c \"import freetalon.notes.server as s; "
    "assert hasattr(s, 'Handler'); print('ok')\""
)
RUN342_NODE5_STDERR = (
    "Traceback (most recent call last):\n"
    '  File "<string>", line 1, in <module>\n'
    "AssertionError\n"
)
RUN342_NODE5_MEASUREMENT = {
    "node_id": "node-5",
    "plan_version": 5,
    "verdict": "FAIL",
    "exit_code": 1,
    "duration_s": 0.148,
    "envelope_status": "completed",
    "metrics": {},
    "results": [
        {
            "criterion": {"type": "exit_code"},
            "detail": "exit_code 1 != 0",
            "measured": True,
            "passed": False,
        }
    ],
    "stderr_tail": RUN342_NODE5_STDERR,
}


def _impl_node() -> PlanNode:
    return PlanNode(
        id="node-1",
        objective="run 342 v5 node-1: implement C06",
        assigned_claw="scaffold",
        inputs={
            "clauses": {"implements": [C06], "verifies": []},
            "file_path": "freetalon/notes/server.py",
            "content": "# impl\n",
        },
        criteria=[{"type": "file_exists", "path": "freetalon/notes/server.py"}],
        status=PlanStatus.COMPLETED,
        measurement={"verdict": "PASS", "results": []},
    )


def _verify_node(
    measurement: dict,
    command: str | None = RUN342_NODE5_COMMAND,
    *,
    cmd_key: str = "command",
) -> PlanNode:
    inputs: dict = {"clauses": {"implements": [], "verifies": [C06]}}
    if command is not None:
        inputs[cmd_key] = command
    return PlanNode(
        id="node-5",
        objective="Verify C06 server construction via python -c",
        assigned_claw="bash",
        inputs=inputs,
        criteria=[{"type": "exit_code"}],
        status=PlanStatus.FAILED,
        measurement=measurement,
    )


def _c06_probe_ok() -> list[dict]:
    return [{"clause_id": C06, "probe": "declared_files", "ok": True, "detail": ""}]


class TestRun342Replay(unittest.TestCase):
    def test_assert_hasattr_verifier_marks_clause_unverified_not_failed(self):
        states = clause_states(
            CLAUSES,
            [_impl_node(), _verify_node(dict(RUN342_NODE5_MEASUREMENT))],
            _c06_probe_ok(),
        )
        self.assertEqual(states[C06]["state"], "unverified", states[C06])
        self.assertTrue(
            any(
                "verifier command invalid as authored" in r
                and "assert hasattr" in r
                for r in states[C06]["reasons"]
            ),
            states[C06]["reasons"],
        )

    def test_criterion_command_fallback_marks_clause_unverified(self):
        measurement = dict(RUN342_NODE5_MEASUREMENT)
        measurement["results"] = [
            {
                "criterion": {"type": "exit_code", "command": RUN342_NODE5_COMMAND},
                "detail": "exit_code 1 != 0",
                "measured": True,
                "passed": False,
            }
        ]
        node = _verify_node(measurement, command=None)
        states = clause_states(CLAUSES, [_impl_node(), node], _c06_probe_ok())
        self.assertEqual(states[C06]["state"], "unverified", states[C06])

    def test_genuine_bare_assertion_without_hasattr_still_fails_clause(self):
        cmd = (
            "./.venv/bin/python -c \"import freetalon.notes.server as s; "
            "srv = s.make_server(None, 'localhost', 0); assert srv.server_port > 0\""
        )
        states = clause_states(
            CLAUSES,
            [_impl_node(), _verify_node(dict(RUN342_NODE5_MEASUREMENT), command=cmd)],
            _c06_probe_ok(),
        )
        self.assertEqual(states[C06]["state"], "failed", states[C06])

    def test_product_code_bare_assertion_still_fails_clause(self):
        measurement = dict(RUN342_NODE5_MEASUREMENT)
        measurement["stderr_tail"] = (
            "Traceback (most recent call last):\n"
            '  File "<string>", line 1, in <module>\n'
            '  File "/work/freetalon/notes/server.py", line 42, in make_server\n'
            "    assert port >= 0\n"
            "AssertionError\n"
        )
        states = clause_states(
            CLAUSES,
            [_impl_node(), _verify_node(measurement, command=RUN342_NODE5_COMMAND)],
            _c06_probe_ok(),
        )
        self.assertEqual(states[C06]["state"], "failed", states[C06])

    def test_messaged_assertion_error_still_fails_clause(self):
        measurement = dict(RUN342_NODE5_MEASUREMENT)
        measurement["stderr_tail"] = (
            "Traceback (most recent call last):\n"
            '  File "<string>", line 1, in <module>\n'
            "AssertionError: expected status 200, got 500\n"
        )
        states = clause_states(
            CLAUSES,
            [_impl_node(), _verify_node(measurement, command=RUN342_NODE5_COMMAND)],
            _c06_probe_ok(),
        )
        self.assertEqual(states[C06]["state"], "failed", states[C06])

    def test_test_file_bare_assertion_still_fails_clause(self):
        measurement = dict(RUN342_NODE5_MEASUREMENT)
        measurement["stderr_tail"] = (
            "Traceback (most recent call last):\n"
            '  File "/work/tests/test_notes_server.py", line 18, in test_handler\n'
            "    assert hasattr(s, 'Handler')\n"
            "AssertionError\n"
        )
        states = clause_states(
            CLAUSES,
            [_impl_node(), _verify_node(measurement, command=RUN342_NODE5_COMMAND)],
            _c06_probe_ok(),
        )
        self.assertEqual(states[C06]["state"], "failed", states[C06])

    def test_tests_pass_suite_failure_never_verifier_invalid(self):
        measurement = dict(RUN342_NODE5_MEASUREMENT)
        measurement["results"] = [
            {
                "criterion": {"type": "tests_pass", "suite": "tests"},
                "detail": "suite failed",
                "measured": True,
                "passed": False,
            }
        ]
        states = clause_states(
            CLAUSES,
            [_impl_node(), _verify_node(measurement, command=RUN342_NODE5_COMMAND)],
            _c06_probe_ok(),
        )
        self.assertEqual(states[C06]["state"], "failed", states[C06])


class TestPredicate(unittest.TestCase):
    def test_bare_assertion_without_command_is_not_verifier_invalid(self):
        # Explicitly NOT a bare-AssertionError pattern alone.
        self.assertFalse(measurement_verifier_invalid(RUN342_NODE5_MEASUREMENT))
        self.assertIsNone(verifier_invalid_kind(RUN342_NODE5_MEASUREMENT))
        self.assertFalse(measurement_suite_harness_error(RUN342_NODE5_MEASUREMENT))

    def test_run342_with_command_is_verifier_invalid(self):
        self.assertTrue(
            measurement_verifier_invalid(
                RUN342_NODE5_MEASUREMENT, command=RUN342_NODE5_COMMAND
            )
        )
        self.assertEqual(
            verifier_invalid_kind(
                RUN342_NODE5_MEASUREMENT, command=RUN342_NODE5_COMMAND
            ),
            "asserted attribute (assert hasattr)",
        )

    def test_bare_assertion_with_non_hasattr_command_is_not_verifier_invalid(self):
        cmd = "./.venv/bin/python -c 'assert 1 == 2'"
        self.assertFalse(
            measurement_verifier_invalid(RUN342_NODE5_MEASUREMENT, command=cmd)
        )

    def test_passing_measurement_is_not_verifier_invalid(self):
        m = dict(RUN342_NODE5_MEASUREMENT)
        m["results"] = [
            {
                "criterion": {"type": "exit_code"},
                "detail": "ok",
                "measured": True,
                "passed": True,
            }
        ]
        self.assertFalse(
            measurement_verifier_invalid(m, command=RUN342_NODE5_COMMAND)
        )


if __name__ == "__main__":
    unittest.main()
