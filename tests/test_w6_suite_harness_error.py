"""W6 (run 326): suite-harness errors are UNVERIFIED, not FAILED.

Diagnosis: stewbert/tracking/taskb-run326-mislabel-diagnosis-2027-01-01.md
Run 326 v4 node-5 ran a valid unittest suite (42 tests, 41 pass);
the sole error was a bug in the generated test helper at line 276:
`resp.read` bound-method truthiness parsed a correct 204 empty
body, raising JSONDecodeError. Clause accounting attributed it to
C06 (exclusive verifier) -> PARTIAL -> FAILED over a 17/17 tree.
Fix: measurement_suite_harness_error -> clause UNVERIFIED ->
INCONCLUSIVE -> seam re-probes shipped tree.
Controls: product-code JSONDecodeError still FAILED; genuine
AssertionError still FAILED; run-277 W5 fixtures unchanged.
"""
from __future__ import annotations
import unittest
from freetalon.orchestrator.contract_clauses import clause_states
from freetalon.orchestrator.measure import measurement_suite_harness_error, suite_harness_error_kind, measurement_verifier_invalid
from freetalon.orchestrator.models import PlanNode, PlanStatus

C06 = "contract-C06-server-construction-server-py"
CLAUSES = [{"id": C06, "heading": C06}]
CMD = "./.venv/bin/python -m unittest tests.test_notes_change_request -v"

RUN326_STDERR_TAIL = (
    "test_baseline_delete_note (tests.test_notes_change_request.TestHTTPAPI.test_baseline_delete_note) ... ERROR\n"
    "\n"
    "======================================================================\n"
    "ERROR: test_baseline_delete_note (tests.test_notes_change_request.TestHTTPAPI.test_baseline_delete_note)\n"
    "----------------------------------------------------------------------\n"
    "Traceback (most recent call last):\n"
    '  File "/home/seeker/freetalon-workspace/tools/heldout/worktrees/b-556f8a31-run326/tests/test_notes_change_request.py", line 355, in test_baseline_delete_note\n'
    '    status, _ = self._request("DELETE", f"/notes/{note_id}")\n'
    '  File "/home/seeker/freetalon-workspace/tools/heldout/worktrees/b-556f8a31-run326/tests/test_notes_change_request.py", line 276, in _request\n'
    "    return resp.status, json.loads(resp.read().decode()) if resp.read else None\n"
    '  File "/usr/lib/python3.12/json/__init__.py", line 346, in loads\n'
    "    return _default_decoder.decode(s)\n"
    '  File "/usr/lib/python3.12/json/decoder.py", line 337, in decode\n'
    "    obj, end = self.raw_decode(s, idx=_w(s, 0).end())\n"
    '  File "/usr/lib/python3.12/json/decoder.py", line 355, in raw_decode\n'
    '    raise JSONDecodeError("Expecting value", s, err.value) from None\n'
    "json.decoder.JSONDecodeError: Expecting value: line 1 column 1 (char 0)\n"
    "\n"
    "----------------------------------------------------------------------\n"
    "Ran 42 tests in 7.572s\n"
    "\n"
    "FAILED (errors=1)\n"
)
RUN326_MEASUREMENT = {
    "node_id": "node-5", "plan_version": 4, "verdict": "FAIL", "exit_code": 1,
    "duration_s": 7.774, "envelope_status": "completed", "metrics": {},
    "results": [{"criterion": {"type": "exit_code"}, "detail": "exit_code 1 != 0", "measured": True, "passed": False}],
    "stderr_tail": RUN326_STDERR_TAIL,
}

def _impl_node():
    return PlanNode(id="node-1", objective="implement C06", assigned_claw="scaffold",
        inputs={"clauses": {"implements": [C06], "verifies": []}, "file_path": "freetalon/notes/server.py", "content": "# impl\n"},
        criteria=[{"type": "file_exists", "path": "freetalon/notes/server.py"}],
        status=PlanStatus.COMPLETED, measurement={"verdict": "PASS", "results": []})

def _verify_node(measurement, command=CMD):
    return PlanNode(id="node-5", objective="Verify C06 via suite", assigned_claw="bash",
        inputs={"clauses": {"implements": [], "verifies": [C06]}, "command": command},
        criteria=[{"type": "exit_code"}], status=PlanStatus.FAILED, measurement=measurement)

def _probe_ok():
    return [{"clause_id": C06, "probe": "declared_files", "ok": True, "detail": ""}]

