"""Failure visibility for held-out exam run records.

The per-run result JSON written by the exam drivers
(``tools/heldout/_heldout_common.write_run_record``) has always
carried ``failure_classification`` / ``classification_notes`` keys,
but the driver hard-coded both to ``None`` -- they were filled in
by hand after inspection, per the preregistration. A run could
therefore score 17/17 with zero failed/errored tests yet end
``PlanStatus.FAILED`` and the result JSON said nothing about why:
the reason lived only in the audit artifacts (batch at 59257df,
runs 5-6: the planner-generated test harness created an HTTP
server via ``make_server(...)`` but never started it, the 120s
isolated-test node timed out twice, the judge escalated
``timeout_retries_exhausted``, the goal verdict came back
INCONCLUSIVE, and the driver mapped that to PlanStatus.FAILED).

This module derives the two fields mechanically from the loop
outcome the driver already has in hand -- plan status, goal
verdict/detail, escalation, judge decision history, and the
external score -- so a FAILED-despite-passing record is legible
to any consumer of the JSON. Visibility only: nothing here
changes planner, repair, judge, or scoring behaviour.

Classification precedence (first match wins):

1. ``blocked`` -- any escalation / decision / detail text
   naming a localized-recovery blocked closure ("Localized
   recovery blocked", "blocked: re-planner failed", or a
   ``cause="blocked"`` evidence shape). Checked before the
   timeout class: a timeout conversion in an early version's
   decision history is historical, while a blocked closure is
   the terminal outcome of the run (0342cd9 batch, 2026-12-18).
2. ``timeout_retries_exhausted`` -- any escalation / decision /
   detail text naming that judge failure class, or its reason
   text ("timed-out nodes exhausted their retries"). This is
   checked before the later stall / budget classes because a
   converted timeout escalation is the root cause of the
   stall that ends such a run (59257df runs 5-6).
3. ``test-failure`` -- the external score itself reports failed
   or errored tests.
4. ``judge-inconclusive`` -- the goal verdict is INCONCLUSIVE
   with no timeout evidence and no failing tests.
5. Any other known judge failure class named in the outcome
   (``replan_budget_spent``, ``stalled``, ``wall_clock``,
   ``missing_tool``, ``unmeasurable``, ``environment``,
   ``plan_state``).
6. ``plan-failed`` -- a FAILED/INCONCLUSIVE plan with no more
   specific evidence available.

COMPLETED plans keep the historical shape exactly -- both
fields ``None`` -- ONLY while their external score is clean
(BACKLOG #96, fix A): a COMPLETED plan whose score carries
failed or errored tests is classified ``test-failure`` with
notes naming the count and the tests, so the discordance is
machine-visible in every record instead of structurally
indistinguishable from a clean COMPLETED (r2-03 at a5adc2f:
score 1/7, plan COMPLETED, classification None).

Fix C lives here too: ``label_flag_for_record`` returns
``"MISLABELLED"`` for exactly that discordant shape so report
generators flag the row instead of silently absorbing it.
"""

from __future__ import annotations

from typing import Any, Iterable, Optional

# Judge failure classes (freetalon/orchestrator/judge.py) that may
# surface in an escalation string, a decision-history reason, or a
# goal detail. Ordered only for deterministic scanning; the
# timeout class is handled explicitly before this list.
KNOWN_FAILURE_CLASSES = (
    "blocked",
    "timeout_retries_exhausted",
    "replan_budget_spent",
    "stalled",
    "wall_clock",
    "missing_tool",
    "unmeasurable",
    "environment",
    "plan_state",
)

_BLOCKED_TEXT_MARKERS = (
    "localized recovery blocked",
    "blocked: re-planner failed",
    'cause="blocked"',
    "cause='blocked'",
)

_TIMEOUT_TEXT_MARKERS = (
    "timeout_retries_exhausted",
    "timed-out nodes exhausted their retries",
    "timed out nodes exhausted their retries",
)

LABEL_FLAG_MISLABELLED = "MISLABELLED"

FAILURE_CLASSIFICATION_BLOCKED = "blocked"
FAILURE_CLASSIFICATION_TIMEOUT = "timeout_retries_exhausted"
FAILURE_CLASSIFICATION_TEST_FAILURE = "test-failure"
FAILURE_CLASSIFICATION_JUDGE_INCONCLUSIVE = "judge-inconclusive"
FAILURE_CLASSIFICATION_PLAN_FAILED = "plan-failed"

_NOTES_CAP = 300


