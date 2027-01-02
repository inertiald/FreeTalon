"""Run-347 seam proportionality + declared_files direct repair.

Diagnosis: stewbert/tracking/taskb-run347-diagnosis-2027-01-02.md.
Run 347 at bd3876cc scored 17/17 but ended PlanStatus.FAILED /
blocked: the verdict seam consumed a FAIL from exactly one
``declared_files`` probe (contract-C06, ``freetalon/notes/
__main__.py`` missing -- baseline-pre-existing, no external test
covers it) over a shipped 17/17 tree, and the ``blocked``
classification came from node-5/node-6 verifier branches disjoint
from that seam verdict.

This file is the fail-before replay: it feeds the preserved
run-347 record (tools/heldout/results/b-bd3876cc-run347.json,
kept under freetalon-workspace on seeker7) through the seam over
a COPY of its preserved shipped tree. On the base code the seam
reproduces criteria FAIL / blocked; at this slice's tip it must
resolve PARTIAL naming C06, with the classification exported as
the re-plan stall (``stalled``), never ``blocked`` and never PASS.

Controls: a real external test failure stays FAIL, and a failure
spanning multiple clauses stays FAIL.
"""

from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path

from freetalon.orchestrator.contract_clauses import run_contract_probes
from freetalon.screening.failure_visibility import (
    completion_verdict_for_record,
    verdict_seam_resolution,
)

FIXTURES = Path(__file__).parent / "fixtures"
CLAUSES = json.loads(
    (FIXTURES / "w4_sliceb_clauses.json").read_text(encoding="utf-8")
)
C06 = "contract-C06-server-construction-server-py"
CLEAN_17 = {"total": 17, "passed": 17, "failed_tests": [], "error_tests": []}

PRESERVED_RECORD = Path(
    "/home/seeker/freetalon-workspace/tools/heldout/results/"
    "b-bd3876cc-run347.json"
)
PRESERVED_TREE = Path(
    "/home/seeker/freetalon-workspace/tools/heldout/worktrees/"
    "b-bd3876cc-run347"
)


def _fixture_tree(tmp: str, *, with_main: bool = False) -> Path:
    tree = Path(tmp) / "tree"
    notes = tree / "freetalon" / "notes"
    notes.mkdir(parents=True)
    src = FIXTURES / "w4_sliceb_notes"
    for name in ("__init__.py", "store.py", "server.py"):
        shutil.copy(src / name, notes / name)
    if with_main:
        shutil.copy(src / "__main__.py", notes / "__main__.py")
    return tree


def _run347_record(tree: Path) -> dict:
    """The preserved run-347 record, or its exact synthetic shape."""
    if PRESERVED_RECORD.is_file():
        record = json.loads(PRESERVED_RECORD.read_text(encoding="utf-8"))
    else:
        record = {
            "failure_classification": "blocked",
            "plan_status": "PlanStatus.FAILED",
            "score": dict(CLEAN_17),
        }
    record = dict(record)
    record["shipped_tree_root"] = str(tree)
    return record


def _run347_tree(tmp: str) -> Path:
    """A copy of run 347's shipped tree (never the preserved one)."""
    if (PRESERVED_TREE / "freetalon" / "notes").is_dir():
        tree = Path(tmp) / "tree"
        notes = tree / "freetalon" / "notes"
        notes.mkdir(parents=True)
        for name in ("__init__.py", "store.py", "server.py"):
            shutil.copy(PRESERVED_TREE / "freetalon" / "notes" / name,
                        notes / name)
        return tree
    return _fixture_tree(tmp, with_main=False)