class TestRun326Replay(unittest.TestCase):
    def test_harness_error_marks_clause_unverified_not_failed(self):
        states = clause_states(CLAUSES, [_impl_node(), _verify_node(dict(RUN326_MEASUREMENT))], _probe_ok())
        # Note: probe branch may verify when verifiers produce no evidence?
        # W5 shape asserts unverified; harness node is not failed, but
        # clause_states probe logic: in-scope executing verifier has not
        # passed and is not timed-out, so it blocks -> unverified.
        self.assertEqual(states[C06]["state"], "unverified", states[C06])
        self.assertTrue(any("suite harness error" in r for r in states[C06]["reasons"]), states[C06]["reasons"])

    def test_genuine_assertion_failure_still_fails_clause(self):
        m = dict(RUN326_MEASUREMENT)
        m["stderr_tail"] = (
            "======================================================================\n"
            "FAIL: test_baseline_delete_note (tests.test_notes_change_request.TestHTTPAPI.test_baseline_delete_note)\n"
            "----------------------------------------------------------------------\n"
            "Traceback (most recent call last):\n"
            '  File "/x/tests/test_notes_change_request.py", line 355, in test_baseline_delete_note\n'
            "    self.assertEqual(status, 204)\n"
            "AssertionError: 500 != 204\n"
            "\n----------------------------------------------------------------------\n"
            "Ran 42 tests in 7.5s\n\nFAILED (failures=1)\n"
        )
        self.assertFalse(measurement_suite_harness_error(m))
        states = clause_states(CLAUSES, [_impl_node(), _verify_node(m)], _probe_ok())
        self.assertEqual(states[C06]["state"], "failed", states[C06])

    def test_product_code_jsondecodeerror_still_fails_clause(self):
        m = dict(RUN326_MEASUREMENT)
        m["stderr_tail"] = (
            "======================================================================\n"
            "ERROR: test_baseline_delete_note (tests.test_notes_change_request.TestHTTPAPI.test_baseline_delete_note)\n"
            "----------------------------------------------------------------------\n"
            "Traceback (most recent call last):\n"
            '  File "/x/tests/test_notes_change_request.py", line 355, in test_baseline_delete_note\n'
            '    status, _ = self._request("DELETE", "/notes/note-000001")\n'
            '  File "/x/freetalon/notes/server.py", line 120, in handle_delete\n'
            "    return json.loads(body)\n"
            '  File "/usr/lib/python3.12/json/__init__.py", line 346, in loads\n'
            "    return _default_decoder.decode(s)\n"
            '  File "/usr/lib/python3.12/json/decoder.py", line 355, in raw_decode\n'
            '    raise JSONDecodeError("Expecting value", s, err.value) from None\n'
            "json.decoder.JSONDecodeError: Expecting value: line 1 column 1 (char 0)\n"
            "\n----------------------------------------------------------------------\n"
            "Ran 42 tests in 7.5s\n\nFAILED (errors=1)\n"
        )
        self.assertFalse(measurement_suite_harness_error(m))
        states = clause_states(CLAUSES, [_impl_node(), _verify_node(m)], _probe_ok())
        self.assertEqual(states[C06]["state"], "failed", states[C06])

    def test_mixed_failures_and_errors_not_harness(self):
        m = dict(RUN326_MEASUREMENT)
        m["stderr_tail"] = RUN326_STDERR_TAIL.replace("FAILED (errors=1)", "FAILED (failures=1, errors=1)")
        self.assertFalse(measurement_suite_harness_error(m))

    def test_all_tests_errored_not_harness_via_block_count_mismatch(self):
        # errors count must match detailed blocks; a truncated/other shape is not classified
        m = dict(RUN326_MEASUREMENT)
        m["stderr_tail"] = RUN326_STDERR_TAIL.replace("FAILED (errors=1)", "FAILED (errors=42)")
        self.assertFalse(measurement_suite_harness_error(m))

class TestPredicate(unittest.TestCase):
    def test_run326_measurement_is_harness_error(self):
        self.assertTrue(measurement_suite_harness_error(RUN326_MEASUREMENT))
        self.assertEqual(suite_harness_error_kind(RUN326_MEASUREMENT), "JSONDecodeError on empty body")
        self.assertFalse(measurement_verifier_invalid(RUN326_MEASUREMENT))

    def test_no_stderr_no_classification(self):
        m = dict(RUN326_MEASUREMENT); m["stderr_tail"] = ""
        self.assertFalse(measurement_suite_harness_error(m))

    def test_passing_measurement_not_harness(self):
        m = dict(RUN326_MEASUREMENT); m["results"] = [{"criterion": {"type": "exit_code"}, "detail": "ok", "measured": True, "passed": True}]
        self.assertFalse(measurement_suite_harness_error(m))

    def test_run277_w5_shape_not_harness_error(self):
        # W5 fixture: wrong-arity TypeError, no suite run -> not harness, still verifier-invalid
        m = {"node_id": "node-5", "verdict": "FAIL", "exit_code": 1,
             "results": [{"criterion": {"type": "exit_code"}, "detail": "exit_code 1 != 0", "measured": True, "passed": False}],
             "stderr_tail": "Traceback (most recent call last):\n  File \"<string>\", line 1, in <module>\nTypeError: make_server() missing 1 required positional argument: 'store'\n"}
        self.assertFalse(measurement_suite_harness_error(m))
        self.assertTrue(measurement_verifier_invalid(m))

if __name__ == "__main__":
    unittest.main()
