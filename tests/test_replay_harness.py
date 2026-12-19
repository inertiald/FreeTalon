"""Replay harness v1 (2026-12-18): trace building + ledger replay.

Fixtures are hand-built in the exact shapes the run store and
the heldout scorer preserve on disk (planner_attempts.jsonl
records and result JSONs), so the tests run anywhere; the live
corpus replay itself is scripts/replay_harness.py against the
on-box archive.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from freetalon.orchestrator.replay_harness import (
    build_trace,
    load_trace,
    replay_trace,
)


def _attempt(attempt, outcome, codes, nodes_json=None):
    return {
        "attempt": attempt, "phase": "replan_skeleton",
        "outcome": outcome, "error_codes": codes,
        "errors": ("node 'step_5' verify command invokes pytest"
                   if codes else ""),
        "node_id": None,
        "response_text": nodes_json or "",
    }


def _run_dir(tmp: Path, attempts) -> Path:
    run_dir = tmp / "run-x"
    run_dir.mkdir()
    (run_dir / "planner_attempts.jsonl").write_text(
        "\n".join(json.dumps(a) for a in attempts) + "\n")
    (run_dir / "plan-v001.json").write_text(json.dumps(
        {"nodes": [{"id": "node-1"}, {"id": "node-5"}]}))
    (run_dir / "replan-brief-v001.json").write_text(json.dumps(
        {"uncovered_clauses": ["C04-4-what-does-not-change"]}))
    return run_dir


_BLOCKED_RESULT = {
    "loop_run_id": "run-x", "head": "f9ec625", "task": "b",
    "plan_status": "PlanStatus.FAILED",
    "failure_classification": "blocked",
    "classification_notes": "blocked: (clause_coverage, verify_command)",
    "score": {"passed": 17, "total": 17},
}

_NODES = json.dumps({"nodes": [{"id": "step_5", "objective": "verify"}]})


class ReplayHarnessTests(unittest.TestCase):
    def test_blocked_oscillation_reproduces(self):
        # A/B/A/B then A again: the recorded delta-caller shape.
        sig_a = ["clause_coverage", "verify_command"]
        sig_b = ["verify_command"]
        attempts = [
            _attempt(1, "rejected", sig_a, _NODES),
            _attempt(2, "rejected", sig_b, _NODES),
            _attempt(3, "rejected", sig_a, _NODES),
            _attempt(4, "rejected", sig_b, _NODES),
            _attempt(5, "rejected", sig_a, _NODES),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            trace = build_trace(_BLOCKED_RESULT, _run_dir(Path(tmp), attempts))
        verdict = replay_trace(trace)
        self.assertEqual(verdict["verdict"], "PASS")
        self.assertEqual(verdict["terminal_action"], "blocked")
        self.assertEqual(verdict["rejected_attempts"], 5)
        self.assertEqual(verdict["rejected_parseable"], 5)
        self.assertEqual(trace["plan_node_ids"], ["node-1", "node-5"])
        self.assertEqual(trace["replan_uncovered_clauses"],
                         ["C04-4-what-does-not-change"])

    def test_single_rejection_does_not_reproduce_blocked(self):
        attempts = [_attempt(1, "rejected",
                             ["clause_coverage", "verify_command"], _NODES)]
        with tempfile.TemporaryDirectory() as tmp:
            trace = build_trace(_BLOCKED_RESULT, _run_dir(Path(tmp), attempts))
        verdict = replay_trace(trace)
        self.assertEqual(verdict["verdict"], "FAIL")
        self.assertEqual(verdict["terminal_action"], "localized_repair")

    def test_terminal_marker_is_evidence_not_a_rejection(self):
        marker = {"attempt": 0, "phase": "replan_skeleton",
                  "outcome": "rejected", "error_codes": [],
                  "errors": ("terminal re-plan failure: Localized "
                             "recovery blocked: the rejection "
                             "(clause_coverage, verify_command) returned"),
                  "node_id": None, "response_text": ""}
        attempts = [_attempt(1, "rejected",
                             ["clause_coverage", "verify_command"], _NODES),
                    marker]
        with tempfile.TemporaryDirectory() as tmp:
            trace = build_trace(_BLOCKED_RESULT, _run_dir(Path(tmp), attempts))
        verdict = replay_trace(trace)
        self.assertEqual(verdict["verdict"], "PARTIAL")
        self.assertEqual(verdict["rejected_attempts"], 1)
        self.assertEqual(verdict["terminal_markers"], 1)
        self.assertTrue(verdict["marker_blocked"])
        self.assertFalse(verdict["ledger_blocked"])

    def test_missing_run_dir_is_missing_not_fail(self):
        trace = build_trace(_BLOCKED_RESULT, None)
        verdict = replay_trace(trace)
        self.assertEqual(verdict["verdict"], "MISSING")

    def test_load_trace_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            result_file = root / "r.json"
            result_file.write_text(json.dumps(_BLOCKED_RESULT))
            runs_root = root / "runs"
            runs_root.mkdir()
            run_dir = _run_dir(root, [_attempt(1, "accepted", [], _NODES)])
            run_dir.rename(runs_root / "run-x")
            trace = load_trace(result_file, runs_root)
        self.assertTrue(trace["run_dir_present"])
        self.assertEqual(trace["attempts"][0]["node_ids"], ["step_5"])


if __name__ == "__main__":
    unittest.main()