def _status_name(plan_status: Any) -> str:
    text = str(plan_status or "")
    # PlanStatus.FAILED -> FAILED; a bare enum formats the same way.
    return text.rsplit(".", 1)[-1].strip().upper()


def _outcome_texts(
    escalation: Optional[str],
    goal_detail: Optional[str],
    decision_history: Optional[Iterable[dict[str, Any]]],
) -> list[str]:
    texts: list[str] = []
    for value in (escalation, goal_detail):
        if value:
            texts.append(str(value))
    for entry in decision_history or ():
        if isinstance(entry, dict):
            for key in ("failure_class", "reason", "decision"):
                value = entry.get(key)
                if value:
                    texts.append(str(value))
        elif entry:
            texts.append(str(entry))
    return texts


def failure_record_fragment(
    plan_status: Any,
    *,
    goal_verdict: Optional[str] = None,
    goal_detail: Optional[str] = None,
    escalation: Optional[str] = None,
    decision_history: Optional[Iterable[dict[str, Any]]] = None,
    score: Optional[dict[str, Any]] = None,
) -> dict[str, Optional[str]]:
    """What a run record should carry about why a plan failed.

    Returns ``{"failure_classification": ..., "classification_notes":
    ...}``. Both values are ``None`` unless the plan status is
    FAILED or the goal verdict is INCONCLUSIVE, preserving the
    historical record shape for completed runs.
    """
    status = _status_name(plan_status)
    verdict = str(goal_verdict or "").strip().upper()
    score = score or {}
    failed_tests = list(score.get("failed_tests") or ())
    error_tests = list(score.get("error_tests") or ())

    # BACKLOG #96 fix A: a COMPLETED plan whose external score
    # carries failed/errored tests is NOT the historical clean
    # shape -- classify it test-failure and name the evidence.
    # plan_status itself is untouched (it is the loop's label);
    # this makes the label/score discordance machine-visible.
    if status == "COMPLETED" and (failed_tests or error_tests):
        bad = failed_tests + error_tests
        notes = (
            f"plan COMPLETED but external score reports "
            f"{len(failed_tests)} failed, {len(error_tests)} errored "
            f"test(s): {', '.join(str(t) for t in bad)}"
        )
        if len(notes) > _NOTES_CAP:
            notes = notes[: _NOTES_CAP - 1].rstrip() + "…"
        return {
            "failure_classification": FAILURE_CLASSIFICATION_TEST_FAILURE,
            "classification_notes": notes,
        }

    failed_plan = status == "FAILED" or verdict == "INCONCLUSIVE"
    if not failed_plan:
        return {"failure_classification": None, "classification_notes": None}

    texts = _outcome_texts(escalation, goal_detail, decision_history)
    joined = "\n".join(texts).lower()

    if any(marker in joined for marker in _BLOCKED_TEXT_MARKERS) or any(
        text.strip().lower() == FAILURE_CLASSIFICATION_BLOCKED for text in texts
    ):
        classification = FAILURE_CLASSIFICATION_BLOCKED
    elif any(marker in joined for marker in _TIMEOUT_TEXT_MARKERS):
        classification = FAILURE_CLASSIFICATION_TIMEOUT
    elif failed_tests or error_tests:
        classification = FAILURE_CLASSIFICATION_TEST_FAILURE
    elif verdict == "INCONCLUSIVE":
        classification = FAILURE_CLASSIFICATION_JUDGE_INCONCLUSIVE
    else:
        classification = FAILURE_CLASSIFICATION_PLAN_FAILED
        for known in KNOWN_FAILURE_CLASSES:
            if known in joined:
                classification = known
                break

    notes = ""
    for candidate in (goal_detail, escalation):
        if candidate:
            notes = str(candidate).strip()
            break
    if not notes:
        for entry in decision_history or ():
            if isinstance(entry, dict) and entry.get("reason"):
                notes = str(entry["reason"]).strip()
    if not notes:
        notes = f"plan status {status or 'unknown'}; goal verdict {verdict or 'unknown'}"
    if len(notes) > _NOTES_CAP:
        notes = notes[: _NOTES_CAP - 1].rstrip() + "…"
    return {"failure_classification": classification, "classification_notes": notes}


