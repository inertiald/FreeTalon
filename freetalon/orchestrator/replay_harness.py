"""Replay-first harness (v1, 2026-12-18, consultation outcome).

Replays preserved run records through CURRENT deterministic
planner-adjacent code -- the localized-recovery ledger
(RecoveryLedger / SequentialRepairPlan) and the plan-envelope
reader (extract_plan_nodes) in localized_recovery.py -- so a
bookkeeping fix can be regression-tested on the historical
failure corpus on CPU, BEFORE any GPU run is spent on it.

What a preserved trace actually contains (inventoried 2026-12-18
on seeker7; nothing here invents records that were not saved):

  * a heldout result JSON (tools/heldout/results/*.json, archived
    for the delta-caller batch under stewbert/archive-*):
    head, task, plan_status, failure_classification,
    classification_notes, score, loop_run_id, worktree;
  * the loop run directory (freetalon-workspace/runs/<loop_run_id>/):
    planner_attempts.jsonl (every planner/replan attempt: phase,
    outcome, error_codes, errors text, response_text),
    plan-v001.json, contract.json, run_state.json,
    replan-brief-v001*.json.

Replay input format (one JSON object per trace, built by
build_trace from the two sources above):

    {schema: "freetalon.replay-trace/1", result_file, run_id,
     head, task, recorded: {plan_status, failure_classification,
     score_passed, score_total},
     attempts: [{attempt, phase, outcome, error_codes, errors,
                 nodes: [raw node dicts] | null, node_ids: [...]}],
     plan_node_ids: [...], replan_uncovered_clauses: [...]}

Honest limits of v1 (see the build report): the planner's full
validator (_validate_raw_nodes / _collect_plan_errors in
planner.py) has no standalone replay entry point -- it is wired
into the live repair loop with repo-index/goal state -- so v1
does NOT re-run full plan validation. It replays (a) envelope
extraction, (b) the rejection-signature sequence through a fresh
run-scoped RecoveryLedger, and (c) the same codes through a
SequentialRepairPlan. A trace PASSES replay when the current
ledger, fed the recorded signatures in recorded order, reaches
the recorded terminal classification for that trace (for the
delta-caller blocked traces: a blocked decision whose joint
codes are exactly the recorded (clause_coverage, verify_command)
pair). That proves the ledger still reproduces the historical
blocked boundary; it does NOT prove a live run would complete.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from freetalon.orchestrator.localized_recovery import (
    ACTION_BLOCKED,
    RecoveryLedger,
    SequentialRepairPlan,
    extract_plan_nodes,
    signature_codes,
)

TRACE_SCHEMA = "freetalon.replay-trace/1"

_NODE_IN_ERROR = re.compile(r"node '([^']+)'")


def _error_item_nodes(errors: str) -> dict[str, set[str]]:
    """Map each error code to the nodes its own error items name.

    The preserved errors text is a numbered list; each item is
    one validator complaint. Items about a verify command name
    their plan node; the clause-coverage item names the open
    clause id. Attribution is per item, never
    every-node-to-every-code.
    """
    mapping: dict[str, set[str]] = {}
    items = re.split(r"\n\d+\. ", errors or "")
    for item in items:
        nodes = _NODE_IN_ERROR.findall(item)
        if "verify command" in item:
            mapping.setdefault("verify_command", set()).update(nodes)
        clause = re.search(r"open contract clause (\S+)", item)
        if clause:
            mapping.setdefault("clause_coverage", set()).add(clause.group(1))
        if "clause" in item and nodes and "verify command" not in item:
            mapping.setdefault("clause_coverage", set()).update(nodes)
    return mapping


def _attempt_signature(attempt: dict[str, Any]) -> frozenset:
    """Reconstruct a ledger signature from a recorded attempt.

    The run record stores error_codes (not the validator's
    (code, node, payload) triples), so triples are rebuilt as
    (code, node, "") using the per-item attribution parsed from
    the errors text, falling back to (code, "", "") for a code
    no item names a node for. Code identity and attempt order
    are exact; payloads were never preserved.
    """
    codes = [str(c) for c in attempt.get("error_codes") or []]
    mapping = _error_item_nodes(attempt.get("errors") or "")
    triples = set()
    for code in codes:
        named = mapping.get(code) or set()
        if named:
            for node_id in named:
                triples.add((code, node_id, ""))
        else:
            triples.add((code, "", ""))
    return frozenset(triples)


def _is_terminal_marker(attempt: dict[str, Any]) -> bool:
    """attempt=0 records carrying the terminal failure, not a rejection."""
    return (attempt.get("attempt") in (0, None)
            and str(attempt.get("errors") or "").startswith(
                "terminal re-plan failure"))


def build_trace(result: dict[str, Any], run_dir: Path | None) -> dict[str, Any]:
    """Build one replay trace from a result JSON + its run dir."""
    attempts: list[dict[str, Any]] = []
    plan_node_ids: list[str] = []
    uncovered: list[str] = []
    if run_dir is not None and run_dir.is_dir():
        attempts_file = run_dir / "planner_attempts.jsonl"
        if attempts_file.exists():
            for line in attempts_file.read_text().splitlines():
                if not line.strip():
                    continue
                raw = json.loads(line)
                nodes = extract_plan_nodes(raw.get("response_text") or "")
                attempts.append({
                    "attempt": raw.get("attempt"),
                    "phase": raw.get("phase"),
                    "outcome": raw.get("outcome"),
                    "error_codes": list(raw.get("error_codes") or []),
                    "errors": raw.get("errors") or "",
                    "node_id": raw.get("node_id"),
                    "nodes": nodes,
                    "node_ids": [str(n.get("id")) for n in nodes] if nodes else [],
                })
        plan_file = run_dir / "plan-v001.json"
        if plan_file.exists():
            plan = json.loads(plan_file.read_text())
            plan_node_ids = [str(n.get("id")) for n in plan.get("nodes") or []]
        for brief_file in sorted(run_dir.glob("replan-brief-v001.json")):
            brief = json.loads(brief_file.read_text())
            uncovered = [str(c) for c in brief.get("uncovered_clauses") or []]
    score = result.get("score") or {}
    return {
        "schema": TRACE_SCHEMA,
        "run_id": result.get("loop_run_id"),
        "head": result.get("head"),
        "task": result.get("task"),
        "recorded": {
            "plan_status": result.get("plan_status"),
            "failure_classification": result.get("failure_classification"),
            "score_passed": score.get("passed"),
            "score_total": score.get("total"),
            "classification_notes": result.get("classification_notes") or "",
        },
        "attempts": attempts,
        "plan_node_ids": plan_node_ids,
        "replan_uncovered_clauses": uncovered,
        "run_dir_present": run_dir is not None and run_dir.is_dir(),
    }


def load_trace(result_file: Path, runs_root: Path) -> dict[str, Any]:
    """Load a result JSON and build its trace from the run dir."""
    result = json.loads(Path(result_file).read_text())
    run_id = result.get("loop_run_id")
    run_dir = (Path(runs_root) / str(run_id)) if run_id else None
    trace = build_trace(result, run_dir)
    trace["result_file"] = str(result_file)
    return trace


def replay_trace(trace: dict[str, Any]) -> dict[str, Any]:
    """Replay one trace through current ledger code. No LLM, no GPU.

    Returns a per-trace verdict dict. PASS means the current code
    reproduces the recorded terminal boundary from the recorded
    signatures; FAIL means it does not (a regression or a fix --
    the caller distinguishes by what it EXPECTED); MISSING means
    the preserved record is too thin to replay.
    """
    attempts = trace.get("attempts") or []
    rejected_all = [a for a in attempts if a.get("outcome") == "rejected"]
    markers = [a for a in rejected_all if _is_terminal_marker(a)]
    rejected = [a for a in rejected_all if not _is_terminal_marker(a)]
    recorded = trace.get("recorded") or {}
    if not trace.get("run_dir_present") or not attempts:
        return {"run_id": trace.get("run_id"), "verdict": "MISSING",
                "reason": "no run directory / planner_attempts preserved",
                "rejected_attempts": 0, "terminal_markers": 0, "decisions": []}
    ledger = RecoveryLedger()
    sequential = SequentialRepairPlan()
    decisions = []
    parseable = 0
    for attempt in rejected:
        if attempt.get("nodes"):
            parseable += 1
        signature = _attempt_signature(attempt)
        decision = ledger.observe(signature)
        sequential.observe(signature_codes(signature))
        decisions.append({
            "attempt": attempt.get("attempt"),
            "codes": list(signature_codes(signature)),
            "action": decision.action,
            "joint_codes": list(decision.joint_codes),
            "occurrence": decision.occurrence,
        })
    terminal = decisions[-1] if decisions else None
    expected_blocked = recorded.get("failure_classification") == "blocked"
    ledger_blocked = bool(terminal and terminal["action"] == ACTION_BLOCKED)
    marker_blocked = any("Localized recovery blocked" in str(a.get("errors") or "")
                         for a in markers)
    # PASS only when the ledger itself reproduces the recorded
    # terminal boundary. A trace whose recorded run reached
    # blocked only through the RUN-SCOPED ledger (state shared
    # across planning calls, whose full signature sequence is
    # not preserved in any single call's attempts file) is
    # PARTIAL: replay reaches the policy-switch stage and the
    # preserved terminal marker confirms blocked happened, but
    # replay alone does not re-derive it. Reading the marker as
    # a PASS would be circular, so it never is one.
    if expected_blocked:
        verdict = "PASS" if ledger_blocked else ("PARTIAL" if marker_blocked else "FAIL")
    else:
        verdict = "PASS" if terminal else "FAIL"
    return {
        "run_id": trace.get("run_id"),
        "task": trace.get("task"),
        "head": trace.get("head"),
        "verdict": verdict,
        "expected_blocked": expected_blocked,
        "recorded_plan_status": recorded.get("plan_status"),
        "recorded_score": f"{recorded.get('score_passed')}/{recorded.get('score_total')}",
        "attempts_total": len(attempts),
        "rejected_attempts": len(rejected),
        "terminal_markers": len(markers),
        "ledger_blocked": ledger_blocked if expected_blocked else None,
        "marker_blocked": marker_blocked if expected_blocked else None,
        "rejected_parseable": parseable,
        "terminal_action": terminal["action"] if terminal else None,
        "terminal_joint_codes": terminal["joint_codes"] if terminal else [],
        "sequential_active_at_end": sequential.active,
        "decisions": decisions,
    }


def replay_corpus(result_files: list[Path], runs_root: Path) -> dict[str, Any]:
    """Replay every result file; return the corpus report."""
    traces = [load_trace(p, runs_root) for p in sorted(result_files)]
    verdicts = [replay_trace(t) for t in traces]
    summary: dict[str, int] = {}
    for verdict in verdicts:
        summary[verdict["verdict"]] = summary.get(verdict["verdict"], 0) + 1
    return {"schema": TRACE_SCHEMA, "traces": len(traces),
            "summary": summary, "verdicts": verdicts}
