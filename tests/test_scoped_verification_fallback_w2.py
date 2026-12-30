"""QUEUE W W2 scoped verification fallback (2026-12-29).

Shape: a clause's in-scope executing verifier times out. The
timed-out verifier produces NO evidence (verdict layer,
2026-12-27): it cannot fail the clause. But before this slice it
also BLOCKED the clause's own scoped evidence -- green contract
probes could not settle the clause while an in-scope executing
verifier had not passed, so the clause stayed unverified forever
in that version and PASS was blocked with no fallback path.

Fallback law pinned here: when every non-passing in-scope
executing verifier is timed-out-only, the clause's passing
contract probes (its deterministic, clause-scoped checks) settle
the clause as verified, with the fallback named in the reasons.
Preserved exactly: a timed-out verifier still cannot FAIL a
clause; a clause with no passing probes stays unverified (#96 --
PASS still requires real scoped evidence, never a waiver); a
real (non-timeout) verifier failure still fails the clause; a
non-timed-out verifier that has not passed still blocks.
"""
from __future__ import annotations
import unittest
from freetalon.orchestrator.contract_clauses import clause_states
from freetalon.orchestrator.models import PlanNode, PlanStatus

CLAUSES = [{"id": "C01-alpha", "heading": "Alpha"}]
TIMEOUT_MEASUREMENT = {
    "verdict": "FAIL",
    "results": [{"criterion": {"type": "tests_pass"}, "passed": False,
                 "measured": True, "detail": "test suite timed out after 900.0s",
                 "timed_out": True}],
}
REAL_FAILURE_MEASUREMENT = {
    "verdict": "FAIL",
    "results": [{"criterion": {"type": "tests_pass"}, "passed": False,
                 "measured": True, "detail": "suite failed: FAILED (failures=1)"}],
}
def _verify(nid, status, measurement=None, command="python -m unittest tests.test_alpha"):
    n = PlanNode(id=nid, objective="verify", assigned_claw="bash",
                 inputs={"command": command, "clauses": {"implements": [], "verifies": ["C01-alpha"]}},
                 criteria=[{"type": "tests_pass"}])
    n.status = status
    if measurement is not None:
        n.measurement = measurement
    return n
def _impl():
    n = PlanNode(id="node-impl", objective="work", assigned_claw="bash",
                 inputs={"command": "true", "clauses": {"implements": ["C01-alpha"], "verifies": []}},
                 criteria=[{"type": "exit_code"}])
    n.status = PlanStatus.COMPLETED
    n.measurement = {"verdict": "PASS", "results": []}
    return n
GREEN = [{"clause_id": "C01-alpha", "probe": "declared_files", "ok": True}]
RED = [{"clause_id": "C01-alpha", "probe": "declared_files", "ok": False, "detail": "missing"}]

class ScopedFallbackTests(unittest.TestCase):
    def test_timed_out_verifier_green_probes_verify_via_fallback(self):
        nodes = [_impl(), _verify("node-verify", PlanStatus.FAILED, TIMEOUT_MEASUREMENT)]
        st = clause_states(CLAUSES, nodes, GREEN)["C01-alpha"]
        self.assertEqual(st["state"], "verified")
        self.assertTrue(any("scoped verification fallback" in r for r in st["reasons"]), st["reasons"])
    def test_timed_out_verifier_no_probes_stays_unverified_not_failed(self):
        nodes = [_impl(), _verify("node-verify", PlanStatus.FAILED, TIMEOUT_MEASUREMENT)]
        st = clause_states(CLAUSES, nodes, [])["C01-alpha"]
        self.assertEqual(st["state"], "unverified")
    def test_timed_out_verifier_failing_probe_still_failed(self):
        nodes = [_impl(), _verify("node-verify", PlanStatus.FAILED, TIMEOUT_MEASUREMENT)]
        st = clause_states(CLAUSES, nodes, RED)["C01-alpha"]
        self.assertEqual(st["state"], "failed")
    def test_real_failure_verifier_green_probes_still_failed(self):
        nodes = [_impl(), _verify("node-verify", PlanStatus.FAILED, REAL_FAILURE_MEASUREMENT)]
        st = clause_states(CLAUSES, nodes, GREEN)["C01-alpha"]
        self.assertEqual(st["state"], "failed")
    def test_unfinished_verifier_still_blocks_green_probes(self):
        nodes = [_impl(), _verify("node-verify", PlanStatus.FAILED, TIMEOUT_MEASUREMENT),
                 _verify("node-verify-2", PlanStatus.RUNNING)]
        st = clause_states(CLAUSES, nodes, GREEN)["C01-alpha"]
        self.assertEqual(st["state"], "unverified")
    def test_passing_verifier_verifies_without_fallback_reason(self):
        v = _verify("node-verify", PlanStatus.COMPLETED, {"verdict": "PASS", "results": []})
        st = clause_states(CLAUSES, [_impl(), v], GREEN)["C01-alpha"]
        self.assertEqual(st["state"], "verified")
        self.assertFalse(any("scoped verification fallback" in r for r in st["reasons"]))

if __name__ == "__main__":
    unittest.main()
