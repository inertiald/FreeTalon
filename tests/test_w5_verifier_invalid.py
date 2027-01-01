"""QUEUE W5 (2027-01-01): verifier-invalid clause failures are
UNVERIFIED, not FAILED.

Diagnosis: stewbert/tracking/taskb-run277-mislabel-diagnosis-2027-01-01.md
(raw-artifact read of heldout run 277 at HEAD c709d6d).

Run 277's shipped v3 tree was correct (deterministic grader 17/17,
contract probes 20/20), but PlanStatus was derived from the final
plan version v4. V4's node-5 -- the planner-authored verifier for
contract-C06 -- ran a command that was invalid as authored:

    ./.venv/bin/python -c "import freetalon.notes.server as s;
        srv = s.make_server(); print(type(srv).__name__)"

Its preserved stderr (runs/run-20270101T053845Z-b58eca/nodes/v004/
node-5/stderr.txt) is, verbatim:

    Traceback (most recent call last):
      File "<string>", line 1, in <module>
    TypeError: make_server() missing 1 required positional argument: 'store'

exit_code 1 -> node FAIL -> clause C06 FAILED -> goal verdict
PARTIAL; shipping had restored v3, so loop.py's _partial_restored
exemption (build18 pin) blocked the verdict seam, PARTIAL mapped
straight to PlanStatus.FAILED, and the labeller flagged the run
MISLABELLED.

Fix: a verifying node whose command fails BEFORE exercising the
clause (wrong-arity call, plan-invented module, import/attribute
errors in the verifier itself) marks the clause UNVERIFIED instead
of FAILED. Run 277's shape then ends INCONCLUSIVE (no failed
clause), the seam -- which fires on INCONCLUSIVE regardless of
restore -- probes the shipped v3 tree, and the run can PASS.
Genuine assertion/exit failures from a command that actually ran
still fail the clause, and a tests_pass suite failure is never
verifier-invalid: the suite ran and exercised behaviour.

The fixtures below are built from run 277's preserved record:
node ids, claws, clause declarations and the node-5 command from
plan-v004.json; node-5's measurement from measurements.jsonl
(plan_version 4, node-5: exit_code 1, verdict FAIL, single
exit_code result "exit_code 1 != 0"); its stderr verbatim from
nodes/v004/node-5/stderr.txt; the C06 contract probe ok:true from
version_probe_results["4"].
"""

from __future__ import annotations

import unittest

from freetalon.orchestrator.contract_clauses import clause_states
from freetalon.orchestrator.measure import (
    measure_node,
    measurement_verifier_invalid,
    verifier_invalid_kind,
)
from freetalon.orchestrator.models import PlanNode, PlanStatus

C06 = "contract-C06-server-construction-server-py"
CLAUSES = [{"id": C06, "heading": C06}]

RUN277_NODE5_COMMAND = (
    "cd /home/seeker/freetalon-workspace/tools/heldout/worktrees/"
    "b-c709d6da-run277 && ./.venv/bin/python -c \"import "
    "freetalon.notes.server as s; srv = s.make_server(); "
    "print(type(srv).__name__)\""
)
RUN277_NODE5_STDERR = (
    "Traceback (most recent call last):\n"
    '  File "<string>", line 1, in <module>\n'
    "TypeError: make_server() missing 1 required positional "
    "argument: 'store'\n"
)
RUN277_NODE5_MEASUREMENT = {
    "node_id": "node-5",
    "plan_version": 4,
    "verdict": "FAIL",
    "exit_code": 1,
    "duration_s": 0.212,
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
    "stderr_tail": RUN277_NODE5_STDERR,
}


