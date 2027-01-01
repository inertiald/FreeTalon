"""Deterministic clause-judge scorer for holdout evaluations.

Closes the BOARD.md §6 INTAKE "Clause-judge scorer slice" (2026-12-29):
holdout tasks carrying frozen judge clauses (such as c1's 12 clauses)
can be scored mechanically against the existing verdict machinery rather
than left unscored.

Semantics (see ``docs/clause-judge-scorer-semantics.md``):
- Per-clause states mirror ``contract_clauses.clause_states`` verbatim:
  ``verified`` -> ``pass``, ``waived`` -> ``waived``, ``failed`` -> ``fail``,
  ``unverified`` -> ``unverified`` (unknown/missing states default to
  ``unverified``; absence of evidence is never promoted to ``pass``).
- Aggregate ``criteria_verdict`` mirrors
  ``failure_visibility._probe_verification_pass``:
  - empty clause list -> ``INCONCLUSIVE``
  - any ``failed`` clause -> ``FAIL`` (while preserving ``passed``/``total``)
  - zero ``failed``, any ``unverified`` -> ``INCONCLUSIVE``
  - every clause ``verified`` or ``waived`` -> ``PASS``
- ``plan_status`` is excluded as evidence by construction.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass, field as dc_field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

STATE_VERIFIED = "verified"
STATE_WAIVED = "waived"
STATE_FAILED = "failed"
STATE_UNVERIFIED = "unverified"

_STATE_TO_OUTCOME = {
    STATE_VERIFIED: "pass",
    STATE_WAIVED: "waived",
    STATE_FAILED: "fail",
    STATE_UNVERIFIED: "unverified",
}

VERDICT_PASS = "PASS"
VERDICT_FAIL = "FAIL"
VERDICT_INCONCLUSIVE = "INCONCLUSIVE"


@dataclass(frozen=True)
class ClauseVerdict:
    """Scored verdict for a single frozen contract clause."""

    clause_id: str
    heading: str
    state: str
    outcome: str
    reasons: list[str] = dc_field(default_factory=list)
    probe_count: int = 0
    probe_passed: int = 0
    probe_failed: int = 0
    verify_nodes: list[str] = dc_field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "clause_id": self.clause_id,
            "heading": self.heading,
            "state": self.state,
            "outcome": self.outcome,
            "reasons": list(self.reasons),
            "probe_count": self.probe_count,
            "probe_passed": self.probe_passed,
            "probe_failed": self.probe_failed,
            "verify_nodes": list(self.verify_nodes),
        }


@dataclass(frozen=True)
class ClauseScoreResult:
    """Aggregate clause-judge score for one holdout run."""

    total: int
    passed: int
    waived: int
    failed: int
    unverified: int
    criteria_verdict: str
    clauses: list[ClauseVerdict] = dc_field(default_factory=list)
    reasons: list[str] = dc_field(default_factory=list)
    source: str = "clause_states"

    @property
    def passed_fraction(self) -> float:
        return (self.passed / self.total) if self.total > 0 else 0.0

    @property
    def score_str(self) -> str:
        if self.waived > 0:
            return f"{self.passed}+{self.waived}w/{self.total}"
        return f"{self.passed}/{self.total}"

    @property
    def failed_clause_ids(self) -> list[str]:
        return [c.clause_id for c in self.clauses if c.state == STATE_FAILED]

    @property
    def unverified_clause_ids(self) -> list[str]:
        return [c.clause_id for c in self.clauses if c.state == STATE_UNVERIFIED]

    def to_verification_result(self) -> dict[str, Any]:
        """Return the dict shape accepted by ``failure_visibility.verdict_seam_resolution``."""
        return {
            "criteria_verdict": self.criteria_verdict,
            "reasons": list(self.reasons),
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "total": self.total,
            "passed": self.passed,
            "waived": self.waived,
            "failed": self.failed,
            "unverified": self.unverified,
            "score_str": self.score_str,
            "passed_fraction": round(self.passed_fraction, 6),
            "criteria_verdict": self.criteria_verdict,
            "failed_clause_ids": self.failed_clause_ids,
            "unverified_clause_ids": self.unverified_clause_ids,
            "reasons": list(self.reasons),
            "source": self.source,
            "clauses": [c.to_dict() for c in self.clauses],
        }


def _normalize_clauses(
    clauses: Optional[Sequence[Mapping[str, Any]]],
) -> list[dict[str, str]]:
    normalized: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in clauses or ():
        if not isinstance(item, Mapping):
            continue
        cid = str(item.get("id") or item.get("clause_id") or "").strip()
        if not cid or cid in seen:
            continue
        seen.add(cid)
        normalized.append(
            {
                "id": cid,
                "heading": str(item.get("heading") or "").strip(),
            }
        )
    return normalized


def _index_probes(
    probe_results: Optional[Iterable[Mapping[str, Any]]],
) -> dict[str, list[Mapping[str, Any]]]:
    by_clause: dict[str, list[Mapping[str, Any]]] = {}
    for rec in probe_results or ():
        if not isinstance(rec, Mapping):
            continue
        cid = str(rec.get("clause_id") or "").strip()
        if cid:
            by_clause.setdefault(cid, []).append(rec)
    return by_clause


def _aggregate_verdict(
    verdicts: list[ClauseVerdict], *, extra_reasons: Sequence[str] = ()
) -> tuple[str, list[str]]:
    reasons = [str(r) for r in extra_reasons if r]
    if not verdicts:
        if not reasons:
            reasons.append("clause-judge scorer has no contract clauses to score")
        return VERDICT_INCONCLUSIVE, reasons

    failed_ids = [c.clause_id for c in verdicts if c.state == STATE_FAILED]
    unverified_ids = [c.clause_id for c in verdicts if c.state == STATE_UNVERIFIED]
    passed = sum(1 for c in verdicts if c.state == STATE_VERIFIED)
    waived = sum(1 for c in verdicts if c.state == STATE_WAIVED)
    total = len(verdicts)

    if failed_ids:
        reasons.append(
            f"clause-judge failed {len(failed_ids)}/{total} clause(s) "
            f"({passed} verified, {waived} waived): {', '.join(failed_ids)}"
        )
        return VERDICT_FAIL, reasons
    if unverified_ids:
        reasons.append(
            f"clause-judge has no settling evidence for {len(unverified_ids)}/{total} "
            f"clause(s) ({passed} verified, {waived} waived): {', '.join(unverified_ids)}"
        )
        return VERDICT_INCONCLUSIVE, reasons

    if waived:
        reasons.append(
            f"clause-judge PASS: {passed}/{total} verified, {waived} waived"
        )
    else:
        reasons.append(f"clause-judge PASS: all {passed}/{total} clauses verified")
    return VERDICT_PASS, reasons


def _build_result(
    verdicts: list[ClauseVerdict],
    *,
    source: str,
    extra_reasons: Sequence[str] = (),
) -> ClauseScoreResult:
    criteria_verdict, reasons = _aggregate_verdict(
        verdicts, extra_reasons=extra_reasons
    )
    return ClauseScoreResult(
        total=len(verdicts),
        passed=sum(1 for c in verdicts if c.state == STATE_VERIFIED),
        waived=sum(1 for c in verdicts if c.state == STATE_WAIVED),
        failed=sum(1 for c in verdicts if c.state == STATE_FAILED),
        unverified=sum(1 for c in verdicts if c.state == STATE_UNVERIFIED),
        criteria_verdict=criteria_verdict,
        clauses=verdicts,
        reasons=reasons,
        source=source,
    )


def score_clause_states(
    clauses: Sequence[Mapping[str, Any]],
    states: Optional[Mapping[str, Mapping[str, Any]]],
    *,
    probe_results: Optional[Iterable[Mapping[str, Any]]] = None,
    source: str = "clause_states",
) -> ClauseScoreResult:
    """Score frozen clauses from a ``contract_clauses.clause_states`` map.

    Clauses present in ``clauses`` but missing from ``states`` are recorded
    as ``unverified`` (never skipped and never promoted to ``pass``).
    """
    norm_clauses = _normalize_clauses(clauses)
    state_map = states if isinstance(states, Mapping) else {}
    probes_by_clause = _index_probes(probe_results)
    verdicts: list[ClauseVerdict] = []

    for clause in norm_clauses:
        cid = clause["id"]
        info = state_map.get(cid)
        probes = probes_by_clause.get(cid, ())
        probe_passed = sum(1 for p in probes if bool(p.get("ok")))
        probe_failed = len(probes) - probe_passed

        if not isinstance(info, Mapping):
            verdicts.append(
                ClauseVerdict(
                    clause_id=cid,
                    heading=clause["heading"],
                    state=STATE_UNVERIFIED,
                    outcome=_STATE_TO_OUTCOME[STATE_UNVERIFIED],
                    reasons=["clause absent from clause_states map"],
                    probe_count=len(probes),
                    probe_passed=probe_passed,
                    probe_failed=probe_failed,
                    verify_nodes=[],
                )
            )
            continue

        raw_state = str(info.get("state") or "").strip().lower()
        state = raw_state if raw_state in _STATE_TO_OUTCOME else STATE_UNVERIFIED
        raw_reasons = info.get("reasons") or []
        reasons = (
            [str(raw_reasons)]
            if isinstance(raw_reasons, str)
            else [str(r) for r in raw_reasons if r]
        )
        if raw_state and raw_state not in _STATE_TO_OUTCOME:
            reasons.append(f"unrecognized clause state {raw_state!r} treated as unverified")
        verify_nodes = [
            str(n) for n in (info.get("verify_nodes") or ()) if n is not None
        ]
        verdicts.append(
            ClauseVerdict(
                clause_id=cid,
                heading=clause["heading"],
                state=state,
                outcome=_STATE_TO_OUTCOME[state],
                reasons=reasons,
                probe_count=len(probes),
                probe_passed=probe_passed,
                probe_failed=probe_failed,
                verify_nodes=verify_nodes,
            )
        )

    return _build_result(verdicts, source=source)


def score_probe_results(
    clauses: Sequence[Mapping[str, Any]],
    probe_results: Optional[Iterable[Mapping[str, Any]]],
    *,
    waivers: Optional[Mapping[str, Any]] = None,
    source: str = "probes_only",
) -> ClauseScoreResult:
    """Score frozen clauses from deterministic probe records + optional waivers.

    Matches ``failure_visibility._probe_verification_pass`` semantics:
    - explicit waiver -> ``waived``
    - any probe with ``ok`` falsy -> ``failed``
    - >= 1 probe and all ``ok`` truthy -> ``verified``
    - zero probes for the clause -> ``unverified``
    """
    norm_clauses = _normalize_clauses(clauses)
    probes_by_clause = _index_probes(probe_results)
    waiver_map = waivers if isinstance(waivers, Mapping) else {}
    verdicts: list[ClauseVerdict] = []

    for clause in norm_clauses:
        cid = clause["id"]
        probes = probes_by_clause.get(cid, ())
        probe_passed = sum(1 for p in probes if bool(p.get("ok")))
        probe_failed = len(probes) - probe_passed

        if cid in waiver_map and waiver_map[cid]:
            waiver = waiver_map[cid]
            reason = (
                str(waiver.get("reason") or "waived")
                if isinstance(waiver, Mapping)
                else str(waiver)
            )
            verdicts.append(
                ClauseVerdict(
                    clause_id=cid,
                    heading=clause["heading"],
                    state=STATE_WAIVED,
                    outcome=_STATE_TO_OUTCOME[STATE_WAIVED],
                    reasons=[f"waived: {reason}"],
                    probe_count=len(probes),
                    probe_passed=probe_passed,
                    probe_failed=probe_failed,
                )
            )
            continue

        if not probes:
            verdicts.append(
                ClauseVerdict(
                    clause_id=cid,
                    heading=clause["heading"],
                    state=STATE_UNVERIFIED,
                    outcome=_STATE_TO_OUTCOME[STATE_UNVERIFIED],
                    reasons=["no probe evidence recorded for clause"],
                )
            )
            continue

        if probe_failed > 0:
            fail_details = [
                str(p.get("detail") or p.get("probe") or "probe failed")
                for p in probes
                if not bool(p.get("ok"))
            ]
            verdicts.append(
                ClauseVerdict(
                    clause_id=cid,
                    heading=clause["heading"],
                    state=STATE_FAILED,
                    outcome=_STATE_TO_OUTCOME[STATE_FAILED],
                    reasons=fail_details,
                    probe_count=len(probes),
                    probe_passed=probe_passed,
                    probe_failed=probe_failed,
                )
            )
        else:
            verdicts.append(
                ClauseVerdict(
                    clause_id=cid,
                    heading=clause["heading"],
                    state=STATE_VERIFIED,
                    outcome=_STATE_TO_OUTCOME[STATE_VERIFIED],
                    reasons=[],
                    probe_count=len(probes),
                    probe_passed=probe_passed,
                    probe_failed=0,
                )
            )

    return _build_result(verdicts, source=source)


def score_plan_clauses(
    clauses: Sequence[Mapping[str, Any]],
    nodes: Sequence[Any],
    probe_results: Sequence[Mapping[str, Any]] = (),
    *,
    waivers: Optional[Mapping[str, Any]] = None,
) -> ClauseScoreResult:
    """Score frozen clauses by delegating directly to ``contract_clauses.clause_states``."""
    from freetalon.orchestrator.contract_clauses import clause_states

    states = clause_states(list(clauses), list(nodes), list(probe_results), waivers)
    return score_clause_states(
        clauses, states, probe_results=probe_results, source="nodes_and_probes"
    )


def score_tree_clauses(
    clauses: Sequence[Mapping[str, Any]],
    tree_root: str | Path,
    *,
    waivers: Optional[Mapping[str, Any]] = None,
    probe_runner: Optional[
        Callable[[list[dict[str, Any]], str], list[dict[str, Any]]]
    ] = None,
) -> ClauseScoreResult:
    """Run contract probes over a shipped/restored holdout worktree and score all clauses."""
    norm_clauses = _normalize_clauses(clauses)
    if not norm_clauses:
        return _build_result([], source="tree_probes")

    root = Path(tree_root)
    if not root.is_dir():
        unverified = [
            ClauseVerdict(
                clause_id=c["id"],
                heading=c["heading"],
                state=STATE_UNVERIFIED,
                outcome=_STATE_TO_OUTCOME[STATE_UNVERIFIED],
                reasons=[f"tree root does not exist: {root}"],
            )
            for c in norm_clauses
        ]
        return _build_result(
            unverified,
            source="tree_probes",
            extra_reasons=[f"tree root is not a directory: {root}"],
        )

    runner = probe_runner
    if runner is None:
        from freetalon.orchestrator.contract_clauses import run_contract_probes

        runner = run_contract_probes

    try:
        records = runner([dict(c) for c in clauses if isinstance(c, Mapping)], str(root))
    except Exception as exc:  # noqa: BLE001 - reported as INCONCLUSIVE, never raised
        err = f"probe runner errored: {type(exc).__name__}: {exc}"
        unverified = [
            ClauseVerdict(
                clause_id=c["id"],
                heading=c["heading"],
                state=STATE_UNVERIFIED,
                outcome=_STATE_TO_OUTCOME[STATE_UNVERIFIED],
                reasons=[err],
            )
            for c in norm_clauses
        ]
        return _build_result(unverified, source="tree_probes", extra_reasons=[err])

    return score_probe_results(
        clauses, records, waivers=waivers, source="tree_probes"
    )


def score_run_record(
    record: Mapping[str, Any],
    *,
    clauses: Optional[Sequence[Mapping[str, Any]]] = None,
    probe_runner: Optional[
        Callable[[list[dict[str, Any]], str], list[dict[str, Any]]]
    ] = None,
) -> ClauseScoreResult:
    """Score judge clauses from a holdout run record.

    Resolution order (plan_status is never read):
    1. ``clause_states`` (pre-computed per-clause state map)
    2. ``probe_results`` (recorded probe outcomes)
    3. ``shipped_tree_root`` / ``restored_tree_root`` / ``tree_root`` (live probes)
    4. No evidence -> every clause ``unverified`` (``INCONCLUSIVE``).
    """
    extras = record.get("holdout") if isinstance(record.get("holdout"), Mapping) else {}
    clause_list = (
        clauses
        if clauses is not None
        else (
            record.get("clauses")
            or record.get("contract_clauses")
            or extras.get("clauses")
            or []
        )
    )
    waivers = record.get("clause_waivers") or record.get("waivers") or extras.get("waivers")
    probe_results = record.get("probe_results") or extras.get("probe_results")

    states = record.get("clause_states") or extras.get("clause_states")
    if isinstance(states, Mapping) and states:
        return score_clause_states(
            clause_list, states, probe_results=probe_results, source="clause_states"
        )

    if isinstance(probe_results, Sequence) and not isinstance(probe_results, (str, bytes)) and probe_results:
        return score_probe_results(
            clause_list, probe_results, waivers=waivers, source="probes_only"
        )

    tree_root = (
        record.get("shipped_tree_root")
        or record.get("restored_tree_root")
        or record.get("tree_root")
        or extras.get("shipped_tree_root")
    )
    if tree_root:
        return score_tree_clauses(
            clause_list, tree_root, waivers=waivers, probe_runner=probe_runner
        )

    return score_probe_results(clause_list, (), waivers=waivers, source="probes_only")


def format_clause_score_markdown(result: ClauseScoreResult) -> str:
    """Render a deterministic Markdown summary table for one ClauseScoreResult."""
    lines = [
        f"## Clause-Judge Score: {result.score_str} ({result.criteria_verdict})",
        "",
        f"- **Source:** `{result.source}`",
        f"- **Counts:** passed={result.passed}, waived={result.waived}, "
        f"failed={result.failed}, unverified={result.unverified}, total={result.total}",
        "",
        "| clause | heading | state | probes | reasons |",
        "|--------|---------|-------|--------|---------|",
    ]
    for item in result.clauses:
        probes = f"{item.probe_passed}/{item.probe_count}" if item.probe_count else "-"
        reason = "; ".join(item.reasons) if item.reasons else "-"
        lines.append(
            f"| {item.clause_id} | {item.heading or '-'} | {item.state} | {probes} | {reason} |"
        )
    lines.append("")
    return "\n".join(lines)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Score frozen holdout judge clauses from a run record JSON."
    )
    parser.add_argument("--record", required=True, help="Path to run record JSON.")
    parser.add_argument(
        "--clauses",
        default=None,
        help="Optional path to frozen clauses JSON list (overrides record clauses).",
    )
    parser.add_argument(
        "--format",
        choices=("json", "markdown"),
        default="json",
        help="Output format (default: json).",
    )
    args = parser.parse_args(argv)

    record = json.loads(Path(args.record).read_text(encoding="utf-8"))
    clauses = None
    if args.clauses:
        clauses = json.loads(Path(args.clauses).read_text(encoding="utf-8"))

    result = score_run_record(record, clauses=clauses)
    if args.format == "markdown":
        print(format_clause_score_markdown(result))
    else:
        print(json.dumps(result.to_dict(), indent=2, sort_keys=True))
    return 0 if result.criteria_verdict == VERDICT_PASS else 1


if __name__ == "__main__":
    sys.exit(main())
