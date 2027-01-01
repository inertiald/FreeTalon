"""Hermetic unit tests for the holdout clause-judge scorer (BOARD.md §6 INTAKE)."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from freetalon.screening.failure_visibility import (
    COMPLETION_COMPLETED,
    COMPLETION_NOT_COMPLETED,
    VERDICT_STATE_VERIFIED,
    verdict_seam_resolution,
)
from freetalon.screening.holdout import (
    ClauseScoreResult,
    build_report,
    format_clause_score_markdown,
    score_clause_states,
    score_probe_results,
    score_run_record,
    score_tree_clauses,
)
from freetalon.screening.holdout.clause_scorer import (
    VERDICT_FAIL,
    VERDICT_INCONCLUSIVE,
    VERDICT_PASS,
    main as scorer_main,
)


def _c1_clauses(count: int = 12) -> list[dict[str, str]]:
    return [
        {"id": f"C{i:02d}-clause-{i}", "heading": f"Clause {i}"}
        for i in range(1, count + 1)
    ]


class ClauseJudgeScorerTests(unittest.TestCase):
    def test_twelve_clause_c1_full_pass(self) -> None:
        clauses = _c1_clauses(12)
        states = {
            c["id"]: {"state": "verified", "reasons": [], "verify_nodes": ["n-verify"]}
            for c in clauses
        }
        probes = [{"clause_id": c["id"], "ok": True} for c in clauses]
        res = score_clause_states(clauses, states, probe_results=probes)
        self.assertIsInstance(res, ClauseScoreResult)
        self.assertEqual(res.total, 12)
        self.assertEqual(res.passed, 12)
        self.assertEqual(res.waived, 0)
        self.assertEqual(res.failed, 0)
        self.assertEqual(res.unverified, 0)
        self.assertEqual(res.criteria_verdict, VERDICT_PASS)
        self.assertEqual(res.score_str, "12/12")
        self.assertEqual(res.passed_fraction, 1.0)
        self.assertEqual(res.failed_clause_ids, [])
        self.assertEqual(res.unverified_clause_ids, [])

    def test_partial_failure_preserves_passed_count_and_fails_verdict(self) -> None:
        clauses = _c1_clauses(12)
        states = {
            c["id"]: {"state": "verified", "reasons": []}
            for c in clauses[:10]
        }
        states["C11-clause-11"] = {"state": "failed", "reasons": ["probe 405 missing"]}
        states["C12-clause-12"] = {"state": "failed", "reasons": ["verifier failed"]}
        res = score_clause_states(clauses, states)
        self.assertEqual(res.total, 12)
        self.assertEqual(res.passed, 10)
        self.assertEqual(res.failed, 2)
        self.assertEqual(res.criteria_verdict, VERDICT_FAIL)
        self.assertEqual(res.score_str, "10/12")
        self.assertEqual(res.failed_clause_ids, ["C11-clause-11", "C12-clause-12"])

    def test_missing_or_unverified_clause_is_inconclusive_never_pass(self) -> None:
        clauses = _c1_clauses(12)
        # Only 11 clauses present in states; C12 is missing.
        states = {c["id"]: {"state": "verified", "reasons": []} for c in clauses[:11]}
        res = score_clause_states(clauses, states)
        self.assertEqual(res.passed, 11)
        self.assertEqual(res.unverified, 1)
        self.assertEqual(res.criteria_verdict, VERDICT_INCONCLUSIVE)
        self.assertEqual(res.unverified_clause_ids, ["C12-clause-12"])

    def test_waived_clause_is_non_blocking_and_tracked_separately(self) -> None:
        clauses = _c1_clauses(12)
        states = {c["id"]: {"state": "verified", "reasons": []} for c in clauses[:11]}
        states["C12-clause-12"] = {"state": "waived", "reasons": ["out of scope"]}
        res = score_clause_states(clauses, states)
        self.assertEqual(res.passed, 11)
        self.assertEqual(res.waived, 1)
        self.assertEqual(res.failed, 0)
        self.assertEqual(res.unverified, 0)
        self.assertEqual(res.criteria_verdict, VERDICT_PASS)
        self.assertEqual(res.score_str, "11+1w/12")

    def test_empty_clause_list_is_inconclusive(self) -> None:
        res = score_clause_states([], {})
        self.assertEqual(res.total, 0)
        self.assertEqual(res.criteria_verdict, VERDICT_INCONCLUSIVE)

    def test_score_probe_results_multi_probe_and_unprobed(self) -> None:
        clauses = _c1_clauses(3)
        probes = [
            {"clause_id": "C01-clause-1", "ok": True},
            {"clause_id": "C02-clause-2", "ok": True},
            {"clause_id": "C02-clause-2", "ok": False, "detail": "bad status code"},
            # C03 has zero probes
        ]
        res = score_probe_results(clauses, probes)
        self.assertEqual(res.passed, 1)
        self.assertEqual(res.failed, 1)
        self.assertEqual(res.unverified, 1)
        self.assertEqual(res.criteria_verdict, VERDICT_FAIL)
        self.assertEqual(res.clauses[1].probe_count, 2)
        self.assertEqual(res.clauses[1].probe_passed, 1)
        self.assertEqual(res.clauses[1].probe_failed, 1)

        # Remove C02 failure -> C03 unprobed still holds verdict at INCONCLUSIVE
        res2 = score_probe_results(clauses, [probes[0], probes[1]])
        self.assertEqual(res2.passed, 2)
        self.assertEqual(res2.unverified, 1)
        self.assertEqual(res2.criteria_verdict, VERDICT_INCONCLUSIVE)

    def test_score_tree_clauses_success_and_error_handling(self) -> None:
        clauses = _c1_clauses(2)
        with tempfile.TemporaryDirectory() as tmp:
            ok_res = score_tree_clauses(
                clauses,
                tmp,
                probe_runner=lambda cls, _root: [
                    {"clause_id": c["id"], "ok": True} for c in cls
                ],
            )
            self.assertEqual(ok_res.criteria_verdict, VERDICT_PASS)
            self.assertEqual(ok_res.source, "tree_probes")

            def _boom(_cls, _root):
                raise RuntimeError("probe harness exploded")

            err_res = score_tree_clauses(clauses, tmp, probe_runner=_boom)
            self.assertEqual(err_res.criteria_verdict, VERDICT_INCONCLUSIVE)
            self.assertEqual(err_res.unverified, 2)
            self.assertTrue(any("RuntimeError" in r for r in err_res.reasons))

    def test_verdict_seam_resolution_integration(self) -> None:
        clauses = _c1_clauses(12)
        with tempfile.TemporaryDirectory() as tmp:
            def _vpass(root: str) -> dict:
                scored = score_tree_clauses(
                    clauses,
                    root,
                    probe_runner=lambda cls, _r: [
                        {"clause_id": c["id"], "ok": True} for c in cls
                    ],
                )
                return scored.to_verification_result()

            gate = verdict_seam_resolution(
                {"passed": 17, "total": 17, "failed_tests": [], "error_tests": []},
                criteria_verdict="INCONCLUSIVE",
                failure_classification="timeout_retries_exhausted",
                plan_status="PlanStatus.FAILED",
                shipped_tree_root=tmp,
                verification_pass=_vpass,
            )
            self.assertEqual(gate["verdict"], COMPLETION_COMPLETED)
            self.assertEqual(gate["verdict_state"], VERDICT_STATE_VERIFIED)
            self.assertEqual(gate["criteria_verdict"], VERDICT_PASS)

            # Failing clause keeps completion withheld even with 17/17 suite.
            def _vfail(root: str) -> dict:
                scored = score_tree_clauses(
                    clauses,
                    root,
                    probe_runner=lambda cls, _r: [
                        {"clause_id": c["id"], "ok": i != 0}
                        for i, c in enumerate(cls)
                    ],
                )
                return scored.to_verification_result()

            gate_fail = verdict_seam_resolution(
                {"passed": 17, "total": 17, "failed_tests": [], "error_tests": []},
                criteria_verdict="INCONCLUSIVE",
                failure_classification="timeout_retries_exhausted",
                plan_status="PlanStatus.COMPLETED",
                shipped_tree_root=tmp,
                verification_pass=_vfail,
            )
            self.assertEqual(gate_fail["verdict"], COMPLETION_NOT_COMPLETED)
            self.assertEqual(gate_fail["criteria_verdict"], VERDICT_FAIL)

    def test_score_run_record_excludes_plan_status(self) -> None:
        clauses = _c1_clauses(4)
        # Even if plan_status says COMPLETED, missing evidence stays INCONCLUSIVE.
        record = {"plan_status": "PlanStatus.COMPLETED", "clauses": clauses}
        res = score_run_record(record)
        self.assertEqual(res.criteria_verdict, VERDICT_INCONCLUSIVE)
        self.assertEqual(res.unverified, 4)

        # With probe_results populated, scores cleanly.
        record["probe_results"] = [{"clause_id": c["id"], "ok": True} for c in clauses]
        res2 = score_run_record(record)
        self.assertEqual(res2.criteria_verdict, VERDICT_PASS)
        self.assertEqual(res2.passed, 4)

    def test_report_integration_and_cli(self) -> None:
        clauses = _c1_clauses(3)
        scored = score_probe_results(
            clauses,
            [
                {"clause_id": "C01-clause-1", "ok": True},
                {"clause_id": "C02-clause-2", "ok": True},
                {"clause_id": "C03-clause-3", "ok": False, "detail": "missing route"},
            ],
        )
        # Without clause_score -> legacy report has no Clause-judge scores section
        legacy_md = build_report(
            [
                {
                    "task": "c1",
                    "plan_status": "COMPLETED",
                    "score": {"passed": 10, "total": 10},
                    "holdout": {"task_id": "c1", "variant": "base"},
                }
            ]
        )
        self.assertNotIn("## Clause-judge scores", legacy_md)

        # With clause_score -> section rendered
        md = build_report(
            [
                {
                    "task": "c1",
                    "plan_status": "COMPLETED",
                    "score": {"passed": 10, "total": 10},
                    "holdout": {
                        "task_id": "c1",
                        "variant": "base",
                        "clause_score": scored.to_dict(),
                    },
                }
            ]
        )
        self.assertIn("## Clause-judge scores", md)
        self.assertIn("| c1 | base | 2/3 | FAIL | C03-clause-3 | - |", md)
        self.assertIn("Clause-Judge Score: 2/3 (FAIL)", format_clause_score_markdown(scored))

        # CLI JSON + Markdown exit codes
        with tempfile.TemporaryDirectory() as tmp:
            rec_path = Path(tmp) / "run.json"
            rec_path.write_text(
                json.dumps(
                    {
                        "clauses": clauses,
                        "probe_results": [
                            {"clause_id": c["id"], "ok": True} for c in clauses
                        ],
                    }
                ),
                encoding="utf-8",
            )
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = scorer_main(["--record", str(rec_path), "--format", "json"])
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["criteria_verdict"], VERDICT_PASS)
            self.assertEqual(payload["passed"], 3)


if __name__ == "__main__":
    unittest.main()
