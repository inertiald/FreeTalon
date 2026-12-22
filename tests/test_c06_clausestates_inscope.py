"""QUEUE M re-scope (2026-12-22): clause_states probe-green branch
must judge its blocking-verifier set over IN-SCOPE executing
verifiers only.

Run 99 at e9f2afc (run-20261222T194228Z-7ad7d2): plan-v003's C06
(contract-C06-server-construction-server-py) had exactly one
verifies-node, node-5 -- the full-suite gate node
(`python -m unittest discover -s tests ...`). Node-5 FAILED by
timeout (900.102s, summary.md). V3 probes were 17/17 green and
freetalon/notes/__main__.py was present (trees/v003.json), yet C06
read "unverified": the probe-green branch in clause_states blocked
on `executing_verify_ids and not any_verify_passed`, built from ALL
verify ids, so the out-of-scope full-suite node blocked probe-only
verification. That contradicts the build #27 rule applied in the
same function: a full-suite node's failure is out-of-scope evidence
for any single clause (all_verify_failed already runs over
in_scope_verify_ids, which exclude full-suite nodes).

Fix: the probe-green branch runs over in-scope executing verifiers
only, mirroring the build #27 in-scope computation. #162's veto and
#90's PASS-conversion are untouched and regression-tested by their
own suites (tests/test_backlog_162.py, tests/test_planstatus_fix90.py),
which the fleet gate runs in full.

The replay below is constructed from run 99's preserved record:
node ids, claws, clause declarations and commands from
plan-v003.json; final statuses/verdicts from summary.md (v3:
node-1..node-4 PASS/COMPLETED, node-5 FAIL/FAILED); probe outcome
17 green of 17 from version_outcomes.json, distributed over the
ten clauses the v3 nodes declare.
"""

from __future__ import annotations

import unittest

from freetalon.orchestrator.contract_clauses import clause_states
from freetalon.orchestrator.models import PlanNode, PlanStatus

C01 = "contract-C01-record-fields"
C02 = "contract-C02-clock-seam"
C03 = "contract-C03-store-api-store-py-and-exceptions"
C04 = "contract-C04-persistence"
C05 = "contract-C05-http-api-server-py"
C06 = "contract-C06-server-construction-server-py"
CR01 = "change-request-C01-1-tags-on-notes"
CR02 = "change-request-C02-2-filtered-listing"
CR03 = "change-request-C03-3-bulk-create"
CR04 = "change-request-C04-4-what-does-not-change"
ALL_CLAUSES = [CR01, CR02, CR03, CR04, C01, C02, C03, C04, C05, C06]
CLAUSES = [{"id": cid, "heading": cid} for cid in ALL_CLAUSES]

FULL_SUITE_CMD = (
    "cd /home/seeker/freetalon-workspace/tools/heldout/worktrees/"
    "b-e9f2afcd-run99 && ./.venv/bin/python -m unittest discover "
    "-s tests -p 'test_*.py' 2>&1 | tail -30"
)
SCOPED_CMD = (
    "cd /home/seeker/freetalon-workspace/tools/heldout/worktrees/"
    "b-e9f2afcd-run99 && ./.venv/bin/python -m unittest "
    "tests.test_notes_change_request -v 2>&1 | tail -60"
)


def _node(node_id, claw, implements, verifies, status, command=None):
    inputs = {"clauses": {"implements": list(implements),
                          "verifies": list(verifies)}}
    if claw == "scaffold":
        inputs["file_path"] = "freetalon/notes/__main__.py"
        inputs["content"] = "# impl\n"
        criteria = [{"type": "file_exists",
                     "path": "freetalon/notes/__main__.py"}]
    else:
        inputs["command"] = command or SCOPED_CMD
        criteria = [{"type": "exit_code", "equals": 0}]
    return PlanNode(
        id=node_id, objective=f"run 99 v3 {node_id}", assigned_claw=claw,
        inputs=inputs, criteria=criteria, status=status,
        measurement=(
            {"verdict": "FAIL"} if status == PlanStatus.FAILED
            else {"verdict": "PASS"} if status == PlanStatus.COMPLETED
            else {}
        ),
    )