class Run347ReplayTests(unittest.TestCase):
    def test_run347_replay_is_partial_not_failed_blocked(self):
        with tempfile.TemporaryDirectory() as tmp:
            tree = _run347_tree(tmp)
            self.assertFalse((tree / "freetalon/notes/__main__.py").exists())
            result = completion_verdict_for_record(
                _run347_record(tree), clauses=CLAUSES
            )
            self.assertTrue(result["verification_invoked"])
            self.assertEqual(result["criteria_verdict"], "PARTIAL")
            self.assertEqual(result["verdict"], "NOT_COMPLETED")
            self.assertEqual(result["seam_proportionality_clause"], C06)
            self.assertTrue(
                any(C06 in r for r in result["verification_reasons"]),
                result["verification_reasons"],
            )
            # Classification hygiene: blocked (from the disjoint
            # verifier branches) is not consumed; the re-plan
            # stall is named and the original preserved.
            self.assertEqual(result["failure_classification"], "stalled")
            self.assertEqual(
                result["original_failure_classification"], "blocked"
            )

    def test_real_test_failure_stays_fail(self):
        # Control: the same single declared_files probe failure,
        # but the external suite is NOT green -- a genuine FAIL.
        with tempfile.TemporaryDirectory() as tmp:
            tree = _run347_tree(tmp)
            score = {
                "total": 17, "passed": 16,
                "failed_tests": ["test_notes.NotesChangeTests.test_x"],
                "error_tests": [],
            }
            result = verdict_seam_resolution(
                score,
                criteria_verdict="INCONCLUSIVE",
                failure_classification="blocked",
                plan_status="PlanStatus.FAILED",
                shipped_tree_root=tree,
                clauses=CLAUSES,
            )
            self.assertEqual(result["criteria_verdict"], "FAIL")
            self.assertIsNone(result["seam_proportionality_clause"])
            self.assertEqual(result["failure_classification"], "blocked")

    def test_multi_clause_failure_stays_fail(self):
        # Control: failures spanning several clauses (declared
        # store + declared server + __main__) stay FAIL even
        # over a green external score.
        with tempfile.TemporaryDirectory() as tmp:
            tree = Path(tmp) / "tree"
            (tree / "freetalon" / "notes").mkdir(parents=True)
            result = verdict_seam_resolution(
                CLEAN_17,
                criteria_verdict="INCONCLUSIVE",
                failure_classification="blocked",
                plan_status="PlanStatus.FAILED",
                shipped_tree_root=tree,
                clauses=CLAUSES,
            )
            self.assertEqual(result["criteria_verdict"], "FAIL")
            self.assertIsNone(result["seam_proportionality_clause"])


class DeclaredFilesDirectRepairTests(unittest.TestCase):
    def test_deterministic_repair_creates_main_and_c06_goes_green(self):
        from freetalon.orchestrator.contract_clauses import (
            attempt_declared_files_direct_repair,
        )
        with tempfile.TemporaryDirectory() as tmp:
            tree = _fixture_tree(tmp, with_main=False)
            attempts = attempt_declared_files_direct_repair(CLAUSES, tree)
            created = [a for a in attempts if a["status"] == "created"]
            self.assertEqual(
                [a["file"] for a in created],
                ["freetalon/notes/__main__.py"],
            )
            main = tree / "freetalon" / "notes" / "__main__.py"
            self.assertIn("from freetalon.notes.server import main",
                          main.read_text(encoding="utf-8"))
            records = run_contract_probes(CLAUSES, tree)
            c06 = [r for r in records if r["clause_id"] == C06]
            self.assertTrue(c06 and all(r["ok"] for r in c06), c06)

    def test_direct_repair_obligation_creates_missing_declared_file(self):
        from freetalon.orchestrator.planning.content_fill import (
            execute_direct_repair_obligation,
        )
        with tempfile.TemporaryDirectory() as tmp:
            tree = _fixture_tree(tmp, with_main=False)
            record = {
                "clause_id": C06,
                "probe": "declared_files",
                "ok": False,
                "detail": "declared files missing: "
                          "freetalon/notes/__main__.py",
            }
            outcome = execute_direct_repair_obligation(
                defect_id=f"{C06}::declared_files",
                record=record,
                target="freetalon/notes/__main__.py",
                repo_root=tree,
                goal_text=None,
            )
            self.assertEqual(outcome["status"], "patched", outcome)
            self.assertTrue(outcome["changed"])
            self.assertTrue(
                (tree / "freetalon/notes/__main__.py").is_file()
            )

    def test_non_mechanical_missing_file_is_declined_not_guessed(self):
        from freetalon.orchestrator.contract_clauses import (
            attempt_declared_files_direct_repair,
        )
        with tempfile.TemporaryDirectory() as tmp:
            tree = _fixture_tree(tmp, with_main=True)
            clauses = [{
                "id": "contract-X-store",
                "declared_files": ["freetalon/notes/store.py"],
            }]
            (tree / "freetalon" / "notes" / "store.py").unlink()
            attempts = attempt_declared_files_direct_repair(clauses, tree)
            self.assertEqual(len(attempts), 1)
            self.assertEqual(attempts[0]["status"], "declined")
            self.assertFalse(
                (tree / "freetalon" / "notes" / "store.py").exists()
            )


if __name__ == "__main__":
    unittest.main()