def label_flag_for_record(
    plan_status: Any,
    score: Optional[dict[str, Any]] = None,
) -> Optional[str]:
    """Report-layer flag (BACKLOG #96, fix C).

    Returns ``"MISLABELLED"`` when a record's plan label says
    COMPLETED while its external score is below full (any failed
    or errored test, or passed < total when both are reported);
    ``None`` otherwise. Report generators print this flag on the
    record's row so aggregates never silently absorb a sub-full
    COMPLETED.
    """
    if _status_name(plan_status) != "COMPLETED":
        return None
    score = score or {}
    if score.get("failed_tests") or score.get("error_tests"):
        return LABEL_FLAG_MISLABELLED
    total = score.get("total")
    passed = score.get("passed")
    if (
        isinstance(total, int)
        and isinstance(passed, int)
        and total > 0
        and passed < total
    ):
        return LABEL_FLAG_MISLABELLED
    return None


# ── Deterministic completion gate (meeting decision 2026-12-20) ──
#
# Until now the only completion label a run record carried was the
# plan's own PlanStatus, with the discordance against the external
# score merely flagged (label_flag_for_record, fix C). Consumers
# still had to read PlanStatus as the verdict, so a fused label
# could stand as a completion: run 31 at 346a73a was labelled
# COMPLETED on a 16/17 external score with one errored test, its
# goal verdict PASS -- the label and the criteria agreed with each
# other and both disagreed with the suite.
#
# completion_gate is the verdict seam, separated from PlanStatus:
# a run is COMPLETED only when BOTH independent evidence channels
# stand green --
#
# (a) the real suite result: an external score exists, ran at
#     least one test, reports passed == total, and carries no
#     failed or errored tests; and
# (b) criteria agreement: the criteria verdict (goal verdict /
#     clause accounting, as judged outside the plan's own status)
#     is exactly PASS.
#
# The plan's self-reported status is EXCLUDED as evidence: it is
# accepted only so callers can hand over a whole record, and it is
# never read. The same suite + criteria inputs produce the same
# verdict whatever label the plan gave itself. Missing evidence
# is not agreement: no score, or no criteria verdict, is
# NOT_COMPLETED with the gap named in the reasons.

COMPLETION_COMPLETED = "COMPLETED"
COMPLETION_NOT_COMPLETED = "NOT_COMPLETED"


def _suite_green(score: Optional[dict[str, Any]]) -> tuple[bool, list[str]]:
    if not isinstance(score, dict) or not score:
        return False, ["no external suite result recorded"]
    reasons: list[str] = []
    failed = list(score.get("failed_tests") or ())
    errored = list(score.get("error_tests") or ())
    total = score.get("total")
    passed = score.get("passed")
    if failed:
        reasons.append(f"suite reports {len(failed)} failed test(s)")
    if errored:
        reasons.append(f"suite reports {len(errored)} errored test(s)")
    if not isinstance(total, int) or isinstance(total, bool) or total <= 0:
        reasons.append("suite result has no positive test total")
    elif not isinstance(passed, int) or isinstance(passed, bool):
        reasons.append("suite result has no passed count")
    elif passed != total:
        reasons.append(f"suite passed {passed}/{total}, not full")
    return not reasons, reasons


def completion_gate(
    score: Optional[dict[str, Any]] = None,
    *,
    criteria_verdict: Optional[str] = None,
    plan_status: Any = None,
) -> dict[str, Any]:
    """The deterministic completion verdict for one run.

    ``plan_status`` is accepted for record-shaped call sites and
    deliberately never read: the plan's self-reported COMPLETED is
    not evidence. Returns a dict with ``verdict`` (COMPLETED only
    when the suite is fully green AND the criteria verdict is
    PASS), the two channel booleans, and the reasons completion
    was withheld (empty when COMPLETED).
    """
    del plan_status  # excluded as evidence, by construction
    suite_ok, reasons = _suite_green(score)
    criteria = str(criteria_verdict or "").strip().upper()
    criteria_ok = criteria == "PASS"
    if not criteria:
        reasons.append("no criteria verdict recorded")
    elif not criteria_ok:
        reasons.append(f"criteria verdict is {criteria}, not PASS")
    verdict = (
        COMPLETION_COMPLETED if (suite_ok and criteria_ok)
        else COMPLETION_NOT_COMPLETED
    )
    return {
        "verdict": verdict,
        "suite_ok": suite_ok,
        "criteria_ok": criteria_ok,
        "reasons": reasons,
    }


def completion_verdict_for_record(record: dict[str, Any]) -> dict[str, Any]:
    """Apply :func:`completion_gate` to one exam run record.

    Reads the record's external ``score`` and its preserved
    ``criteria_verdict`` / ``goal_verdict`` (whichever the record
    carries; absence is named, never filled from plan_status).
    """
    criteria = record.get("criteria_verdict") or record.get("goal_verdict")
    return completion_gate(
        record.get("score"),
        criteria_verdict=criteria,
        plan_status=record.get("plan_status"),
    )
