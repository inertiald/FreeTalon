"""Base-vs-mutated reporting for holdout evaluations.

Consumes run records in the standard screening shape (task / head /
plan_status / score / failure_classification) plus the holdout
extras each holdout record carries (rung, variant, mutation,
diff_audit, disqualifying). Emits the side-by-side table the ladder
plan requires: passing base but failing mutated is reported as
memorized structure, not as two unrelated numbers.
"""

from __future__ import annotations

from collections import Counter


def failure_class_distribution(records) -> dict:
    """Count failure_classification values across run records."""
    counts = Counter()
    for record in records:
        counts[record.get("failure_classification") or "none"] += 1
    return dict(sorted(counts.items()))


def _score_str(record) -> str:
    score = record.get("score") or {}
    return f"{score.get('passed')}/{score.get('total')}"


def _audit_str(record) -> str:
    extras = record.get("holdout") or {}
    audit = extras.get("diff_audit")
    if audit is None:
        return "-"
    return "pass" if audit.get("passed") else "FAIL"


def build_report(records) -> str:
    """Markdown report: one row per run, pairs grouped by task."""
    by_task: dict[str, list] = {}
    for record in records:
        extras = record.get("holdout") or {}
        by_task.setdefault(extras.get("task_id", record.get("task")), []).append(record)

    lines = [
        "# Holdout evaluation report",
        "",
        "| task | variant | mutation | score | plan | diff-audit | disqualifying | read |",
        "|------|---------|----------|-------|------|------------|---------------|------|",
    ]
    for task_id in sorted(by_task):
        runs = sorted(
            by_task[task_id],
            key=lambda r: 0 if (r.get("holdout") or {}).get("variant") == "base" else 1,
        )
        base = next((r for r in runs
                     if (r.get("holdout") or {}).get("variant") == "base"), None)
        mutated = next((r for r in runs
                        if (r.get("holdout") or {}).get("variant") == "mutated"), None)
        read = ""
        if base is not None and mutated is not None:
            b = base.get("score") or {}
            m = mutated.get("score") or {}
            if (b.get("total") and m.get("total")
                    and b.get("passed") == b.get("total")
                    and m.get("passed") != m.get("total")):
                read = "base perfect, mutated imperfect: memorized structure"
            elif b.get("passed") != b.get("total") and m.get("passed") != m.get("total"):
                read = "both imperfect: capability gap, not memorization"
        for record in runs:
            extras = record.get("holdout") or {}
            mutation = extras.get("mutation") or {}
            lines.append(
                f"| {task_id} | {extras.get('variant', '?')} | "
                f"{mutation.get('operator', '-')} | {_score_str(record)} | "
                f"{record.get('plan_status', '?')} | {_audit_str(record)} | "
                f"{'YES' if extras.get('disqualifying') else 'no'} | {read} |"
            )
            read = ""  # the pair read prints once, on the base row's group
    lines += [
        "",
        "## Failure-class distribution",
        "",
    ]
    dist = failure_class_distribution(records)
    for name, count in dist.items():
        lines.append(f"- {name}: {count}")

    clause_rows = []
    for task_id in sorted(by_task):
        runs = sorted(
            by_task[task_id],
            key=lambda r: 0 if (r.get("holdout") or {}).get("variant") == "base" else 1,
        )
        for record in runs:
            extras = record.get("holdout") or {}
            cs = extras.get("clause_score") or record.get("clause_score")
            if isinstance(cs, dict) and cs.get("total") is not None:
                score_str = cs.get("score_str") or f"{cs.get('passed', 0)}/{cs.get('total', 0)}"
                failed_ids = ", ".join(cs.get("failed_clause_ids") or ()) or "-"
                unverified_ids = ", ".join(cs.get("unverified_clause_ids") or ()) or "-"
                clause_rows.append(
                    f"| {task_id} | {extras.get('variant', '?')} | {score_str} | "
                    f"{cs.get('criteria_verdict', '?')} | {failed_ids} | {unverified_ids} |"
                )
    if clause_rows:
        lines += [
            "",
            "## Clause-judge scores",
            "",
            "| task | variant | clauses | verdict | failed | unverified |",
            "|------|---------|---------|---------|--------|------------|",
            *clause_rows,
        ]
    lines.append("")
    return "\n".join(lines)