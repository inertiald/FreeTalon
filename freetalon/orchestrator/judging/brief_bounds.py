"""Re-plan brief payload bounding for failed_nodes and memory."""

from __future__ import annotations

import json
from typing import Any

from .diagnostics import _diagnostic_fingerprint


# ── Re-plan brief payload bound (run 69 / run 26 overflow) ─────────
#
# A blowup plan version makes the NEXT re-plan un-callable: run 26
# (2026-12-19) emitted a 50-node plan, the next brief serialized at
# 256,975 bytes (failed_nodes 103,334 chars) and the re-plan skeleton
# calls overflowed the window; run 69 (2026-12-21) recurred verbatim
# at a larger margin — 50 failed nodes, brief 279,986 bytes
# (failed_nodes 115,328 chars + memory 85,437 chars), two
# replan_skeleton calls rejected at 28,616 / 28,685 tokens against
# the 24,576-token window. Nothing bounded the payload the brief
# construction fed forward, so one bad emission compounded.
#
# The bound lives HERE, at brief construction — the seam that
# produced replan-brief-v004.json in run 69 — not in the prompt
# renderer: the persisted brief, the skeleton prompt built from it,
# and every other brief consumer then all see the same bounded
# payload. It engages ONLY above the caps: a brief at or under them
# is byte-identical to the brief of before (no stamp keys, no copied
# or trimmed entries).
#
# What the run-69 brief actually carried, and what is preserved:
# - All 50 failed nodes shared ONE diagnostic fingerprint
#   (ModuleNotFoundError: No module named 'freetalon.notes.tests'):
#   the failure SIGNATURES are the decision-relevant content, the
#   49 repeats of the same diagnostics are not. Distinct-signature
#   entries keep full detail first; a repeated signature's later
#   entries keep an empty diagnostics with ``diagnostic_same_as``
#   naming the node that carries the text.
# - The failed entries' raw inputs bulk was captured execution
#   OUTPUT (inputs.stderr alone was 33,850 of 115,328 chars).
#   stderr/stdout/exit_code/duration_s are execution outputs, never
#   approach identity — memory._OUTPUT_INPUT_KEYS excludes exactly
#   these from approach signatures, and the bounded diagnostics
#   already carry the output's tail — so bounded copies drop them
#   from ``inputs``; signatures, payloads (command/content), and the
#   clause declarations ride unchanged.
# - Entries that still do not fit as full entries are SUMMARIZED
#   (at most _REPLAN_SUMMARY_MAX_ENTRIES of them), not dropped:
#   id, objective/hypothesis (truncated), claw, error,
#   the diagnostic fingerprint, the signature-bearing inputs
#   (long string values truncated), and a measurement reduced to
#   node/verdict/exit_code. Only when even summaries cannot fit
#   are the lowest-priority summaries omitted, and their ids are
#   recorded in the brief's ``failed_nodes_bound`` stamp — no
#   failure is ever silently lost.
# - Memory arrives newest-first (ExperimentStore
#   .experiments_for_goal orders by id DESC): bounded memory keeps
#   that priority, drops the raw captured output inside
#   approach.key_params (the same output keys; the prose renderer
#   describes parameter values by kind and never quotes them, and
#   the record's lesson/measurement carry the substance), and keeps
#   the newest records that fit.
#
# Caps: failed_nodes 36,000 + memory 12,000 serialized chars bound
# the two payloads that carried 200,765 of run 69's 279,986 brief
# bytes to at most 48,000 — the rendered brief section drops from
# ~200K chars (~57K tokens at the planner's chars/3.5 estimate) to
# ~14K tokens worst case, inside the 24,576 window with margin for
# the skeleton prompt's system/spec/context sections (which the
# skeleton budget gate already compacts separately).

_REPLAN_FAILED_NODES_MAX_CHARS = 36_000
_REPLAN_MEMORY_MAX_CHARS = 12_000
_REPLAN_SUMMARY_MAX_ENTRIES = 25
_REPLAN_SUMMARY_TEXT_CHARS = 80
_REPLAN_SUMMARY_INPUT_VALUE_CHARS = 512

# Execution-output input keys (memory._OUTPUT_INPUT_KEYS): captured
# results the executor merged into a node's inputs, never part of
# the approach the node took.
_BRIEF_OUTPUT_INPUT_KEYS = ("stderr", "stdout", "exit_code", "duration_s")


def _serialized_chars(value: Any) -> int:
    """Serialized size of a brief payload, as the brief file carries it."""
    return len(json.dumps(value, default=str))


