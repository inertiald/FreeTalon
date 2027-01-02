"""W7 (run 342): assert-hasattr verifier-invalid is UNVERIFIED, not FAILED.

Diagnosis: stewbert/tracking/taskb-run342-diagnosis-2027-01-02.md
Run 342 v5 node-1 (C06-exclusive verifier) ran a `python -c`
snippet asserting `hasattr(s, 'Handler')` -- a name the contract
never requires (the module names it `_Handler`). The assert fails
with a bare AssertionError, only frame `<string>` line 1, matching
neither W5's interpreter-error patterns nor W6's suite predicate,
so C06 was read FAILED over a 17/17 shipped tree.
Fix: bare AssertionError + `<string>` frame + node command that is
a `python -c` snippet containing `assert hasattr(` -> verifier-
invalid (kind below), clause UNVERIFIED. Controls: bare
AssertionError without `assert hasattr(`, or from a non-`-c`
command, still fails; product-code errors still fail; W5/W6
fixtures unchanged (their own files, in the neighbour run).
Fixtures from run 342's preserved record: node-1 command and
C06-only verifies from plan-v005.json; its v5 measurement from
measurements.jsonl (exit_code 1, single exit_code result,
stderr_tail verbatim); C06 probe ok:true.
"""
from __future__ import annotations
import unittest
from freetalon.orchestrator.contract_clauses import clause_states
from freetalon.orchestrator.measure import (
    measurement_verifier_invalid, measurement_verifier_invalid_for_node,
    verifier_invalid_kind, verifier_invalid_kind_for_node)
from freetalon.orchestrator.models import PlanNode, PlanStatus

C06 = "contract-C06-server-construction-server-py"
CLAUSES = [{"id": C06, "heading": C06}]
KIND = "attribute asserted but does not exist (assert hasattr)"
CMD = ("cd /home/seeker/freetalon-workspace/tools/heldout/worktrees/"
       "b-bd3876cc-run342 && ./.venv/bin/python -c \"import "
       "freetalon.notes.server as s; assert hasattr(s, 'make_server'); "
       "assert hasattr(s, 'Handler'); assert hasattr(s, '__main__') "
       "or True; print('OK')\"")
STDERR = ("Traceback (most recent call last):\n"
          '  File "<string>", line 1, in <module>\nAssertionError\n')
MEASUREMENT = {"node_id": "node-1", "plan_version": 5, "verdict": "FAIL",
    "exit_code": 1, "duration_s": 0.204, "envelope_status": "completed",
    "metrics": {}, "stderr_tail": STDERR,
    "results": [{"criterion": {"type": "exit_code"}, "detail": "exit_code 1 != 0",
                 "measured": True, "passed": False}]}

def _impl():
    return PlanNode(id="node-0", objective="implement C06", assigned_claw="scaffold",
        inputs={"clauses": {"implements": [C06], "verifies": []},
                "file_path": "freetalon/notes/server.py", "content": "# impl\n"},
        criteria=[{"type": "file_exists", "path": "freetalon/notes/server.py"}],
        status=PlanStatus.COMPLETED, measurement={"verdict": "PASS", "results": []})

def _verify(m, command=CMD):
    return PlanNode(id="node-1", objective="Verify C06", assigned_claw="bash",
        inputs={"clauses": {"implements": [], "verifies": [C06]}, "command": command},
        criteria=[{"type": "exit_code"}], status=PlanStatus.FAILED, measurement=m)

def _probe():
    return [{"clause_id": C06, "probe": "declared_files", "ok": True, "detail": ""}]

def _state(m, command=CMD):
    return clause_states(CLAUSES, [_impl(), _verify(m, command)], _probe())[C06]

class TestRun342Replay(unittest.TestCase):
    def test_assert_hasattr_marks_clause_unverified_not_failed(self):
        st = _state(dict(MEASUREMENT))
        self.assertEqual(st["state"], "unverified", st)
        self.assertTrue(any("verifier command invalid as authored" in r and KIND in r
                            for r in st["reasons"]), st["reasons"])

    def test_genuine_bare_assertion_without_hasattr_still_fails(self):
        cmd = ("./.venv/bin/python -c \"import freetalon.notes.server as s; "
               "assert s.make_server is not None; print('OK')\"")
        m = dict(MEASUREMENT)
        self.assertEqual(_state(m, cmd)["state"], "failed")
        self.assertFalse(measurement_verifier_invalid(m, command=cmd))

    def test_bare_assertion_from_non_dash_c_command_still_fails(self):
        cmd = "python3 check_server.py  # assert hasattr(s, 'Handler')"
        m = dict(MEASUREMENT)
        self.assertEqual(_state(m, cmd)["state"], "failed")
        self.assertFalse(measurement_verifier_invalid(m, command=cmd))

    def test_bare_assertion_with_message_still_fails(self):
        m = dict(MEASUREMENT)
        m["stderr_tail"] = STDERR.replace("AssertionError\n", "AssertionError: x\n")
        self.assertEqual(_state(m)["state"], "failed")

    def test_product_code_error_still_fails(self):
        m = dict(MEASUREMENT)
        m["stderr_tail"] = ("Traceback (most recent call last):\n"
            '  File "freetalon/notes/server.py", line 201, in make_server\n'
            "    return Handler()\nNameError: name 'Handler' is not defined\n")
        self.assertEqual(_state(m)["state"], "failed")
        self.assertFalse(measurement_verifier_invalid(m, command=CMD))

    def test_extra_frame_beyond_string_still_fails(self):
        m = dict(MEASUREMENT)
        m["stderr_tail"] = ("Traceback (most recent call last):\n"
            '  File "<string>", line 1, in <module>\n'
            '  File "freetalon/notes/server.py", line 10, in <module>\n'
            "AssertionError\n")
        self.assertFalse(measurement_verifier_invalid(m, command=CMD))

class TestPredicate(unittest.TestCase):
    def test_run342_is_verifier_invalid_for_node(self):
        self.assertTrue(measurement_verifier_invalid_for_node(MEASUREMENT, CMD))
        self.assertEqual(verifier_invalid_kind_for_node(MEASUREMENT, CMD), KIND)
        self.assertEqual(verifier_invalid_kind(MEASUREMENT, command=CMD), KIND)

    def test_without_command_bare_assertion_not_verifier_invalid(self):
        # The command condition is the fix: pattern-only W5 callers
        # must not swallow bare assertions.
        self.assertFalse(measurement_verifier_invalid(MEASUREMENT))
        self.assertIsNone(verifier_invalid_kind(MEASUREMENT))

    def test_tests_pass_failure_never_verifier_invalid(self):
        m = {"node_id": "node-1", "verdict": "FAIL", "exit_code": 1,
             "results": [{"criterion": {"type": "tests_pass", "suite": "tests"},
                          "detail": "suite failed", "measured": True, "passed": False}],
             "stderr_tail": STDERR}
        self.assertFalse(measurement_verifier_invalid(m, command=CMD))

    def test_no_stderr_no_classification(self):
        m = dict(MEASUREMENT); m["stderr_tail"] = ""
        self.assertFalse(measurement_verifier_invalid(m, command=CMD))

if __name__ == "__main__":
    unittest.main()