def _impl_node():
    return PlanNode(
        id="node-1",
        objective="run 277 v4 node-1: implement C06",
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


def _verify_node(measurement, command=RUN277_NODE5_COMMAND):
    return PlanNode(
        id="node-5",
        objective="Verify the server construction and entry point "
        "by importing the package and checking make_server.",
        assigned_claw="bash",
        inputs={
            "clauses": {"implements": [], "verifies": [C06]},
            "command": command,
        },
        criteria=[{"type": "exit_code"}],
        status=PlanStatus.FAILED,
        measurement=measurement,
    )


def _c06_probe_ok():
    return [{"clause_id": C06, "probe": "declared_files", "ok": True, "detail": ""}]


class TestRun277Replay(unittest.TestCase):
    def test_wrong_arity_verifier_marks_clause_unverified_not_failed(self):
        states = clause_states(
            CLAUSES,
            [_impl_node(), _verify_node(dict(RUN277_NODE5_MEASUREMENT))],
            _c06_probe_ok(),
        )
        self.assertEqual(states[C06]["state"], "unverified")
        self.assertTrue(
            any("verifier command invalid as authored" in r for r in states[C06]["reasons"]),
            states[C06]["reasons"],
        )

    def test_genuine_assertion_failure_still_fails_clause(self):
        measurement = dict(RUN277_NODE5_MEASUREMENT)
        measurement["stderr_tail"] = (
            "Traceback (most recent call last):\n"
            '  File "<string>", line 1, in <module>\n'
            "AssertionError: server did not bind the expected port\n"
        )
        states = clause_states(
            CLAUSES, [_impl_node(), _verify_node(measurement)], _c06_probe_ok()
        )
        self.assertEqual(states[C06]["state"], "failed")

    def test_plan_invented_module_marks_clause_unverified(self):
        measurement = dict(RUN277_NODE5_MEASUREMENT)
        measurement["stderr_tail"] = (
            "Traceback (most recent call last):\n"
            '  File "<string>", line 1, in <module>\n'
            "ModuleNotFoundError: No module named "
            "'freetalon.notes.tests'\n"
        )
        states = clause_states(
            CLAUSES, [_impl_node(), _verify_node(measurement)], _c06_probe_ok()
        )
        self.assertEqual(states[C06]["state"], "unverified")

    def test_tests_pass_suite_failure_is_never_verifier_invalid(self):
        # A suite that ran and failed exercised the clause, even
        # when its output contains a TypeError from the work under
        # test: the W5 predicate must not soften it.
        measurement = {
            "node_id": "node-5",
            "verdict": "FAIL",
            "exit_code": 1,
            "results": [
                {
                    "criterion": {"type": "tests_pass", "suite": "tests"},
                    "detail": "suite failed: TypeError: make_server() "
                    "missing 1 required positional argument: 'store'",
                    "measured": True,
                    "passed": False,
                }
            ],
            "stderr_tail": RUN277_NODE5_STDERR,
        }
        node = _verify_node(
            measurement,
            command=(
                "cd /tmp && ./.venv/bin/python -m unittest "
                "tests.test_notes_change_request -v"
            ),
        )
        states = clause_states(CLAUSES, [_impl_node(), node], _c06_probe_ok())
        self.assertEqual(states[C06]["state"], "failed")


class TestPredicate(unittest.TestCase):
    def test_run277_measurement_is_verifier_invalid(self):
        self.assertTrue(measurement_verifier_invalid(RUN277_NODE5_MEASUREMENT))
        self.assertEqual(
            verifier_invalid_kind(RUN277_NODE5_MEASUREMENT), "wrong-arity call"
        )

    def test_assertion_measurement_is_not_verifier_invalid(self):
        measurement = dict(RUN277_NODE5_MEASUREMENT)
        measurement["stderr_tail"] = "AssertionError: expected 200, got 500\n"
        self.assertFalse(measurement_verifier_invalid(measurement))

    def test_no_stderr_no_classification(self):
        measurement = dict(RUN277_NODE5_MEASUREMENT)
        measurement["stderr_tail"] = ""
        self.assertFalse(measurement_verifier_invalid(measurement))

    def test_measure_node_preserves_stderr_tail_for_classification(self):
        node = _verify_node({})
        envelope = {
            "node_id": "node-5",
            "status": "completed",
            "exit_code": 1,
            "duration_s": 0.212,
            "stdout": "",
            "stderr": RUN277_NODE5_STDERR,
            "metrics": {},
            "artifacts": [],
            "error": None,
        }
        measurement = measure_node(node, envelope, "/tmp")
        self.assertEqual(measurement["stderr_tail"], RUN277_NODE5_STDERR)
        self.assertTrue(measurement_verifier_invalid(measurement))


if __name__ == "__main__":
    unittest.main()