def _brief_truncate_text(value: Any, limit: int) -> str:
    text = value if isinstance(value, str) else str(value or "")
    if len(text) <= limit:
        return text
    marker = "... [truncated by the re-plan brief payload bound]"
    if limit <= len(marker):
        return text[:limit]
    return text[: limit - len(marker)] + marker


def _brief_summary_entry(
    entry: dict[str, Any], fingerprint: str | None
) -> dict[str, Any]:
    """The compact form of one failed-node entry under the bound.

    Keeps everything a brief consumer decides from — the node's
    identity, its (truncated) objective/hypothesis, its error, its
    failure signature, the signature-bearing inputs (clause
    declarations and command ride verbatim; any long string value,
    e.g. a write payload, is truncated — a truncated payload reads
    as no payload evidence to the repeat gate, whose documented
    fallback on missing evidence is the conservative veto) — and a
    measurement reduced to its verdict shape.
    """
    inputs: dict[str, Any] = {}
    for key, value in (entry.get("inputs") or {}).items():
        if key in _BRIEF_OUTPUT_INPUT_KEYS:
            continue
        if isinstance(value, str) and len(value) > _REPLAN_SUMMARY_INPUT_VALUE_CHARS:
            value = _brief_truncate_text(value, _REPLAN_SUMMARY_INPUT_VALUE_CHARS)
        inputs[key] = value
    measurement = entry.get("measurement")
    summary_measurement: dict[str, Any] = {}
    if isinstance(measurement, dict):
        for key in ("node_id", "verdict", "exit_code"):
            if key in measurement:
                summary_measurement[key] = measurement[key]
    summary: dict[str, Any] = {
        "id": entry.get("id", ""),
        "objective": _brief_truncate_text(
            entry.get("objective", ""), _REPLAN_SUMMARY_TEXT_CHARS
        ),
        "hypothesis": _brief_truncate_text(
            entry.get("hypothesis", ""), _REPLAN_SUMMARY_TEXT_CHARS
        ),
        "assigned_claw": entry.get("assigned_claw", ""),
        "inputs": inputs,
        "measurement": summary_measurement,
        "error": entry.get("error"),
        "diagnostics": "",
        "implementation_traceback": _brief_truncate_text(
            entry.get("implementation_traceback", ""), 200
        ),
        "summarized_by_brief_bound": True,
    }
    if fingerprint:
        summary["diagnostic_fingerprint"] = fingerprint
    if entry.get("repeated_diagnostic"):
        summary["repeated_diagnostic"] = entry["repeated_diagnostic"]
        summary["repeated_from_version"] = entry.get("repeated_from_version")
    if entry.get("diagnostic_same_as"):
        summary["diagnostic_same_as"] = entry["diagnostic_same_as"]
    return summary


