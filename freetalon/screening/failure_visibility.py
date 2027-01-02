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

from pathlib import Path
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
FAILURE_CLASSIFICATION_REPLAN_BUDGET_SPENT = "replan_budget_spent"
FAILURE_CLASSIFICATION_TIMEOUT = "timeout_retries_exhausted"
FAILURE_CLASSIFICATION_TEST_FAILURE = "test-failure"
FAILURE_CLASSIFICATION_JUDGE_INCONCLUSIVE = "judge-inconclusive"
FAILURE_CLASSIFICATION_PLAN_FAILED = "plan-failed"
FAILURE_CLASSIFICATION_STALLED = "stalled"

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

    failed_plan = (
        status in ("FAILED", "INCONCLUSIVE") or verdict == "INCONCLUSIVE"
    )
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
    """Report-layer flag (BACKLOG #96, fix C; symmetric 2026-12-27).

    Returns ``"MISLABELLED"`` for either divergence between the
    plan label and the deterministic external score:

    - COMPLETED while the score is below full (any failed or
      errored test, or passed < total when both are reported);
    - FAILED while the score is full (passed == total > 0, no
      failed or errored tests).

    The second direction was unflagged by construction while
    the H3 holdout measured it four times (17/17 and 22/22
    trees stamped FAILED); the design requires both directions
    counted. INCONCLUSIVE at full score is not a divergence:
    it claims no verdict. Report generators print this flag on
    the record's row so aggregates never silently absorb
    either shape. The three numbers — completions, checks,
    verdict — stay separate; this flag only names discordance.
    """
    status = _status_name(plan_status)
    score = score or {}
    total = score.get("total")
    passed = score.get("passed")
    full = (
        isinstance(total, int)
        and not isinstance(total, bool)
        and isinstance(passed, int)
        and not isinstance(passed, bool)
        and total > 0
        and passed == total
        and not score.get("failed_tests")
        and not score.get("error_tests")
    )
    if status == "FAILED" and full:
        return LABEL_FLAG_MISLABELLED
    if status != "COMPLETED":
        return None
    if score.get("failed_tests") or score.get("error_tests"):
        return LABEL_FLAG_MISLABELLED
    if (
        isinstance(total, int)
        and not isinstance(total, bool)
        and isinstance(passed, int)
        and not isinstance(passed, bool)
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


def completion_verdict_for_record(
    record: dict[str, Any],
    *,
    clauses: Optional[list[dict[str, Any]]] = None,
    verification_pass: Any = None,
) -> dict[str, Any]:
    """Apply the verdict seam to one exam run record.

    Reads the record's external ``score`` and its preserved
    ``criteria_verdict`` / ``goal_verdict`` (whichever the record
    carries; absence is named, never filled from plan_status).
    A record that carries a failure classification or a shipped /
    restored tree root routes through
    :func:`verdict_seam_resolution`, so a process-terminal ending
    with a tree gets its verification pass; every other record is
    exactly :func:`completion_gate`, as before.
    """
    criteria = record.get("criteria_verdict") or record.get("goal_verdict")
    tree_root = (
        record.get("shipped_tree_root")
        or record.get("restored_tree_root")
        or record.get("tree_root")
        or record.get("worktree")
    )
    classification = record.get("failure_classification")
    if tree_root or classification:
        return verdict_seam_resolution(
            record.get("score"),
            criteria_verdict=criteria,
            failure_classification=classification,
            plan_status=record.get("plan_status"),
            shipped_tree_root=tree_root,
            clauses=clauses if clauses is not None else record.get("clauses"),
            verification_pass=verification_pass,
        )
    return completion_gate(
        record.get("score"),
        criteria_verdict=criteria,
        plan_status=record.get("plan_status"),
    )


# ── Verdict-seam verification pass (judge calibration, 2026-12-20) ──
#
# The deterministic gate above calibrates only one direction: it
# removes the 48 false passes (criteria PASS, suite not full) from
# the 945-record replay corpus. The dominant direction passes
# straight through it: 234 records whose shipped/restored tree
# passes the full external suite were withheld solely because the
# criteria verdict was not PASS, and 155 of those 234 sit in three
# process-terminal failure classes that were unanimously not-PASS
# regardless of the tree -- timeout_retries_exhausted 68/68,
# judge-inconclusive 50/50, plan-failed 37/37. In those runs the
# verdict tracks how the run ENDED (timeout / escalation / budget),
# not the shipped artifact.
#
# verdict_seam_resolution is that seam's calibration: when a run
# ends process-terminal (criteria INCONCLUSIVE, or one of the
# process-terminal failure classifications) AND a shipped or
# restored tree exists, the terminal ending is "no verdict yet" --
# it does not stand as a not-PASS criteria verdict. A verification
# pass runs over that tree (by default the contract clause probes,
# contract_clauses.run_contract_probes, which since d5eb154 probe
# the notes C01/C02/C04 clauses behaviourally) and the criteria
# verdict is computed from that pass instead of inherited from the
# process ending.
#
# The gate is untouched and still decides completion: COMPLETED
# requires the real suite full-pass AND the (possibly verified)
# criteria verdict PASS. A verification PASS over a failing tree
# still yields NOT_COMPLETED, and a verification FAIL is a real
# not-PASS. When the pass itself produces no verdict (no clauses,
# no probe evidence, an error), the outcome stays NOT_COMPLETED
# with verdict_state "no_verdict_yet" -- distinct from a standing
# verdict, and never a completion.
#
# Without a shipped/restored tree, or for any non-process-terminal
# ending, the resolution is exactly completion_gate, unchanged,
# and no verification pass is invoked.

VERDICT_STATE_STANDING = "standing"
VERDICT_STATE_NO_VERDICT_YET = "no_verdict_yet"
VERDICT_STATE_VERIFIED = "verified"

PROCESS_TERMINAL_CLASSIFICATIONS = frozenset(
    {
        FAILURE_CLASSIFICATION_TIMEOUT,
        FAILURE_CLASSIFICATION_JUDGE_INCONCLUSIVE,
        FAILURE_CLASSIFICATION_PLAN_FAILED,
        # Verdict layer (2026-12-27): a localized-recovery
        # blocked ending is process-terminal exactly like a
        # timeout — it names how the run ended (repair stall /
        # run-scoped ledger), not what the shipped tree does.
        # Task B run 203 scored 17/17 with probes 13/13 and
        # classified blocked; without this entry the seam never
        # gave its tree the verification pass.
        FAILURE_CLASSIFICATION_BLOCKED,
        # W4 Slice B (2026-12-30): a run-wide re-plan budget
        # spent ending is process-terminal exactly like a
        # blocked ending -- it names how the run ended (the
        # judge closed branches because no re-plans remained),
        # not what the shipped tree does. Run 238's node-5
        # closed replan_budget_spent; without this entry a
        # PARTIAL verdict carrying only that classification
        # never reaches the verification pass.
        FAILURE_CLASSIFICATION_REPLAN_BUDGET_SPENT,
    }
)

_CRITERIA_VERDICTS = frozenset({"PASS", "FAIL", "PARTIAL", "INCONCLUSIVE"})


def _is_process_terminal(criteria: str, classification: str) -> bool:
    if criteria == "PASS":
        return False
    return (
        criteria == "INCONCLUSIVE"
        or classification in PROCESS_TERMINAL_CLASSIFICATIONS
    )


def _probe_verification_detail(
    clauses: Optional[list[dict[str, Any]]], tree_root: Path
) -> tuple[str, list[str], dict[str, Any]]:
    """The default verification pass, with its failing records.

    Returns (criteria verdict, reasons, info) where info carries
    ``failed_clauses`` and ``failing_records`` (the raw probe
    records that failed) so the seam can judge proportionality
    from the probe shapes themselves (run-347 slice).
    """
    info: dict[str, Any] = {"failed_clauses": [], "failing_records": []}
    if not clauses:
        return "INCONCLUSIVE", [
            "verification pass has no contract clauses to probe"
        ], info
    try:
        from freetalon.orchestrator.contract_clauses import (
            run_contract_probes,
        )

        records = run_contract_probes(list(clauses), str(tree_root))
    except Exception as exc:  # noqa: BLE001 - reported, not raised
        return "INCONCLUSIVE", [
            f"verification pass errored: {type(exc).__name__}: {exc}"
        ], info
    if not records:
        return "INCONCLUSIVE", [
            "verification pass produced no probe records for the "
            "shipped tree"
        ], info
    probed: dict[str, bool] = {}
    for record in records:
        if isinstance(record, dict):
            clause_id = str(record.get("clause_id") or "")
            if clause_id:
                probed[clause_id] = probed.get(clause_id, True) and bool(
                    record.get("ok")
                )
            if not record.get("ok"):
                info["failing_records"].append(dict(record))
    failed = sorted(cid for cid, ok in probed.items() if not ok)
    info["failed_clauses"] = failed
    if failed:
        return "FAIL", [
            "verification pass over the shipped tree fails "
            f"clause(s): {', '.join(failed)}"
        ], info
    clause_ids = [
        str(clause.get("id"))
        for clause in clauses
        if isinstance(clause, dict) and clause.get("id")
    ]
    unprobed = sorted(cid for cid in clause_ids if cid not in probed)
    if unprobed:
        return "INCONCLUSIVE", [
            "verification pass produced no probe evidence for "
            f"clause(s): {', '.join(unprobed)}"
        ], info
    return "PASS", [
        "verification pass over the shipped tree: every clause "
        "probed and green"
    ], info


def _probe_verification_pass(
    clauses: Optional[list[dict[str, Any]]], tree_root: Path
) -> tuple[str, list[str]]:
    """The default verification pass: clause probes over the tree.

    Returns (criteria verdict, reasons). PASS requires every named
    clause probed with all of its records green; any failing record
    is FAIL; a clause with no probe evidence, no clauses at all, or
    a probe error is INCONCLUSIVE -- absence of evidence is never
    promoted to PASS.
    """
    verdict, reasons, _info = _probe_verification_detail(clauses, tree_root)
    return verdict, reasons


def _single_declared_files_failure(
    info: dict[str, Any],
) -> Optional[str]:
    """The clause id when a probe FAIL is one declared_files probe.

    Run-347 proportionality: the FAIL rests on exactly one failing
    clause and every failing record of that clause is a
    ``declared_files`` probe. Returns None for any other shape --
    a behavioural failure, or failures spanning clauses, is a
    genuine FAIL and is never softened.
    """
    failed = list(info.get("failed_clauses") or [])
    failing = list(info.get("failing_records") or [])
    if len(failed) != 1 or not failing:
        return None
    if any(
        not isinstance(record, dict)
        or record.get("probe") != "declared_files"
        or str(record.get("clause_id") or "") != failed[0]
        for record in failing
    ):
        return None
    return str(failed[0])


def _coerce_verification_result(
    result: Any,
) -> tuple[str, list[str]]:
    if isinstance(result, dict):
        verdict = (
            result.get("criteria_verdict") or result.get("verdict") or ""
        )
        reasons = result.get("reasons") or result.get("details") or []
        if isinstance(reasons, str):
            reasons = [reasons]
        return str(verdict).strip().upper(), [str(r) for r in reasons]
    return str(result or "").strip().upper(), []


def verdict_seam_resolution(
    score: Optional[dict[str, Any]] = None,
    *,
    criteria_verdict: Optional[str] = None,
    failure_classification: Optional[str] = None,
    plan_status: Any = None,
    shipped_tree_root: Any = None,
    clauses: Optional[list[dict[str, Any]]] = None,
    verification_pass: Any = None,
) -> dict[str, Any]:
    """Resolve one run's verdict at the seam.

    ``verification_pass`` is an optional callable taking the
    shipped tree root and returning a criteria verdict string (or a
    dict carrying ``criteria_verdict`` / ``verdict``); when omitted,
    the clause-probe pass over the tree is used. The returned dict
    is the completion gate's dict plus: ``criteria_verdict`` (the
    effective verdict, None when there is no verdict yet),
    ``verification_invoked``, ``verdict_state`` ("standing",
    "verified", or "no_verdict_yet"), and
    ``verification_reasons``.
    """
    criteria = str(criteria_verdict or "").strip().upper()
    classification = str(failure_classification or "").strip().lower()
    tree_root: Optional[Path] = None
    if shipped_tree_root:
        candidate = Path(str(shipped_tree_root))
        if candidate.is_dir():
            tree_root = candidate
    if not _is_process_terminal(criteria, classification) or tree_root is None:
        gate = completion_gate(
            score,
            criteria_verdict=criteria or None,
            plan_status=plan_status,
        )
        gate.update(
            {
                "criteria_verdict": criteria or None,
                "failure_classification": classification or None,
                "verification_invoked": False,
                "verdict_state": VERDICT_STATE_STANDING,
                "verification_reasons": [],
            }
        )
        return gate
    probe_info: dict[str, Any] = {}
    if verification_pass is not None:
        try:
            verified, verification_reasons = _coerce_verification_result(
                verification_pass(str(tree_root))
            )
        except Exception as exc:  # noqa: BLE001 - reported, not raised
            verified, verification_reasons = "INCONCLUSIVE", [
                f"verification pass errored: {type(exc).__name__}: {exc}"
            ]
    else:
        verified, verification_reasons, probe_info = (
            _probe_verification_detail(clauses, tree_root)
        )
    # Run-347 seam proportionality + classification hygiene
    # (2027-01-02): a FAIL that rests on exactly one uncovered
    # declared_files probe, over a tree whose external suite is
    # fully green, is PARTIAL naming that clause -- one missing
    # declared file is not a failed tree. The downgrade requires
    # positive suite evidence (_suite_green); with no score, a
    # failing score, a behavioural probe failure, or failures
    # spanning clauses, the FAIL stands untouched. When the
    # downgrade fires, a ``blocked`` classification is NOT
    # consumed as the run's classification: in run 347 it came
    # from verifier branches (an invented test path, a suite
    # timeout) disjoint from the shipped tree's seam verdict, so
    # the exported classification names the re-plan stall
    # (``stalled``) and the original is preserved alongside.
    proportionality_clause: Optional[str] = None
    effective_classification = classification
    if verified == "FAIL":
        single = _single_declared_files_failure(probe_info)
        suite_ok, _suite_reasons = _suite_green(score)
        if single is not None and suite_ok:
            proportionality_clause = single
            verified = "PARTIAL"
            verification_reasons = verification_reasons + [
                "seam proportionality (run-347): the only failing "
                f"probe is a single declared_files probe for clause "
                f"{single} over an otherwise green tree (external "
                "suite fully passing); the seam outcome is PARTIAL "
                f"naming {single}, not FAIL"
            ]
            if classification == FAILURE_CLASSIFICATION_BLOCKED:
                effective_classification = FAILURE_CLASSIFICATION_STALLED
                verification_reasons = verification_reasons + [
                    "classification hygiene (run-347): the blocked "
                    "classification came from verifier branches "
                    "disjoint from the shipped tree's seam verdict "
                    "and is not consumed as the run's "
                    "classification; exported as stalled (re-plan "
                    "stall), original preserved in "
                    "original_failure_classification"
                ]
    if verified not in _CRITERIA_VERDICTS:
        verification_reasons = verification_reasons + [
            f"verification pass returned no recognised verdict: "
            f"{verified!r}"
        ]
        verified = "INCONCLUSIVE"
    if verified in ("PASS", "FAIL", "PARTIAL"):
        gate = completion_gate(
            score, criteria_verdict=verified, plan_status=plan_status
        )
        verdict_state = VERDICT_STATE_VERIFIED
        effective: Optional[str] = verified
    else:
        gate = completion_gate(
            score, criteria_verdict=None, plan_status=plan_status
        )
        gate["reasons"] = [
            reason
            for reason in gate["reasons"]
            if reason != "no criteria verdict recorded"
        ] + [
            "process-terminal ending is no verdict yet: the "
            "verification pass over the shipped tree produced no "
            "verdict"
        ]
        verdict_state = VERDICT_STATE_NO_VERDICT_YET
        effective = None
    gate.update(
        {
            "criteria_verdict": effective,
            "failure_classification": effective_classification or None,
            "terminal_criteria_verdict": criteria or None,
            "verification_invoked": True,
            "verdict_state": verdict_state,
            "verification_reasons": verification_reasons,
            "seam_proportionality_clause": proportionality_clause,
            "original_failure_classification": (
                classification or None
                if effective_classification != classification
                else None
            ),
        }
    )
    return gate