def _run99_v3_nodes():
    """plan-v003.json declarations + summary.md final statuses."""
    return [
        _node("node-1", "scaffold", [C06], [], PlanStatus.COMPLETED),
        _node("node-2", "bash", [], [C05], PlanStatus.COMPLETED,
              command=(
                  "cd /home/seeker/freetalon-workspace/tools/heldout/"
                  "worktrees/b-e9f2afcd-run99 && ./.venv/bin/python "
                  "-m unittest tests.test_notes_change_request."
                  "TestHTTPAPI.test_baseline_delete_note -v 2>&1 | tail -40"
              )),
        _node("node-3", "scaffold", [C05, CR04], [C05],
              PlanStatus.COMPLETED),
        _node("node-4", "bash", [CR01, CR02, CR03],
              [CR01, CR02, CR03, CR04, C01, C02, C03, C04, C05],
              PlanStatus.COMPLETED),
        # node-5: the full-suite gate; FAILED by 900.102s timeout.
        # C06's ONLY verifies-node in v3.
        _node("node-5", "bash", [], ALL_CLAUSES, PlanStatus.FAILED,
              command=FULL_SUITE_CMD),
    ]


def _run99_probes():
    """17 probe records, all green (version_outcomes.json v3:
    probe_green 17, probe_total 17)."""
    plan = [
        (CR01, "notes_behavior"), (CR01, "declared_files"),
        (CR02, "notes_behavior"), (CR02, "declared_files"),
        (CR03, "notes_behavior"), (CR03, "declared_files"),
        (CR04, "notes_behavior"),
        (C01, "notes_behavior"), (C02, "notes_behavior"),
        (C03, "notes_behavior"), (C03, "declared_files"),
        (C04, "notes_behavior"), (C04, "declared_files"),
        (C05, "notes_behavior"), (C05, "declared_files"),
        (C05, "method_surface"),
        (C06, "declared_files"),
    ]
    assert len(plan) == 17
    return [
        {"clause_id": cid, "probe": name, "ok": True, "detail": ""}
        for cid, name in plan
    ]


class TestRun99Replay(unittest.TestCase):
    def test_c06_verified_despite_full_suite_timeout(self):
        states = clause_states(CLAUSES, _run99_v3_nodes(), _run99_probes())
        self.assertEqual(states[C06]["state"], "verified", states[C06])

    def test_other_clauses_still_verified(self):
        # Every other clause had a second, passing verifier (node-4);
        # their states must not change.
        states = clause_states(CLAUSES, _run99_v3_nodes(), _run99_probes())
        for cid in ALL_CLAUSES:
            self.assertEqual(states[cid]["state"], "verified", states[cid])


class TestInScopeVerifierStillBlocks(unittest.TestCase):
    def test_exclusive_in_scope_failure_fails_clause(self):
        # Counter-test: an IN-SCOPE executing verifier that ran and
        # failed (clause-exclusive, #162 veto) still fails the
        # clause even with probes green and a passing sibling.
        nodes = [
            _node("node-1", "scaffold", [C06], [], PlanStatus.COMPLETED),
            _node("node-x", "bash", [], [C06], PlanStatus.FAILED),
            _node("node-y", "bash", [], [C06], PlanStatus.COMPLETED),
        ]
        probes = [{"clause_id": C06, "probe": "declared_files",
                   "ok": True, "detail": ""}]
        states = clause_states([{"id": C06, "heading": C06}], nodes, probes)
        self.assertEqual(states[C06]["state"], "failed", states[C06])

    def test_in_scope_verifier_not_passed_blocks(self):
        # An in-scope executing verifier that has not passed (not
        # run yet) still caps the clause at unverified.
        nodes = [
            _node("node-1", "scaffold", [C06], [], PlanStatus.COMPLETED),
            _node("node-x", "bash", [], [C06], PlanStatus.DRAFT),
        ]
        probes = [{"clause_id": C06, "probe": "declared_files",
                   "ok": True, "detail": ""}]
        states = clause_states([{"id": C06, "heading": C06}], nodes, probes)
        self.assertEqual(states[C06]["state"], "unverified", states[C06])
        self.assertIn("verification node has not passed",
                      states[C06]["reasons"])

    def test_full_suite_pass_does_not_excuse_in_scope_pending(self):
        # The in-scope set, not the global pass set, judges: a
        # passing full-suite node beside a pending in-scope verifier
        # does not verify the clause.
        nodes = [
            _node("node-1", "scaffold", [C06], [], PlanStatus.COMPLETED),
            _node("node-5", "bash", [], [C06], PlanStatus.COMPLETED,
                  command=FULL_SUITE_CMD),
            _node("node-x", "bash", [], [C06], PlanStatus.DRAFT),
        ]
        probes = [{"clause_id": C06, "probe": "declared_files",
                   "ok": True, "detail": ""}]
        states = clause_states([{"id": C06, "heading": C06}], nodes, probes)
        self.assertEqual(states[C06]["state"], "unverified", states[C06])


if __name__ == "__main__":
    unittest.main()