def _bound_failed_entries(
    entries: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """Bound the brief's failed_nodes payload (see the section note).

    Returns (entries, None) unchanged at or under the cap — the
    brief is then byte-identical to before. Above the cap returns
    (bounded entries in the original order, stamp) where the stamp
    records exactly what the bound did, including any omitted
    node ids.
    """
    original_chars = _serialized_chars(entries)
    if original_chars <= _REPLAN_FAILED_NODES_MAX_CHARS:
        return entries, None
    # Step 1+2: drop captured-output keys from the inputs copies and
    # de-duplicate diagnostics by failure signature — the first
    # entry carrying a signature keeps its diagnostics verbatim;
    # later entries with the same signature point at it.
    prepared: list[dict[str, Any]] = []
    fingerprints: list[str | None] = []
    seen_signatures: dict[str, str] = {}
    for entry in entries:
        bounded = dict(entry)
        inputs = dict(bounded.get("inputs") or {})
        for key in _BRIEF_OUTPUT_INPUT_KEYS:
            inputs.pop(key, None)
        bounded["inputs"] = inputs
        diagnostics = bounded.get("diagnostics")
        fingerprint = (
            _diagnostic_fingerprint(diagnostics)
            if isinstance(diagnostics, str) and diagnostics
            else None
        )
        if fingerprint is not None:
            first_node = seen_signatures.get(fingerprint)
            if first_node is not None:
                bounded["diagnostics"] = ""
                bounded["diagnostic_same_as"] = first_node
            else:
                seen_signatures[fingerprint] = str(bounded.get("id", ""))
        prepared.append(bounded)
        fingerprints.append(fingerprint)
    # Priority: entries whose diagnostics survived de-duplication
    # (each distinct failure signature, in plan order) first, then
    # the de-duplicated repeats in plan order.
    priority = [i for i, e in enumerate(prepared) if e.get("diagnostics")]
    priority += [i for i, e in enumerate(prepared) if not e.get("diagnostics")]
    summaries = [
        _brief_summary_entry(prepared[i], fingerprints[i])
        for i in range(len(prepared))
    ]
    full_sizes = [_serialized_chars(e) for e in prepared]
    summary_sizes = [_serialized_chars(s) for s in summaries]
    # Step 3: greedy selection in priority order — an entry is kept
    # in full while the cap allows, else as one of at most
    # _REPLAN_SUMMARY_MAX_ENTRIES summaries, else omitted (its id
    # recorded in the stamp). Distinct signatures therefore keep
    # full detail even when they arrive after dozens of repeats,
    # and the result fits the cap by construction.
    is_full = [False] * len(prepared)
    is_summary = [False] * len(prepared)
    omitted: list[str] = []
    total = 2  # JSON list brackets
    kept_count = 0
    summary_count = 0
    for i in priority:
        # Every kept entry after the first also carries one comma
        # separator in the serialized list; count it in the greedy
        # total or the result can exceed the cap by up to
        # (kept_entries - 1) chars (run76 v003: 36,007 vs 36,000).
        separator = 1 if kept_count else 0
        if total + separator + full_sizes[i] <= _REPLAN_FAILED_NODES_MAX_CHARS:
            is_full[i] = True
            total += separator + full_sizes[i]
            kept_count += 1
        elif (
            summary_count < _REPLAN_SUMMARY_MAX_ENTRIES
            and total + separator + summary_sizes[i]
            <= _REPLAN_FAILED_NODES_MAX_CHARS
        ):
            is_summary[i] = True
            summary_count += 1
            total += separator + summary_sizes[i]
            kept_count += 1
        else:
            omitted.append(str(prepared[i].get("id", "")))
    result = [
        prepared[i] if is_full[i] else summaries[i]
        for i in range(len(prepared))
        if is_full[i] or is_summary[i]
    ]
    stamp = {
        "original_chars": original_chars,
        "original_count": len(entries),
        "full_entries": sum(1 for flag in is_full if flag),
        "summarized_entries": sum(1 for flag in is_summary if flag),
        "omitted_node_ids": omitted,
    }
    return result, stamp


def _brief_truncate_strings(value: Any, limit: int) -> Any:
    """A deep copy of a memory record with every string truncated."""
    if isinstance(value, str):
        return _brief_truncate_text(value, limit)
    if isinstance(value, dict):
        return {k: _brief_truncate_strings(v, limit) for k, v in value.items()}
    if isinstance(value, list):
        return [_brief_truncate_strings(v, limit) for v in value]
    return value


def _bound_memory(
    memory: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """Bound the brief's memory payload (see the section note).

    Returns (memory, None) unchanged at or under the cap. Above it:
    the raw captured output inside approach.key_params is dropped
    (output keys, never approach identity), then the newest records
    — memory arrives newest-first — are kept while they fit.
    """
    original_chars = _serialized_chars(memory)
    if original_chars <= _REPLAN_MEMORY_MAX_CHARS:
        return memory, None
    prepared: list[dict[str, Any]] = []
    for record in memory:
        if not isinstance(record, dict):
            prepared.append(record)
            continue
        bounded = dict(record)
        approach = bounded.get("approach")
        if isinstance(approach, dict):
            approach = dict(approach)
            key_params = approach.get("key_params")
            if isinstance(key_params, dict):
                approach["key_params"] = {
                    k: v
                    for k, v in key_params.items()
                    if k not in _BRIEF_OUTPUT_INPUT_KEYS
                }
            bounded["approach"] = approach
        prepared.append(bounded)
    kept: list[dict[str, Any]] = []
    total = 2
    for record in prepared:
        size = _serialized_chars(record) + 1
        if total + size <= _REPLAN_MEMORY_MAX_CHARS:
            kept.append(record)
            total += size
    if not kept and prepared:
        # A single newest record larger than the whole cap: keep it
        # with its strings truncated rather than losing it whole.
        record = prepared[0]
        for limit in (1024, 512, 256, 128, 64):
            record = _brief_truncate_strings(record, limit)
            if _serialized_chars([record]) <= _REPLAN_MEMORY_MAX_CHARS:
                break
        kept = [record]
    stamp = {
        "original_chars": original_chars,
        "original_count": len(memory),
        "kept_records": len(kept),
        "omitted_records": len(memory) - len(kept),
    }
    return kept, stamp
