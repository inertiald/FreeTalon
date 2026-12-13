"""The operator message: rendered from the branch record.

BACKLOG #167 step 5 (blocked-branch design, build order item 5 —
the final step). When a run ends with work parked or failed, the
message the operator receives is generated HERE, from the persisted
branch record (``run_state.json``, steps 2–4) — rendered from the
record, never narrated separately from the loop's memory of the
run. The same record in produces the same message out: this module
is a pure function over the parsed state dict, reads no clock, and
imports nothing from the loop, so a run whose process is long dead
still produces its message from the file alone.

What the message carries, per the design: the three lists, always
separate — built and verified; parked, with what each branch is
waiting on; failed, with the cause — plus the substitutions in
force with their functional limits (design §5), the ask (each need
listed on its own line, never merged into one action — design §7),
what resuming each parked branch would take, and the spend the
stand-ins committed. A run whose branches all completed, with no
stand-in still active, renders no message at all: it did not
escalate, and there is nothing to escalate about.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

# Branch states from branches.branch_verdicts' vocabulary, grouped
# by what the operator needs to know about them.
_COMPLETED = "completed"
_PARKED_STATES = ("parked", "awaiting_approval")
_FAILED_STATES = ("failed",)
_CANCELLED_STATES = ("cancelled",)
_SKIPPED_STATES = ("skipped",)
# Anything else ("waiting", "running") means the record was written
# before the branch settled — the run died or is still in flight.


def render_operator_message(state: dict[str, Any] | None) -> str | None:
    """Render one run's operator message from its run_state dict.

    Returns None when there is nothing to escalate: no state, no
    branch records (a planning-failure run's escalation string
    already names its outcome), every branch completed, and no
    substitution still active.
    """
    if not isinstance(state, dict):
        return None
    branches = [
        branch
        for branch in state.get("branches") or []
        if isinstance(branch, dict)
    ]
    if not branches:
        return None
    all_substitutions = [
        record
        for branch in branches
        for record in branch.get("substitutions") or []
        if isinstance(record, dict)
    ]
    active_substitutions = [
        record
        for record in all_substitutions
        if record.get("status", "active") == "active"
    ]
    open_branches = [
        branch for branch in branches if branch.get("state") != _COMPLETED
    ]
    if not open_branches and not active_substitutions:
        return None

    run_id = str(state.get("run_id") or "unknown run")
    finished = bool(state.get("finished"))
    parked = [b for b in branches if b.get("state") in _PARKED_STATES]
    failed = [b for b in branches if b.get("state") in _FAILED_STATES]
    cancelled = [b for b in branches if b.get("state") in _CANCELLED_STATES]
    skipped = [b for b in branches if b.get("state") in _SKIPPED_STATES]
    unfinished = [
        b
        for b in branches
        if b.get("state")
        not in (
            _COMPLETED,
            *_PARKED_STATES,
            *_FAILED_STATES,
            *_CANCELLED_STATES,
            *_SKIPPED_STATES,
        )
    ]
    completed = [b for b in branches if b.get("state") == _COMPLETED]

    lines: list[str] = [
        f"Operator message for run {run_id} — rendered from "
        "run_state.json, the persisted record, not a narration; "
        "the same record renders the same message.",
        f"Plan {state.get('plan_id') or 'unknown plan'} · started "
        f"{state.get('started_at') or 'unknown'} · record written "
        f"{state.get('written_at') or 'unknown'} · plan version "
        f"{state.get('version') or 1}",
        f"Status: {_status_sentence(finished, parked, failed, active_substitutions)}",
    ]

    if completed:
        lines += ["", "## Built and verified", ""]
        for branch in completed:
            lines.append(_completed_line(branch))
    if parked:
        lines += ["", "## Parked — waiting on a person", ""]
        for branch in parked:
            lines += _parked_lines(branch, run_id)
    if failed:
        lines += ["", "## Failed", ""]
        for branch in failed:
            lines += _failed_lines(branch)
    if cancelled or skipped:
        lines += ["", "## Closed without running", ""]
        for branch in cancelled:
            lines.append(
                f"- branch `{branch.get('branch_id')}` was cancelled"
                + _cause_suffix(branch)
                + " — the branch is closed; its nodes never ran."
            )
        for branch in skipped:
            skipped_nodes = _node_list(branch, "skipped")
            lines.append(
                f"- branch `{branch.get('branch_id')}` was skipped"
                + _cause_suffix(branch)
                + " — the branch closed before its remaining nodes "
                "could run; nodes skipped: "
                + _quoted(skipped_nodes)
                + "."
            )
            done = _node_list(branch, "completed")
            if done:
                lines.append(
                    f"  - completed before it closed: {_quoted(done)}"
                )
    if unfinished:
        lines += ["", "## Unfinished in the record", ""]
        for branch in unfinished:
            lines.append(
                f"- branch `{branch.get('branch_id')}` stood "
                f"{branch.get('state') or 'unknown'} when the record "
                "was written — no verdict stands for it."
            )
    if all_substitutions:
        lines += ["", "## Substitutions", ""]
        for record in all_substitutions:
            lines += _substitution_lines(record)
        total_cost = sum(
            float(record.get("cost") or 0.0) for record in all_substitutions
        )
        lines.append(
            f"- spend committed by stand-ins across this run: "
            f"{total_cost:.2f} total"
        )
    lines += ["", "## What is needed", ""]
    lines += _ask_lines(branches, parked, failed)
    return "\n".join(lines) + "\n"


def operator_message_from_state_file(path: str | Path) -> str | None:
    """Render the operator message from a run_state.json file alone.

    The file-only entry point: no live run objects, no stores, no
    loop — a run whose process is long dead still produces its
    message. A missing or unreadable file renders no message.
    """
    try:
        state = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return render_operator_message(state)


def _status_sentence(
    finished: bool,
    parked: list[dict[str, Any]],
    failed: list[dict[str, Any]],
    active_substitutions: list[dict[str, Any]],
) -> str:
    if not finished:
        return (
            "no finish is recorded — the run's process may be gone; "
            "this is the state of the record as of its last write."
        )
    if parked:
        return (
            "the run ended with branches parked — it is not done; "
            "it waits on the needs below."
        )
    if failed:
        return (
            "the run ended with branches failed — the work listed "
            "as built stands; the failed branches are closed."
        )
    if active_substitutions:
        return (
            "the run finished its branches, but a stand-in is "
            "still in force — the run is not fully done while it "
            "stands."
        )
    return "the run ended with branches closed without running."


def _branch_head(branch: dict[str, Any]) -> str:
    head = f"branch `{branch.get('branch_id')}`"
    roots = branch.get("root_node_ids") or []
    if len(roots) > 1:
        head += " (roots " + ", ".join(f"`{root}`" for root in roots) + ")"
    return head


def _node_list(branch: dict[str, Any], *statuses: str) -> list[str]:
    by_status = branch.get("nodes_by_status") or {}
    found: list[str] = []
    for status in statuses:
        found += [str(nid) for nid in by_status.get(status) or []]
    return found


def _quoted(ids: list[str]) -> str:
    return ", ".join(f"`{nid}`" for nid in ids) if ids else "none"


def _cause_suffix(branch: dict[str, Any]) -> str:
    cause = str(branch.get("cause") or "")
    detail = str(branch.get("detail") or "")
    if cause and detail:
        return f" (cause: {cause} — {detail})"
    if cause:
        return f" (cause: {cause})"
    if detail:
        return f" ({detail})"
    return ""


def _completed_line(branch: dict[str, Any]) -> str:
    done = _node_list(branch, "completed")
    return (
        f"- {_branch_head(branch)} — completed: {_quoted(done)}; "
        f"re-plans used: {int(branch.get('replans_used') or 0)}"
    )


def _parked_lines(branch: dict[str, Any], run_id: str) -> list[str]:
    lines: list[str] = []
    done = _node_list(branch, "completed")
    waiting = _node_list(branch, "waiting")
    for park in branch.get("parks") or []:
        if not isinstance(park, dict):
            continue
        lines.append(
            f"- {_branch_head(branch)} — node "
            f"`{park.get('node_id')}` is parked "
            f"({park.get('state') or 'parked'}, since "
            f"{park.get('parked_at') or 'unknown'}, plan "
            f"v{park.get('plan_version') or '?'})"
        )
        if park.get("cause"):
            lines.append(f"  - cause: {park['cause']}")
        if park.get("detail"):
            lines.append(f"  - detail: {park['detail']}")
        lines.append(
            f"  - needs from the {park.get('needed_from') or 'operator'}: "
            f"{park.get('needed_what') or 'the recorded input'}"
        )
        if done:
            lines.append(
                f"  - completed in this branch so far: {_quoted(done)}"
            )
        if waiting:
            lines.append(f"  - waiting behind it: {_quoted(waiting)}")
        lines.append(f"  - {_resume_line(park, run_id)}")
    if not branch.get("parks"):
        lines.append(
            f"- {_branch_head(branch)} — parked"
            + _cause_suffix(branch)
            + "; no park record stands for it in the record."
        )
    return lines


def _resume_line(park: dict[str, Any], run_id: str) -> str:
    cause = str(park.get("cause") or "")
    node_id = park.get("node_id")
    if cause == "awaiting_approval":
        ref = park.get("resume_ref")
        if ref:
            return (
                f"to resume: record an approve/deny decision for "
                f"gate packet {ref}, then resume run {run_id} — the "
                "resume re-checks the packet's hash before anything "
                "re-executes, and a denial is final, never re-asked."
            )
        return (
            f"to resume: record the gate decision, then resume "
            f"run {run_id}."
        )
    if cause == "external_input":
        return (
            f"to resume: supply the input above as a recorded "
            f"decision for node `{node_id}` when resuming run "
            f"{run_id} — silence is not an input."
        )
    return f"to resume: clear the recorded cause, then resume run {run_id}."


def _failed_lines(branch: dict[str, Any]) -> list[str]:
    lines = [f"- {_branch_head(branch)} — failed{_cause_suffix(branch)}"]
    failed_nodes = _node_list(branch, "failed", "needs_tool")
    if failed_nodes:
        lines.append(f"  - nodes failed: {_quoted(failed_nodes)}")
    done = _node_list(branch, "completed")
    if done:
        lines.append(f"  - completed before it closed: {_quoted(done)}")
    lines.append(
        f"  - re-plans used: {int(branch.get('replans_used') or 0)}; "
        "this branch is closed — no resume clears it."
    )
    return lines


def _substitution_lines(record: dict[str, Any]) -> list[str]:
    status = str(record.get("status", "active"))
    lines = [
        f"- `{record.get('node_id')}` stands in for "
        f"`{record.get('blocked_node_id')}` in branch "
        f"`{record.get('branch_id')}` ({status}) — "
        f"{record.get('substitute') or 'a stand-in'} in place of "
        f"{record.get('original') or 'the original'}"
    ]
    if record.get("reason"):
        lines.append(f"  - why: {record['reason']}")
    if status == "active":
        limits = record.get("functional_limits") or []
        if limits:
            lines.append(
                "  - functional limits: " + "; ".join(str(x) for x in limits)
            )
        else:
            lines.append("  - functional limits: none declared")
        if record.get("production_allowed"):
            lines.append("  - production use: allowed by the record")
        else:
            lines.append(
                "  - production use: not allowed — clauses it "
                "serves count as unverified while it stands"
            )
        expires = record.get("expires_when") or {}
        lines.append(
            f"  - expires: {expires.get('kind') or 'unspecified'}"
            + (f" — {expires['detail']}" if expires.get("detail") else "")
        )
    lines.append(
        "  - data exposure change: "
        + ("yes" if record.get("data_exposure_change") else "no")
        + " · reversible: "
        + ("yes" if record.get("reversible") else "no")
        + f" · cost: {float(record.get('cost') or 0.0):.2f}"
    )
    return lines


def _ask_lines(
    branches: list[dict[str, Any]],
    parked: list[dict[str, Any]],
    failed: list[dict[str, Any]],
) -> list[str]:
    needs: list[tuple[dict[str, Any], dict[str, Any]]] = [
        (branch, park)
        for branch in parked
        for park in branch.get("parks") or []
        if isinstance(park, dict)
    ]
    if len(needs) == 1:
        branch, park = needs[0]
        what = park.get("needed_what") or "the recorded input"
        who = park.get("needed_from") or "operator"
        return [
            f"The one ask: {what} — from the {who}, for node "
            f"`{park.get('node_id')}` in branch "
            f"`{branch.get('branch_id')}`."
        ]
    if len(needs) > 1:
        lines = [
            "No single action clears everything; each need stands "
            "on its own:"
        ]
        for index, (branch, park) in enumerate(needs, start=1):
            what = park.get("needed_what") or "the recorded input"
            who = park.get("needed_from") or "operator"
            lines.append(
                f"{index}. {what} — from the {who}, for node "
                f"`{park.get('node_id')}` in branch "
                f"`{branch.get('branch_id')}`."
            )
        return lines
    if failed:
        return [
            "Nothing is being waited on: no input clears the "
            "failed branches — they are closed with the causes "
            "above."
        ]
    if any(
        record.get("status", "active") == "active"
        for branch in branches
        for record in branch.get("substitutions") or []
        if isinstance(record, dict)
    ):
        return [
            "Nothing is being waited on from a person right now; "
            "the stand-in above remains in force until it expires "
            "or the original is restored and verified."
        ]
    return [
        "Nothing is being waited on: no branch is waiting on an "
        "input."
    ]
