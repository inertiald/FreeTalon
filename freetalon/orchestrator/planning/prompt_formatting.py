"""Brief/intent prompt formatting, _grounded_skeleton, plan_envelope_schema, and formatter plumbing."""
from __future__ import annotations

import ast
from contextlib import contextmanager
from dataclasses import dataclass, replace as dataclass_replace
from collections import Counter
import json
import os
import re
import shlex
import sys
import hashlib
import heapq
import textwrap
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Collection
from pydantic import ValidationError
from ..contract_clauses import (
    _CLOSED_METHODS,
    _EXTRA_METHOD_HANDLERS,
    _PRESENCE_ONLY_CRITERION_TYPES,
    _clause_has_probes,
    CLAUSES_METADATA_KEY,
    clause_coverage_errors,
    clause_delta_errors,
    clauses_for_specs,
    frozen_clause_preflight_warnings,
    clauses_from_metadata,
    delta_clause_coverage,
    landed_clause_ids,
    format_clauses_block,
    format_replan_clauses_block,
    blanket_405_dispatch_gaps,
    cross_method_dispatch_gaps,
    handler_construction_gaps,
    generated_test_safety_gaps,
    handler_surface_gaps,
    node_clause_declaration,
    normalize_clause_id_declarations,
    probe_suspect_map,
)
from ..executor import (
    _PYTEST_VALUE_FLAGS,
    _command_runs_full_suite,
    _positional_args,
)
from ..grounding import (
    attribute_grounding_violations,
    edit_grounding_violations,
    import_grounding_findings,
)
from ..scoped_edits import (
    ScopedEdit,
    ScopedEditError,
    apply_scoped_edits,
    collect_scoped_edit_errors,
    parse_scoped_edits,
    python_syntax_error,
)
from ..llm_guards import response_repetition_census as _response_repetition_census
from ..llm_guards import response_repetition_detail as _response_repetition_detail
from ..intake import (
    PLANNER_NUM_CTX,
    LLMBackendError,
    LLMPreflightError,
    LLMResponseError,
    LLMSettings,
    call_llm,
    json_truncation_diagnosis,
    last_transport_metadata,
    parse_json_object,
)
from ..repo_index import (
    build_repo_index,
    dotted_module_relpaths,
    resolve_repo_root,
    duplicate_scaffold_error,
    existing_file_inventory,
    format_existing_file_inventory,
    format_repo_context,
    format_spec_context,
    framework_in_text,
    goal_named_specs,
    package_lineage_overlap,
    qualified_def_names,
)
from ..chunked_emission import (
    ChunkedEmissionError,
    build_plan_manifest as _build_plan_manifest,
    chunked_emission_enabled as _chunked_flag,
    validate_plan_manifest as _validate_plan_manifest,
)
from ..lineage import record_fill_outcome, record_fill_prompt
from ..run_store import RunStore, new_run_id
from ..measure import (
    CRITERION_COMMAND_TIMEOUT_S,
    CRITERION_CUSTOM_CHECK,
    CRITERION_EXIT_CODE,
    CRITERION_FILE_EXISTS,
    CRITERION_FILE_MATCHES,
    CRITERION_METRIC,
    CRITERION_TESTS_PASS,
    VERDICT_FAIL,
    custom_checkers,
    measurement_failed_detail,
)
from ..memory import node_payload, normalize_payload
from ..stagnation import (
    FILL_STAGNATION_NOTE_PREFIX,
    FillStagnationTracker,
    RepairStagnationTracker,
    StalledFillError,
    StalledRepairError,
    RunStagnationBudget,
    current_run_budget,
    fill_stagnation_enabled,
    fill_stagnation_limit,
    repair_fingerprint,
    repair_stagnation_enabled,
    repair_stagnation_limit,
)
from ..localized_recovery import (
    ACTION_BLOCKED,
    ACTION_POLICY_SWITCH,
    DeltaAccounting,
    LocalizedRecoveryBlockedError,
    RecoveryLedger,
    ReplanFreeze,
    SequentialRepairPlan,
    _json_object_from_text,
    apply_delta,
    attach_completion_accounting,
    attach_delta_accounting,
    delta_failing_node_ids,
    delta_repair_prompt,
    extract_plan_nodes,
    freeze_apply,
    freeze_observe,
    joint_constraint_block,
    localized_recovery_enabled,
    parse_delta_nodes,
    sequential_constraint_block,
    signature_codes,
    validator_node_id_from_message,
)
from ..models import ExecutionPlan, PlanNode, PlanStatus, TaskIntent
from ..substitutions import node_substitution_declaration
from ..prompts import (
    FORMATTER_SYSTEM_PROMPT,
    LOCAL_REPAIR_SYSTEM_PROMPT,
    NODE_SHAPE_EXAMPLE,
    PLANNER_SYSTEM_PROMPT,
    REPLAN_SYSTEM_PROMPT,
    planner_system_prompt,
    replan_system_prompt,
)
from ..tool_registry import (
    CODE_FILE_SUFFIXES,
    KNOWN_CLAW_NAMES,
    is_code_path,
    is_placeholder_content,
    metrics_reported_by,
)
from ..prompts import SCOPED_EDIT_REPAIR_SYSTEM_PROMPT as _SCOPED_EDIT_PROMPT


def _format_brief_for_prompt(brief: dict[str, Any]) -> str:
    """Render a re-plan brief as prose lines, never as JSON.

    The brief used to be pasted verbatim (``Re-plan brief JSON: {...}``),
    including the memory records as JSON objects. At temperature 0 the
    model copies the JSON it last saw: in the /health retry #2 the replan
    returned an experiment-memory record verbatim as the nodes array.
    Prose carries the same facts — the unchanged goal and its exact
    thresholds, the failed nodes with their exact measurements, the
    relevant memory as lessons, the remaining budget — with nothing
    copyable. (Same fix family as the intent prose rendering in 04b76e1.)
    Cycle 5: a failed node's entry also carries "diagnostics" — the
    bounded tail of the node's own captured output, extracted by the
    judge — rendered as its own block under the node's line. It is
    output the node produced in this run, not a command or a memory
    record, and the failing assertion it names is exactly what the
    planner needs to change the substance instead of re-emitting it.
    """
    lines = ["Re-plan brief:"]
    goal = brief.get("goal", {})
    if isinstance(goal, dict):
        if goal.get("objective"):
            lines.append(f"Goal: {goal['objective']}")
        for measure in goal.get("success_measures") or []:
            if isinstance(measure, dict):
                lines.append(
                    f"Success measure: {measure.get('name', '')} — "
                    f"{measure.get('metric', '')} {measure.get('op', '')} "
                    f"{measure.get('value', '')}"
                )
        budget = goal.get("budget") or {}
        if isinstance(budget, dict) and budget:
            lines.append(
                "Goal budget: "
                + "; ".join(f"{key}={value}" for key, value in budget.items())
            )
        if goal.get("risk_class"):
            lines.append(f"Risk class: {goal['risk_class']}")
        for condition in goal.get("stop_conditions") or []:
            lines.append(f"Stop condition: {condition}")
        for action in goal.get("irreversible_actions") or []:
            lines.append(f"Irreversible action (needs a gate): {action}")
    elif isinstance(goal, str) and goal:
        lines.append(f"Goal: {goal}")
    lines.append(
        f"Plan: {brief.get('plan_id', '')} (version {brief.get('plan_version', '')})"
    )
    pinned_contract, _pin_errors = _normalize_contract(
        brief.get("module_contract")
    )
    if pinned_contract:
        lines.append("")
        lines.append(_render_contract_block(pinned_contract, pinned=True))
    for node in brief.get("failed_nodes") or []:
        if not isinstance(node, dict):
            continue
        lines.append(
            f"Failed node {node.get('id', '')}: {node.get('objective', '')} "
            f"(claw: {node.get('assigned_claw', '')}). "
            f"Hypothesis: {node.get('hypothesis', '')}. "
            f"Measurement: {_describe_measurement(node.get('measurement') or {})}. "
            f"Error: {node.get('error', '') or 'none'}."
        )
        diagnostics = node.get("diagnostics")
        if isinstance(diagnostics, str) and diagnostics:
            lines.append(
                f"Captured output from failed node {node.get('id', '')} "
                f"(tail):\n{diagnostics}"
            )
        repeated = node.get("repeated_diagnostic")
        if isinstance(repeated, str) and repeated:
            lines.append(
                f"Repeated failure: node {node.get('id', '')} produced "
                f"the same failure already briefed for plan version "
                f"{node.get('repeated_from_version', '')}: {repeated}. "
                "The previous delta plan did not remove it; change what "
                "produces this result, not just the steps around it."
            )
    # Re-plan anchoring (2026-11-23): the judge's computed record —
    # the failing tests by name, the stagnation verdict when that
    # set is identical to the previous brief's, and the produced-file
    # lists. Rendered only when the judge stamped the fields and
    # they are non-empty: a brief without them (every brief shape
    # before this change) renders byte-identically to before.
    failing_tests = brief.get("failing_tests") or []
    if failing_tests:
        lines.append(
            "Failing tests (named by the system from the failed "
            "nodes' captured output): "
            + ", ".join(str(test) for test in failing_tests)
        )
    stagnation = brief.get("stagnation")
    if isinstance(stagnation, dict) and stagnation.get("failing_tests"):
        last_change = stagnation.get("last_change_files") or []
        lines.append(
            "Stagnation (system): the failing tests above are "
            "IDENTICAL to the failing tests briefed for plan version "
            f"{stagnation.get('unchanged_since_version', '')} — they "
            "failed before the last change and they failed after it. "
            "The last change modified: "
            + (", ".join(str(target) for target in last_change) or "(no files)")
            + ". A further change confined to those same files is "
            "unlikely to move them. Widen the suspect set — the "
            "modules the failing tests exercise, the tests "
            "themselves, and the files listed below — instead of "
            "rewriting the same files again."
        )
    # BACKLOG #151 Fix C: a first-hit stagnation rejection comes
    # back as feedback on the retry brief (the loop stamps the
    # judge's gate message here verbatim). Rendered only when
    # stamped; a brief without it renders exactly as before.
    stagnation_feedback = brief.get("stagnation_feedback")
    if isinstance(stagnation_feedback, str) and stagnation_feedback:
        lines.append(
            "Stagnation feedback (system): your previous delta "
            "plan for this brief was rejected by the stagnation "
            f"gate: {stagnation_feedback} That rejection was "
            "feedback, not a verdict -- this retry is the one "
            "chance to answer it. Do not resubmit the same "
            "approach: change the mechanism, or widen the write "
            "set to the unexamined suspects the gate names."
        )
    # Command-grounding feedback (2026-12-20): a command-repair
    # salvage refused by tree-grounding rides back into the rebrief
    # (the loop stamps the refusal, with the tree-resolved candidate
    # derived from the delta's own test write, here). Rendered only
    # when stamped; a brief without it renders exactly as before.
    grounding_feedback = brief.get(
        "command_repair_grounding_feedback"
    )
    if isinstance(grounding_feedback, str) and grounding_feedback:
        lines.append(
            "Command-grounding feedback (system): "
            f"{grounding_feedback}. Do not target a unittest "
            "module that does not exist in the standing tree."
        )
    # BACKLOG #159 (F1, from the #158 diagnosis): the loop's
    # re-brief feedback -- #154(c) stamps this key when a whole-task
    # re-plan call fails and judge re-plan budget remains, but until
    # #159 nothing rendered it into any prompt, so the re-briefed
    # rounds re-ran byte-identical prompts and deterministically
    # replayed the first round's failure. Rendered only when
    # stamped; a brief without it renders byte-identically to
    # before. This is the sole brief-rendering site, so both
    # _replan_with_rebrief call sites in the loop (the ordinary
    # re-plan and the #151 stagnation-feedback retry, both of which
    # call replan_from_brief) receive it through here.
    replan_feedback = brief.get("replan_failure_feedback")
    if isinstance(replan_feedback, str) and replan_feedback:
        lines.append(
            f"Re-plan failure feedback (system): {replan_feedback}"
        )
    # BACKLOG #164 (A-1): the judge's repair-noop feedback --
    # a previous re-plan version declared repair targets and
    # materialized no change on them, and the judge counted it
    # a failed attempt (see note_repair_noop). Rendered only
    # when stamped; a brief without it renders byte-identically
    # to before.
    repair_noop_feedback = brief.get("repair_noop_feedback")
    if isinstance(repair_noop_feedback, str) and repair_noop_feedback:
        lines.append(repair_noop_feedback)
    # Regression facts (campaign build #18): the judge's computed
    # record of checks that were green in an earlier plan version
    # and are red in the version this brief answers — ground the
    # run already had and lost (arm #27: a v2 repair made the
    # wrong-method probe flows green, a v4 rewrite dropped the
    # handler, and nothing ever told the planner). Rendered only
    # when the judge stamped the field and it is non-empty; a
    # brief without it renders byte-identically to before.
    regression_facts = brief.get("regression_facts") or []
    if regression_facts:
        lines.append(
            "Regressed checks (system): the checks below were "
            "GREEN in an earlier plan version and are FAILING in "
            "the version this brief answers — the current tree "
            "lost ground an earlier version had. Restore them "
            "while fixing the failures above; a delta that trades "
            "one for the other has not progressed:"
        )
        for entry in regression_facts:
            if not isinstance(entry, dict):
                continue
            line = (
                f"- {entry.get('label', '')}: green in plan "
                f"version {entry.get('green_in_version', '')}, "
                f"failing in plan version "
                f"{entry.get('current_version', '')}"
            )
            detail = entry.get("detail")
            if isinstance(detail, str) and detail:
                line += f" — {detail}"
            lines.append(line)
    never_revised = brief.get("never_revised_files") or []
    if never_revised:
        lines.append(
            "Files produced by earlier plan versions that the most "
            "recent version did not revise: "
            + ", ".join(str(target) for target in never_revised)
        )
    missing_declared = brief.get("missing_declared_files") or []
    if missing_declared:
        lines.append(
            "Files declared as write targets by an earlier plan "
            "version but missing on disk (declared, never produced): "
            + ", ".join(str(target) for target in missing_declared)
        )
    # Contract clauses (campaign build #3): the judge's computed
    # list of clauses the frozen contract list still shows as
    # unverified — obligations no failing test may ever have
    # exercised. Rendered only when the judge stamped the field
    # and it is non-empty; a brief without it renders as before.
    uncovered_clauses = brief.get("uncovered_clauses") or []
    if uncovered_clauses:
        lines.append(
            "Uncovered contract clauses (system): the contract's "
            "frozen clause list is not yet verified for the clauses "
            "below. They stay open until a node implements them, a "
            "verification node proves them, and the system's probes "
            "pass — whether or not any failing test names them. "
            "Target them in the delta plan and keep every node's "
            "inputs.clauses declarations accurate:"
        )
        for entry in uncovered_clauses:
            if not isinstance(entry, dict):
                continue
            reasons = "; ".join(
                str(reason) for reason in entry.get("reasons") or []
            )
            lines.append(
                f"- {entry.get('id', '')} ({entry.get('heading', '')}): "
                f"{reasons}"
            )
    # Escalation conversion (campaign build #6): when the judge's
    # escalation was converted into this re-plan, the brief says so,
    # with the timeout diagnostics (the wall the last version hit)
    # and the clause-probe failures verbatim (the system's own
    # checks, outside the plan's tests). Rendered only when the
    # loop stamped the fields and they are non-empty; a brief
    # without them renders byte-identically to before.
    conversion = brief.get("escalation_conversion")
    if isinstance(conversion, dict) and conversion:
        lines.append(
            "Escalation converted (system): the judge escalated "
            f"({conversion.get('original_reason', '')}) but re-plan "
            "budget remained, so the run was NOT ended \u2014 this "
            "re-plan replaces the escalation. The failure is "
            "informative: address its evidence below, or the delta "
            "plan meets the same wall."
        )
    timeout_records = brief.get("timeout_diagnostics") or []
    if timeout_records:
        lines.append(
            "Timeout diagnostics (system): these nodes hit their "
            "hard timeout on every attempt \u2014 what they ran "
            "against did not finish (a hang, not a slow pass):"
        )
        for entry in timeout_records:
            if not isinstance(entry, dict):
                continue
            lines.append(
                f"- {entry.get('node_id', '')}: command "
                f"{entry.get('command')!r} timed out after "
                f"{entry.get('timeout_s', '')}s "
                f"(attempts: {entry.get('attempts', '')})"
            )
            # BACKLOG #160 (F5): the varied retry's per-test output
            # names where the run stopped — the last test started
            # is the hang suspect, and the brief says so instead of
            # carrying dots only. Rendered only when the judge's
            # diagnostics record carries the field.
            hanging = entry.get("hanging_test")
            if isinstance(hanging, str) and hanging:
                lines.append(
                    f"  Last test started before the timeout "
                    f"(hang suspect): {hanging}"
                )
    # BACKLOG #160 (F7): brief-side target steering for the
    # timeout shape. When the brief names NO failing tests and no
    # test-suspect determination was made, nothing has been shown
    # defective in the tests — yet at 5d2ec08 verification run 1
    # the planner spent all 15 re-plan attempts writing only a
    # test file, cycling through the three guards that bind that
    # shape, while a legal implementation-write shape existed.
    # The steering states the bind and names the repair targets:
    # the implementation files of the unverified clauses, stamped
    # by the judge (implementation_repair_targets). Rendered only
    # when the judge stamped targets and the brief is in this
    # shape; any other brief renders byte-identically to before.
    repair_targets = brief.get("implementation_repair_targets") or []
    if (
        not failing_tests
        and (timeout_records or conversion)
        and repair_targets
    ):
        lines.append(
            "Target steering (system): this brief names no "
            "failing tests — the failure is a timeout, so no test "
            "has been shown defective and no test file is a "
            "suspect. A delta that writes only test files is NOT "
            "a legal repair shape for this brief: it cannot "
            "satisfy the open clauses' coverage, and an "
            "\"implements\" declaration on a test-only node is "
            "rejected. Repair the implementation instead — the "
            "implementation files of the unverified clauses are "
            "this delta's targets: "
            + ", ".join(str(target) for target in repair_targets)
            + ". Declare those clauses in the \"implements\" "
            "list of the node that writes the implementation "
            "file, and re-run the verification on a node that "
            "declares them under \"verifies\"."
        )
    probe_failure_records = brief.get("contract_probe_failures") or []
    if probe_failure_records:
        lines.append(
            "Contract probe failures (system, verbatim): the "
            "system's deterministic probes against the produced "
            "tree failed \u2014 defects in the produced code, "
            "independent of the plan's own tests:"
        )
        for record in probe_failure_records:
            if not isinstance(record, dict):
                continue
            lines.append(
                f"- {record.get('clause_id', '')} "
                f"[{record.get('probe', '')}]: {record.get('detail', '')}"
            )
    # Campaign build #12: the derived suspect — when the failed
    # flows all exercised one produced file, that file and its
    # failed flows are the delta's target list, named as such so
    # the planner aims at the flows even when the repair seams
    # declined. Rendered only when the loop stamped the map;
    # a brief without it renders byte-identically to before.
    probe_suspect = brief.get("probe_suspect")
    if isinstance(probe_suspect, dict) and probe_suspect:
        lines.append(
            "Probe suspect (system): every failed flow above "
            f"exercised one produced file — "
            f"{probe_suspect.get('file', '')}. Treat that file "
            "and its failed flows as this delta's target list:"
        )
        for entry in probe_suspect.get("flows") or []:
            if not isinstance(entry, dict):
                continue
            lines.append(
                f"- {entry.get('flow', '')}: {entry.get('detail', '')}"
            )
    measurements = brief.get("measurements") or []
    if measurements:
        lines.append("Measurements so far:")
        for measurement in measurements:
            lines.append(f"- {_describe_measurement(measurement)}")
    memory = brief.get("memory") or []
    if memory:
        lines.append("Relevant past experiments (do not repeat a recorded failure):")
        for record in memory:
            lines.append(f"- {_describe_memory_record(record)}")
    remaining = brief.get("remaining_budget") or {}
    if isinstance(remaining, dict) and remaining:
        lines.append(
            "Remaining budget: "
            + "; ".join(f"{key}={value}" for key, value in remaining.items())
        )
    if brief.get("instruction"):
        lines.append(f"Instruction: {brief['instruction']}")
    return "\n".join(lines)


def _goal_text_from_brief(brief: dict[str, Any]) -> str:
    """The goal's objective text from a re-plan brief, for route matching."""
    goal = brief.get("goal", {})
    if isinstance(goal, dict):
        return str(goal.get("objective", "") or "")
    if isinstance(goal, str):
        return goal
    return ""


def _existing_module_definitions(path: str | Path) -> list[str]:
    """Qualified def names of an existing parseable module, or [].

    The grounding counterpart of _scaffold_overwrite_errors: the guard
    rejects a module-scale scaffold that drops at least half (and at
    least three) of an existing module's definitions, but until retry
    #28 nothing ever TOLD the model what those definitions are — the
    repo context lists only top-level names, so the nested definitions
    (for freetalon/api.py, 10 of its 12) were invisible until the
    guard named the first eight dropped ones in a rejection. Returns
    [] when there is nothing to preserve: the file does not exist (a
    new file), does not parse (already broken — the checks that own
    that state judge writes to it), or has fewer than four qualified
    definitions (the guard's own floor: too little structure to judge
    a rewrite, so no preservation contract is stated for it either).
    """
    try:
        source = Path(path).read_text(encoding="utf-8")
    except OSError:
        return []
    names = qualified_def_names(source)
    if len(names) < 4:
        return []
    return names


_STRUCTURE_FULL_SOURCE_MAX_CHARS = 10_000


_STRUCTURE_SKELETON_MAX_CHARS = 8_000


def _module_skeleton(source: str) -> str:
    """A module's signature skeleton: real lines, bodies elided.

    Every def/class header is reproduced verbatim from the source —
    decorators included, multi-line signatures whole — so the
    indentation and nesting shown are the file's own. A body holding
    no nested definition collapses to a single ``...`` line at the
    body's indentation; a body holding nested definitions keeps its
    statements' first lines around them, so a nested class appears
    exactly where the file defines it. Module-level imports are
    kept verbatim and other module-level statements are reduced to
    their first line. Returns "" when the source does not parse.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return ""
    lines = source.splitlines()

    def _segment(start: int, end: int) -> list[str]:
        return lines[start - 1 : end]

    def _first_line(node: ast.stmt) -> list[str]:
        seg = _segment(node.lineno, node.end_lineno or node.lineno)
        if not seg:
            return []
        return [seg[0] + (" ..." if len(seg) > 1 else "")]

    def _emit_def(
        node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef,
    ) -> list[str]:
        start = node.lineno
        for decorator in node.decorator_list:
            start = min(start, decorator.lineno)
        if node.body and node.body[0].lineno > node.lineno:
            header_end = node.body[0].lineno - 1
        else:
            header_end = node.end_lineno or node.lineno
        header = _segment(start, header_end)
        while header and not header[-1].strip():
            header.pop()
        out = list(header)
        if not node.body or node.body[0].lineno == node.lineno:
            return out  # one-liner: the header IS the whole definition
        out.extend(_emit_body(node.body))
        return out

    def _emit_body(body: list[ast.stmt]) -> list[str]:
        has_defs = any(
            isinstance(
                stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
            )
            for stmt in body
        )
        if not has_defs:
            if body:
                return [" " * body[0].col_offset + "..."]
            return []
        out: list[str] = []
        for stmt in body:
            if isinstance(
                stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
            ):
                out.extend(_emit_def(stmt))
            else:
                out.extend(_first_line(stmt))
        return out

    out: list[str] = []
    for stmt in tree.body:
        if isinstance(stmt, (ast.Import, ast.ImportFrom)):
            out.extend(
                _segment(stmt.lineno, stmt.end_lineno or stmt.lineno)
            )
        elif isinstance(
            stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
        ):
            if out:
                out.append("")
            out.extend(_emit_def(stmt))
        else:
            out.extend(_first_line(stmt))
    return "\n".join(out)


def _cap_skeleton(skeleton: str) -> str:
    """Bound a skeleton for the prompt, marking any truncation.

    Only the illustrative structure is capped; the qualified
    definition list the grounding also carries is never truncated.
    """
    if len(skeleton) <= _STRUCTURE_SKELETON_MAX_CHARS:
        return skeleton
    cut = skeleton.rfind("\n", 0, _STRUCTURE_SKELETON_MAX_CHARS)
    if cut <= 0:
        cut = _STRUCTURE_SKELETON_MAX_CHARS
    return (
        skeleton[:cut]
        + "\n# ... (structure truncated here — the definition list "
        "above is complete)"
    )


def _grounded_module_source(path: str | Path) -> str | None:
    """Source of an existing parseable module at the guard's floor.

    The shared gate for the structure grounding: None when the file
    does not exist, does not parse, or has fewer than four qualified
    definitions — the same conditions under which
    _existing_module_definitions returns [].
    """
    try:
        source = Path(path).read_text(encoding="utf-8")
    except OSError:
        return None
    if len(qualified_def_names(source)) < 4:
        return None
    return source


def _existing_module_structure(path: str | Path) -> tuple[str, str] | None:
    """(kind, text) structure grounding for an existing module, or None.

    kind is "source" — the module's full current source — when it
    fits the prompt budget (_STRUCTURE_FULL_SOURCE_MAX_CHARS), else
    "skeleton" — the capped signature skeleton. None under the same
    conditions as _existing_module_definitions.
    """
    source = _grounded_module_source(path)
    if source is None:
        return None
    if len(source) <= _STRUCTURE_FULL_SOURCE_MAX_CHARS:
        return ("source", source)
    return ("skeleton", _cap_skeleton(_module_skeleton(source)))


def _existing_module_skeleton(path: str | Path) -> str:
    """The capped signature skeleton of an existing module, or "".

    The extension-steering block always carries the skeleton form,
    even when the shape block carried the full source: the repair
    decision needs the layout beside the dropped list, and the
    skeleton is the bounded form of it. "" under the same
    conditions as _existing_module_definitions.
    """
    source = _grounded_module_source(path)
    if source is None:
        return ""
    return _cap_skeleton(_module_skeleton(source))


def _sibling_test_module(index: Any, module: str) -> Path | None:
    """The repo's existing test module for a module, or None.

    The repo's own convention: freetalon/api.py is tested by
    tests/test_api.py — test_<stem>.py in a tests/ directory at
    the repo root. The repo index walks only the package, so the
    sibling is resolved on disk: the conventional location first,
    then a bounded walk for the same name elsewhere in the tree
    (the package itself, VCS internals, the venv, and the model
    store pruned). Existence is all that is claimed here; the
    caller reads and parses the file.
    """
    wanted = f"test_{Path(module).stem}.py"
    root = Path(index.root)
    conventional = root / "tests" / wanted
    if conventional.is_file():
        return conventional
    pruned = {".git", ".venv", "models", "__pycache__", Path(module).parts[0]}
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in pruned)
        if wanted in filenames:
            found.append(Path(dirpath) / wanted)
    if not found:
        return None
    found.sort(key=lambda p: (len(p.parts), p.as_posix()))
    return found[0]


def _test_module_construction(source: str) -> str:
    """The construction excerpt of a test module too big to show whole.

    Imports, module-level statements and helpers, and every test
    class's setUp/tearDown, verbatim — the parts that show how the
    subject is built and reached. The test methods themselves are
    omitted: the pattern being taught is construction, not
    assertion. Capped like the structure skeleton.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return ""
    pieces: list[str] = []
    for node in tree.body:
        if isinstance(
            node,
            (
                ast.Import,
                ast.ImportFrom,
                ast.Assign,
                ast.AnnAssign,
                ast.FunctionDef,
                ast.AsyncFunctionDef,
            ),
        ):
            segment = ast.get_source_segment(source, node)
            if segment:
                pieces.append(segment)
        elif isinstance(node, ast.ClassDef):
            methods = [
                child
                for child in node.body
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
                and child.name
                in ("setUp", "tearDown", "setUpClass", "tearDownClass")
            ]
            segments = [
                segment
                for segment in (
                    ast.get_source_segment(source, method) for method in methods
                )
                if segment
            ]
            if segments:
                pieces.append(
                    f"class {node.name}:\n" + "\n\n".join(segments)
                )
    excerpt = "\n\n".join(pieces)
    if len(excerpt) <= _STRUCTURE_SKELETON_MAX_CHARS:
        return excerpt
    cut = excerpt.rfind("\n", 0, _STRUCTURE_SKELETON_MAX_CHARS)
    if cut <= 0:
        cut = _STRUCTURE_SKELETON_MAX_CHARS
    return excerpt[:cut] + "\n# ... (construction excerpt truncated here)"


def _sibling_test_grounding(index: Any, module: str) -> str:
    """Grounding: how the repo's own tests construct the module's subject.

    The route grounding shows the model the serving module's
    source but never its tests, so the model invents the subject's
    construction — and invents it wrong: across re-runs #9-#10 the
    models produced four distinct broken constructions of the API
    handler (a bare RequestHandlerClass(), a MagicMock spec,
    _httpd.Handler(), RequestHandlerClass missing its server
    argument) while tests/test_api.py, never shown, constructs the
    server correctly. The sibling test module rides along in the
    shape: whole, when it fits the same full-source budget as the
    serving module itself; as its construction excerpt when it
    does not. "" when the module has no sibling test module.
    """
    path = _sibling_test_module(index, module)
    if path is None:
        return ""
    try:
        source = path.read_text(encoding="utf-8")
    except OSError:
        return ""
    try:
        ast.parse(source)
    except SyntaxError:
        return ""
    if len(source) <= _STRUCTURE_FULL_SOURCE_MAX_CHARS:
        body, form = source.rstrip(), "full current source"
    else:
        body, form = _test_module_construction(source), "construction excerpt"
    if not body:
        return ""
    return (
        f"EXISTING TESTS — {path} already tests this module. Node "
        "2's tests must construct the subject the way these tests "
        "do: copy their construction — what they build, in what "
        "order, and how they reach the running subject — instead "
        "of inventing a construction of your own (a construction "
        "these tests do not use, like instantiating an inner "
        "class of the subject directly, does not run). The test "
        f"module's {form} is below."
        f"\n```python\n{body}\n```"
    )


def _route_goal_shape(
    goal_text: str | None,
    repo_root: str | Path | None = None,
    *,
    delta: bool = True,
) -> str:
    """A concrete node shape for a goal naming an existing API route.

    When the goal names a route, the plan has a known shape — edit the
    serving module, write tests, start the server, call the live route
    on the API port — so the prompt hands the model a NEW structure to
    produce instead of leaving it to discover the shape by trial and
    error inside a 3-attempt budget (retry #5 burned attempts 1-2 on
    the fake before the engagement error fired) or to re-serialize the
    brief's failed steps as JSON (retry #4 replan 1 echoed the brief's
    delta steps verbatim). ``delta`` says whether the plan is a re-plan
    delta ("the delta plan must follow this shape") or a first attempt
    ("the plan must follow this shape"). Returns "" when the goal
    names no route.
    """
    if not goal_text:
        return ""
    index = build_repo_index(repo_root)
    named = _routes_named_in_goal(goal_text, index)
    if not named:
        return ""
    plan_word = "delta plan" if delta else "plan"
    lines = [f"ROUTE GOAL — the {plan_word} must follow this shape:"]
    for route, module in named:
        # Absolute repo path, not the relative module name: the model
        # must not have to guess which directory the code lives in
        # (retry #9 named the module under the workspace path instead).
        module_path = str(index.root / module)
        edit = (
            f"node 1 edits {module_path} (scaffold claw, or a bash heredoc) to "
            f"implement the endpoint"
        )
        handler = index.route_handlers.get(route)
        if handler is not None:
            # Retry #13: the shape said "implement the endpoint" and the
            # model read that as "write a new app" -- twice, in Flask.
            # Name the edit as a branch on the handler that already serves
            # the route, so the valid move is concrete.
            edit += f" — add a {route} branch to {handler}"
        lines.append(
            f"- {route} is served by {module_path} on port {index.api_port}: "
            f"{edit}; node 2 writes the tests (scaffold or "
            f"heredoc) and runs them; node 3 starts the API server — from "
            f"the repo root run cd {index.root} && ./.venv/bin/python -m "
            f"freetalon.cli start (it daemonizes itself; stop a stale "
            f"server first with ./.venv/bin/python -m freetalon.cli stop) "
            f"and wait until curl -sf http://localhost:{index.api_port}"
            f"{route} answers; node 4 verifies live with "
            f"curl http://localhost:{index.api_port}{route}. The live curl "
            f"cannot pass unless a node starts the server first — nothing "
            f"serves port {index.api_port} until then. Do NOT probe "
            f"another service's {route} path, and do NOT echo a JSON answer. "
            f"Do NOT re-serialize these instructions as JSON — they are "
            f"guidance, not output; your output is a NEW 'nodes' array."
        )
    # Retry #28: attempts 2 and 3 were parse-clean scaffolds that
    # REPLACED the serving module with a new smaller one (dropping 11
    # and 8 of its 12 definitions) and were rejected by the overwrite
    # guard — the model was never told what the module contains. The
    # repo context names only top-level definitions, so the nested
    # ones were invisible until a rejection listed them. Name every
    # qualified definition of each serving module here, with the
    # preservation contract the guard enforces, so the first attempt
    # already knows the full-module shape it must produce.
    # Retry #31: the block now teaches the anchored edit as the
    # PREFERRED shape, with the preservation contract kept as the
    # fallback for a plain full-content scaffold: retry #30's model,
    # told to produce the full-module shape, emitted a comment stub
    # instead — the module now reaches the scaffold by construction
    # (parse_planner_response materializes the edit against the
    # current file), so this block only has to teach the model to
    # name an anchor and write the one definition.
    seen_modules: set[str] = set()
    for _route, module in named:
        if module in seen_modules:
            continue
        seen_modules.add(module)
        module_path = str(index.root / module)
        definitions = _existing_module_definitions(module_path)
        if not definitions:
            continue
        anchor_hint = ""
        module_source = _grounded_module_source(module_path)
        if module_source is not None:
            for route_name, route_module in named:
                if route_module != module:
                    continue
                anchor_name = _route_branch_anchor(module_source, route_name)
                if anchor_name is not None:
                    anchor_hint = (
                        f" For this goal the natural anchor is "
                        f"{anchor_name!r}: 'replace' it with its "
                        f"extended version."
                    )
                    break
        lines.append(
            f"EXISTING MODULE — {module_path} already exists with "
            f"{len(definitions)} definitions: "
            + ", ".join(definitions)
            + ". Node 1 EXTENDS this module — it does not write a new "
            "one. PREFER an anchored edit for node 1: its scaffold "
            "inputs carry \"anchor\" (ONE definition name from the "
            "list above — the definition the change belongs to), "
            "\"position\" (\"replace\" substitutes that definition; "
            "\"after\"/\"before\" insert a new sibling next to it), "
            "and \"content\" holding ONLY the new code — for "
            "\"replace\", the anchored definition's complete new "
            "version, def line included — written at the exact "
            "indentation that definition has in the file. The system "
            "applies the edit to the current file, so every other "
            "definition is preserved by construction — do NOT retype "
            "the whole module."
            + anchor_hint
            + " A plain full-content scaffold is still accepted, but "
            "then its content must be the full updated module: every "
            "definition listed above, kept in the same place with the "
            "same nesting (a name like A.B.C is defined inside B, "
            "which is defined inside A — keep it there), plus the new "
            "code. A scaffold that omits a listed definition deletes "
            "it and is rejected."
        )
        # Retry #30: names alone left the model guessing the layout
        # (retry #29 hoisted the nested Handler class to module
        # level twice and once wrote it as a dotted class name).
        # Show the structure itself — the full source when it fits
        # the prompt budget, else the signature skeleton — with
        # the file's real indentation, so the nesting is copied,
        # not inferred. Retry #31: the structure's job is now to let
        # the model choose the edit's anchor and copy the exact
        # indentation the new code must fit — the edit itself is
        # materialized against this file, so nothing in it needs to
        # be retyped.
        structure = _existing_module_structure(module_path)
        if structure is not None:
            kind, text = structure
            if kind == "source":
                lines.append(
                    "The module's full current source is below. Use "
                    "it to choose the edit's anchor and to copy the "
                    "exact indentation and surrounding code the new "
                    "code must fit — you do NOT retype it: the "
                    "system starts from this file and applies your "
                    "anchored edit to it."
                    f"\n```python\n{text.rstrip()}\n```"
                )
            else:
                lines.append(
                    "The module's structure is below, with its real "
                    "indentation (a line containing only ... stands "
                    "for a definition's existing body — when your "
                    "anchored edit replaces that definition, write "
                    "its real new body; never copy a ... "
                    "line as a body). Definitions nested in the "
                    "file appear nested here — anchor names use "
                    "exactly this nesting (A.B.C is defined inside "
                    "B, which is defined inside A)."
                    f"\n```python\n{text}\n```"
                )
        # Cycle 14: the module's tests ride along with its source —
        # the model has always been shown how the endpoint is
        # served, never how the repo constructs it in a test, and
        # the invented constructions are the campaign's terminal
        # defect (see _sibling_test_grounding).
        tests_block = _sibling_test_grounding(index, module)
        if tests_block:
            lines.append(tests_block)
    # Retry #25: attempt 1's scaffold plan was good code and failed
    # ONLY on two interpreter strings the model composed from prose —
    # a bare `python` in a step-2 criterion command and
    # `./venv/bin/python` (missing the dot) in the step-3 start
    # command — even though the route line above and every rejection
    # named ./.venv/bin/python. The model copies shapes reliably and
    # composes strings unreliably, so the exact commands also ride in
    # the shape as quoted, copyable slots: the test run as a bash
    # command, the same string as an exit_code criterion's command,
    # and the server start as a bash command.
    lines.append(
        "COMMANDS — copy these character-for-character; do not retype "
        "the interpreter path. The repo venv interpreter is "
        "./.venv/bin/python (with the dot): bare `python` does not "
        "exist on Ubuntu, and ./venv/bin/python is not a real path — "
        "both are rejected. Run the tests with the bash command "
        f"\"cd {index.root} && ./.venv/bin/python -m unittest "
        "discover -s tests\" — and when an exit_code criterion carries "
        "a \"command\", use that same string as the criterion's "
        "command. Start the server with the bash command "
        f"\"cd {index.root} && ./.venv/bin/python -m freetalon.cli "
        "start\"."
    )
    return "\n".join(lines)


def _format_intent_for_prompt(intent: TaskIntent) -> str:
    """Render a TaskIntent as plain prose lines for the planner prompt.

    The planner prompt must never end with a copyable JSON object: with
    temperature 0 the model echoes whatever JSON it last saw in the prompt.
    That is what happened in the /health retry — Gemma returned the
    TaskIntent JSON verbatim 3/3 times instead of a plan DAG. Prose lines
    carry the same facts with nothing to copy. (Same fix family as the
    Nov 14 intake echo, where the few-shot JSON example was removed and
    the request was reframed as a "User Request:" line followed by
    "JSON Output:".)
    """
    lines = [
        f"Goal: {intent.goal}",
        f"Project type: {intent.project_type}",
    ]
    if intent.capabilities:
        lines.append(f"Capabilities to use: {', '.join(intent.capabilities)}")
    constraints = dict(intent.constraints or {})
    workspace = constraints.pop("workspace", None)
    if workspace:
        lines.append(f"Workspace: {workspace}")
    if constraints:
        pairs = "; ".join(f"{key}={value}" for key, value in constraints.items())
        lines.append(f"Other constraints: {pairs}")
    if intent.missing_inputs:
        lines.append(f"Missing inputs: {', '.join(intent.missing_inputs)}")
    else:
        lines.append("Missing inputs: none")
    return "\n".join(lines)


def _describe_failed_output(response_text: str) -> str:
    """Summarize a rejected planner output WITHOUT quoting it back.

    Pasting the failed output into the repair prompt reinforces the echo:
    at temperature 0 the model copies the JSON it last saw, so a repair
    round that re-presents the echoed TaskIntent JSON just produces the
    same echo again. The repair prompt gets a classification instead —
    enough to tell the model what went wrong, with nothing copyable.
    """
    try:
        payload = parse_json_object(sanitize_llm_output(response_text))
    except Exception:
        return "text that is not valid JSON."
    keys = ", ".join(sorted(str(key) for key in payload))
    if "nodes" in payload:
        return f"a JSON object with keys {keys} whose 'nodes' failed validation."
    return f"a JSON object with keys {keys} and no 'nodes' array."


_REQUIRED_NODE_FIELDS = ("objective", "assigned_claw", "inputs", "criteria")


def _node_field_names(response_text: str) -> set[str]:
    """Field names present on the nodes of a planner reply, best-effort."""
    try:
        payload = parse_json_object(sanitize_llm_output(response_text))
    except Exception:
        return set()
    nodes = payload.get("nodes")
    if not isinstance(nodes, list):
        return set()
    fields: set[str] = set()
    for node in nodes:
        if isinstance(node, dict):
            fields.update(str(key) for key in node)
    return fields


def _dropped_fields_note(prev_text: str | None, cur_text: str) -> str:
    """Name required fields the previous attempt had and this one dropped.

    Returns "" when there is no previous attempt, when either reply is
    not parseable JSON, or when nothing was dropped. Field names only --
    no quoted content -- so the note cannot feed an echo the way pasting
    the failed output would.
    """
    if not prev_text:
        return ""
    dropped = [
        field
        for field in _REQUIRED_NODE_FIELDS
        if field in _node_field_names(prev_text)
        and field not in _node_field_names(cur_text)
    ]
    if not dropped:
        return ""
    quoted = ", ".join(f"'{field}'" for field in dropped)
    return (
        f"Your previous attempt had {quoted} on its nodes; do not drop "
        f"them — every node needs all of: id, objective, depends_on, "
        f"assigned_claw, inputs, outputs, acceptance, criteria.\n"
    )


_CONTENT_DEFECT_CODES = frozenset(
    {
        "scaffold_parse",  # scaffold content does not parse
        "heredoc_parse",  # a bash-written Python payload does not parse
        "placeholder_scaffold",
        "placeholder_stub",
        "placeholder_bash",
        "placeholder_delta",  # materialized edit whose delta is placeholder-only
        "placeholder_value",  # bare Ellipsis assigned as a value (cycle 6)
        "missing_target",  # scaffold node names no target file (cycle 7)
        "static_standin",  # hardcoded literal answers
        "framework",  # Flask / FastAPI over a stdlib module
        "scaffold_overwrite",  # retention guard: drops existing definitions
        "elision",  # elided module content
        "anchored_edit",  # materialization defects (bad anchor/indent/shape)
        "scope_widening",  # repair left the rejected plan's scope (cycle 2)
    }
)


_PLACEHOLDER_SKELETON_CODES = frozenset(
    {"placeholder_delta", "placeholder_scaffold", "placeholder_bash"}
)


def _previous_plan_used_scaffold(response_text: str) -> bool:
    """True when the failed planner output edited a file via the scaffold claw."""
    try:
        payload = parse_json_object(sanitize_llm_output(response_text))
    except Exception:
        return False
    nodes = payload.get("nodes")
    if not isinstance(nodes, list):
        return False
    return any(
        isinstance(node, dict)
        and node.get("assigned_claw") in ("scaffold", "file_writer")
        for node in nodes
    )


def _shape_steering_block(
    response_text: str, codes: Collection[str]
) -> str:
    """Steer a repair back to a scaffold shape that was one fix away.

    Returns "" unless the previous output used the scaffold claw AND
    its rejection carries no content-defect code (see
    _CONTENT_DEFECT_CODES): only then was the plan's shape right,
    with its defects confined to command/criterion strings.
    Retry #25: without this, the repair after the interpreter-only
    rejection abandoned the scaffold for sed -i one-liners that
    failed shell quoting and pattern grounding. The decision keys
    off the rejection's structured codes (A/B refactor) — the
    message-substring version of this test produced the retry-#28
    and retry-#33 contradictions.
    """
    if not _previous_plan_used_scaffold(response_text):
        return ""
    if _CONTENT_DEFECT_CODES & set(codes):
        return ""
    return (
        "\nYour previous plan's SHAPE was right: it made the code "
        "edit with the scaffold claw, and none of its code was "
        "rejected — the only defects are the command/criterion "
        "strings named above. Keep the same plan shape and the same "
        "code; fix ONLY the named strings, copying the corrected "
        "commands character-for-character (the interpreter is "
        "./.venv/bin/python). Do NOT abandon the scaffold edit for a "
        "different mechanism (such as a sed -i text substitution) to "
        "work around a command-string defect.\n"
    )


def _extension_steering_block(
    response_text: str,
    codes: Collection[str],
    repo_root: str | Path | None = None,
) -> str:
    """The concrete in-place pattern for a repair after an overwrite rejection.

    Retry #28: attempts 2 and 3 scaffolded parse-clean REPLACEMENTS of
    the serving module (dropping 11 and 8 of its 12 definitions). The
    repair prompt they produced carried only the guard's error text —
    which truncates the dropped list at eight names — and the
    shape-steering block actively blessed the replacement (now fixed:
    the guard's phrase is a content-defect marker, so that block stays
    silent). This block recomputes the failed scaffold against the
    module on disk with the guard's own thresholds and hands the
    repair round the FULL dropped list (no truncation), the module's
    FULL definition list, and the concrete pattern to copy. Retry
    #30: the block also appends the module's signature skeleton
    (real indentation, bodies elided) — the names alone left the
    nesting to guesswork. Retry #31: the pattern is now the anchored
    edit (anchor + position + only the new code, materialized
    against the current file by parse_planner_response, so the
    dropped definitions return by construction) — the full updated
    module remains only as the fallback the guard accepts. Returns
    "" unless the rejection carries the guard's code
    ('scaffold_overwrite' — A/B refactor: the trigger used to be the
    guard's distinctive phrase in the message text) and a
    scaffold node in the failed output recomputes to a guard-scale
    drop.
    """
    if "scaffold_overwrite" not in codes:
        return ""
    try:
        payload = parse_json_object(sanitize_llm_output(response_text))
    except Exception:
        return ""
    raw_nodes = payload.get("nodes")
    if not isinstance(raw_nodes, list):
        return ""
    root = resolve_repo_root(repo_root)
    blocks: list[str] = []
    for raw in raw_nodes:
        if not isinstance(raw, dict):
            continue
        if raw.get("assigned_claw") not in ("scaffold", "file_writer"):
            continue
        inputs = raw.get("inputs")
        if not isinstance(inputs, dict):
            continue
        outputs = raw.get("outputs")
        target = (
            inputs.get("file_path")
            or inputs.get("path")
            or (outputs[0] if isinstance(outputs, list) and outputs else None)
        )
        content = inputs.get("content")
        if not isinstance(target, str) or not target:
            continue
        if not isinstance(content, str):
            continue
        if Path(target).suffix.lower() != ".py":
            continue
        try:
            ast.parse(content)
        except SyntaxError:
            continue  # the parse check owns unparseable content
        existing_names = _existing_module_definitions(
            _resolve_plan_target(target, root)
        )
        if not existing_names:
            continue
        scaffold_names = qualified_def_names(content)
        # A/B refactor: no fragment-scale floor here either — the
        # recompute mirrors the guard's own thresholds, and the
        # guard no longer exempts small scaffolds (defect 1).
        kept = set(scaffold_names)
        dropped = [name for name in existing_names if name not in kept]
        if len(dropped) < 3 or len(dropped) * 2 < len(existing_names):
            continue  # below the guard's own firing thresholds
        # Retry #30: the dropped names map onto the layout only if
        # the layout is in the block — append the module's skeleton
        # (always the skeleton form: bounded, and the repair needs
        # the nesting beside the dropped list, not the bodies).
        skeleton = _existing_module_skeleton(
            _resolve_plan_target(target, root)
        )
        structure_part = ""
        if skeleton:
            structure_part = (
                " The module's structure, with its real indentation "
                "(a line containing only ... stands for a "
                "definition's existing body), is:\n"
                f"```python\n{skeleton}\n```"
            )
        blocks.append(
            f"\nEXISTING-MODULE EXTENSION — node '{raw.get('id')}' "
            f"scaffolds {target}, which already exists. Your scaffold "
            f"dropped these {len(dropped)} existing definitions: "
            + ", ".join(dropped)
            + f". The module's full definition list is: "
            + ", ".join(existing_names)
            + ". Rewrite the node as an ANCHORED EDIT of the module "
            "instead of a whole-file scaffold: inputs \"anchor\" (the "
            "ONE definition from that list the change belongs to — "
            "for a route branch, the handler method that serves the "
            "route), \"position\": \"replace\", and \"content\" "
            "holding ONLY that definition's complete new code, at "
            "the indentation it has in the file. The system applies "
            "the edit to the current file, so the dropped definitions "
            "return by construction — do NOT retype the whole module. "
            "If you write a full scaffold again instead, it must be "
            "the FULL updated module: every definition in that list, "
            "kept in the same place with the same nesting (a name "
            "like A.B.C is defined inside B, which is defined inside "
            "A — it stays there; do not move a definition to the top "
            "level, rename it, or drop it), plus your new code added "
            "— a scaffold that omits an existing definition is "
            "rejected again."
            + structure_part
            + "\n"
        )
    return "".join(blocks)


def _materialization_steering_block(
    response_text: str,
    codes: Collection[str],
    repo_root: str | Path | None = None,
) -> str:
    """The concrete edit-form pattern for a repair after a materialization rejection.

    Retry #33: after a materialization rejection (retry #32's
    output 3: the anchored edit's delta dedented to column 0), the
    repair prompt carried only the rejection text — whose tail is
    the generic _EDIT_SHAPE_EXAMPLE — while the concrete steering
    that fires after an overwrite-guard rejection
    (_extension_steering_block: full lists, the skeleton, the
    named pattern) stayed silent, because its trigger is the
    guard's phrase alone; and the shape-steering block actively
    misfired (its markers now include the materialization stems,
    so it stays silent too). What was left was a prohibition-
    shaped prompt, and the repair round abandoned the edit form
    for a full-content Flask scaffold — the outputs 4 of retries
    #30, #31, and #32 all end there. This block mirrors the
    extension block for the edit-form failure: it recomputes the
    failed edit against the module on disk and hands the repair
    round the module's FULL definition list, the anchor's own
    indentation, the module's skeleton (real indentation, bodies
    elided), and the keep-the-edit-form pattern. Returns ""
    unless the rejection is a materialization rejection (it
    carries the 'anchored_edit' code — A/B refactor: the trigger
    used to be the materialization stems in the message text) and an
    edit-form node in the failed output targets a module that
    grounds (existing, parseable, at the guard's four-definition
    floor). The placeholder-delta rejection is excluded: it is
    cheap, and its repair round already answers with the grounded
    skeleton.
    """
    if "placeholder_delta" in codes:
        return ""
    if "anchored_edit" not in codes:
        return ""
    try:
        payload = parse_json_object(sanitize_llm_output(response_text))
    except Exception:
        return ""
    raw_nodes = payload.get("nodes")
    if not isinstance(raw_nodes, list):
        return ""
    root = resolve_repo_root(repo_root)
    blocks: list[str] = []
    for raw in raw_nodes:
        if not isinstance(raw, dict):
            continue
        if raw.get("assigned_claw") not in ("scaffold", "file_writer"):
            continue
        inputs = raw.get("inputs")
        if not isinstance(inputs, dict):
            continue
        if "anchor" not in inputs and "position" not in inputs:
            continue
        outputs = raw.get("outputs")
        target = (
            inputs.get("file_path")
            or inputs.get("path")
            or (outputs[0] if isinstance(outputs, list) and outputs else None)
        )
        if not isinstance(target, str) or not target:
            continue
        if Path(target).suffix.lower() != ".py":
            continue
        resolved = _resolve_plan_target(target, root)
        existing_names = _existing_module_definitions(resolved)
        if not existing_names:
            continue
        anchor = inputs.get("anchor")
        indent_part = ""
        if isinstance(anchor, str) and anchor.strip():
            try:
                source_text = resolved.read_text(encoding="utf-8")
            except OSError:
                source_text = ""
            for span_name, _start, _end, span_indent in _definition_spans(
                source_text
            ):
                if span_name == anchor:
                    indent_part = (
                        f" — {span_indent} spaces for {anchor!r}, "
                        "the anchor you used"
                    )
                    break
        skeleton = _existing_module_skeleton(resolved)
        structure_part = ""
        if skeleton:
            structure_part = (
                " The module's structure, with its real indentation "
                "(a line containing only ... stands for a "
                "definition's existing body), is:\n"
                f"```python\n{skeleton}\n```"
            )
        blocks.append(
            f"\nANCHORED-EDIT REPAIR — node '{raw.get('id')}' "
            f"anchors an edit on {target}, which already exists, "
            "and the edit was rejected for the defect named above. "
            "KEEP the anchored-edit form and fix only that defect "
            "in the edit's delta — do NOT replace the edit with a "
            "whole-file scaffold, and do NOT rewrite the module "
            "in a different framework. The edit's inputs are "
            "\"anchor\" (the ONE definition from the module's "
            "list the change belongs to), \"position\", and "
            "\"content\" holding ONLY the new code for that "
            "definition, at the indentation it has in the file"
            f"{indent_part}. The module's full definition list "
            f"is: {', '.join(existing_names)}. The system applies "
            "the edit to the current file, so every other "
            "definition is preserved by construction."
            + structure_part
            + "\n"
        )
    return "".join(blocks)


def _grounded_move_for_goal(goal_text: str | None, repo_root: str | Path | None) -> str:
    """The grounded-move sentence(s) for a route goal, or "".

    Used when the repair loop gives up on empty plans (retry #16): the
    escalation names the valid move instead of failing silently on an
    empty reply. Builds the index from repo_root (the checkout holding
    this package when None).
    """
    if not goal_text:
        return ""
    try:
        index = build_repo_index(repo_root)
    except OSError:
        return ""
    return _grounded_move_text(index, goal_text)


_SKELETON_ROUTE_FIELDS: dict[str, tuple[tuple[str, str | None], ...]] = {
    "/health": (
        ("service_status", None),
        ("ollama_reachable", "bool"),
        ("gpu_temperature", "(int, float)"),
    ),
}


def _anchored_delta_sketch(
    module_source: str, anchor: str, route: str
) -> str | None:
    """The grounded skeleton's step-1 delta: real code, never prose.

    Retry #32: the delta blank used to be instruction prose ("#
    Write the COMPLETE new version of ... here ... Do NOT write a
    TODO comment") with the branch riding as commented lines, and
    retry #31's model copied it into the edit's content verbatim —
    the second consecutive echo of whatever prose occupied an
    example's content slot (retry #30 echoed the old step-1 the
    same way). The blank became the anchored definition's REAL
    current source — signature and full body sliced verbatim from
    the module at the anchor's span (decorators included), at its
    true file indentation.

    Retry #32 also rebuilt the route branch in code form when its
    body was a single ``return <call>(..., {dict})``: the real
    dict bound to a payload name, one ``payload["<field>"] = ...``
    line per derived field (_SKELETON_ROUTE_FIELDS), the real
    call returning the payload — the ``...`` values as open slots
    the step-1 guidance told the model to replace with real
    computations. Cycle 7 removes the rebuild: across five live
    runs the model copied the sketch verbatim, slots and all,
    every time — a worked form the model can copy is a form it
    WILL copy, and the slot lines taught the placeholder shape
    the rest of the harness then had to reject (cycle 6's
    placeholder_value names it). The sketch is now the definition
    exactly as it stands, for every branch shape; the extension
    is the model's own code to write — the step-1 guidance names
    the fields and demands the computations. A verbatim copy of
    the sketch materializes as the module unchanged: the
    anchored-edit contract accepts any complete version of the
    definition, and whether the goal's change is in it is judged
    by the plan's own tests at execution, not by a planning gate
    (cycle 7 built that gate and reverted it — the suite's
    grounded fixtures encode the replace contract across ~98
    pins, and the cycle's rule is to change the ask, not add a
    gate). ``route`` no longer shapes the sketch (the guidance
    reads the fields table); it stays in the signature for the
    call site. Returns None when the anchor has no span in the
    source.
    """
    for span_name, span_start, span_end, _span_indent in _definition_spans(
        module_source
    ):
        if span_name == anchor:
            lines = module_source.splitlines()
            return "\n".join(lines[span_start - 1 : span_end])
    return None


def _grounded_skeleton(
    goal_text: str | None,
    repo_root: str | Path | None = None,
    workspace: str | None = None,
    *,
    after: str = "empty",
) -> str:
    """A concrete fill-in-the-blanks plan skeleton for a route goal, or "".

    Retry #16: after an informative failure the re-planner returned
    {"nodes": []} five times in a row — the ROUTE GOAL shape in prose was
    not enough to get it writing again. A skeleton lowers the generation
    burden to filling in the code: the node ids, claws, file paths, and
    criteria are already there, mirroring the grounded plan shape (edit
    the serving module, write + run the tests, start the server, curl
    the live route).
    The skeleton is a SHAPE to complete, not a plan to copy verbatim:
    every "# TODO" line must be replaced with real code, and a TODO
    comment copied into a scaffold is rejected by the placeholder guard
    (it would overwrite the existing module with a comment stub), so a
    verbatim copy cannot slip through as a plan. Step-1 shows the
    existing branch as a commented sketch — the route literal and the
    response fields named, read from the real module — so the model has
    real code to extend instead of a blank to fill (retry #17: the
    model followed the skeleton shape but filled it with placeholder
    comments). A verbatim copy of the sketch is still placeholder-only
    (all comment lines), so the guard rejects it, cheaply. Retry #30:
    the model copied the sketch verbatim anyway — completing the old
    step-1 meant retyping the whole module under a "write the FULL
    module" instruction, and the copied sketch WAS its answer — so
    step-1 is now an anchored edit (retry #31): the blank is the ONE
    handler definition the route lives in, named by its qualified
    anchor, with the sketch riding as the delta's comment blank; a
    verbatim copy is a comment-only delta, which materialization
    rejects as placeholder content. Retry #31: the model copied
    THAT blank too — it used the anchored edit correctly (the named
    anchor, position "replace") but filled the content with the
    blank's instruction prose, its re-wrap dropping the '#'
    markers from the prose lines so the placeholder checks missed
    it and materialization rejected it at the indentation gate,
    naming the wrong defect at full price. Retry #32: the delta is
    no longer prose at all — it is the anchored definition's real
    current code with the route branch extended in code form
    (_anchored_delta_sketch), and the instructions live in the
    step-1 guidance AROUND the slot. A verbatim copy now copies
    plausible code at the right indentation, which materialization
    judges on content like any other delta. Cycle 7: five live runs
    copied the slot sketch verbatim anyway — the guidance said
    "replace the slots" and the model returned the slots — so the
    sketch no longer extends the branch at all: step-1's content is
    the definition exactly as it stands, and the guidance names the
    fields and demands the computations as the model's own code
    (see _anchored_delta_sketch).
    Step-2's test is runnable real code, not a stub (retry #21): the old
    skeleton showed a "# TODO: replace this comment with the real test
    code" heredoc, and the model copied the TODO verbatim into its plan
    — twice in one call. The test starts the API server in-process on an
    ephemeral port (the pattern in tests/test_api.py), so it runs with
    plain `python3 <file>` and no live server, and it asserts the fields
    the goal asks the endpoint to report, so it fails on the unextended
    endpoint and passes once the endpoint is extended. ``after`` names
    what the previous reply was ("empty" or "placeholder") so the
    lead-in never tells the model its reply was empty when it was a
    placeholder stub, or vice versa.
    Returns "" when the goal names no existing route.
    """
    if not goal_text:
        return ""
    try:
        index = build_repo_index(repo_root)
    except OSError:
        return ""
    named = _routes_named_in_goal(goal_text, index)
    if not named:
        return ""
    route, module = named[0]
    module_path = str(index.root / module)
    handler = index.route_handlers.get(route)
    if handler is not None:
        edit = (
            f"Extend {module_path} in place — add a {route} branch to {handler}"
        )
    else:
        edit = f"Extend {module_path} in place to implement {route}"
    test_path = (
        f"{str(workspace).rstrip('/')}/test_health.py"
        if workspace
        else str(index.root / "tests" / "test_health.py")
    )
    branch = index.route_branches.get(route)
    anchor: str | None = None
    if branch is not None:
        # The existing branch, as a commented sketch the model extends:
        # the route literal and the response fields are named, so the
        # model has real code to complete instead of a blank TODO — and
        # a verbatim copy is still placeholder-only (all comment lines),
        # so the guard rejects it instead of letting it through.
        sketch = "\n".join(f"#     {line}" for line in branch.splitlines())
        # Retry #31: step-1 is an anchored edit, not a full-module
        # scaffold. Retry #30's model copied this skeleton's old
        # step-1 verbatim — the commented sketch under a "Write the
        # FULL module" instruction — as its scaffold content (a
        # comment stub, rejected as a placeholder): completing the
        # old blank meant retyping a 219-line module. The blank is
        # now the ONE definition the change belongs to — the route
        # handler's qualified name, derived from the branch's
        # position in the real module. Retry #32: the blank itself
        # is no longer instruction prose with the sketch riding as
        # comments — retry #31's model copied that prose into the
        # edit's content — it is the definition's real code with
        # the branch extended in code form
        # (_anchored_delta_sketch); the instructions live in the
        # step-1 guidance below, around the slot, never in it.
        # When no anchor is derivable (module unreadable or
        # unparseable, branch outside any definition), step-1
        # keeps the legacy full-content form below.
        # Cycle 7: the sketch is the definition exactly as it
        # stands — the retry-#32 branch rebuild (the payload
        # slots) is gone, because the model copied it verbatim in
        # five live runs; the extension is the model's own code
        # to write, and the step-1 guidance below carries the
        # field names and the computation demand instead.
        anchor_indent = 0
        delta_sketch: str | None = None
        try:
            module_source: str | None = Path(module_path).read_text(
                encoding="utf-8"
            )
        except OSError:
            module_source = None
        if module_source is not None:
            anchor = _route_branch_anchor(module_source, route)
            if anchor is not None:
                for span_name, _span_start, _span_end, span_indent in (
                    _definition_spans(module_source)
                ):
                    if span_name == anchor:
                        anchor_indent = span_indent
                        break
                delta_sketch = _anchored_delta_sketch(
                    module_source, anchor, route
                )
                if delta_sketch is None:
                    anchor = None
        if anchor is not None and delta_sketch is not None:
            content = delta_sketch
        else:
            anchor = None
            content = (
                f"# Extend {module_path} in place — add the fields the goal asks "
                f"for to the existing {route} branch in {handler}:\n"
                f"{sketch}\n"
                "# Write the FULL module with the extended branch — the scaffold "
                "replaces the whole file, so a fragment alone is not a plan.\n"
                "# Do NOT write a TODO comment — a comment-only scaffold is rejected."
            )
    else:
        content = f"# TODO: replace this comment with the real code — {edit.lower()}"
    if anchor is not None:
        step1_inputs: dict[str, Any] = {
            "file_path": module_path,
            "anchor": anchor,
            "position": "replace",
            "content": content,
        }
        # Cycle 7: the fields the extended branch must report are
        # named here, in the guidance — the sketch itself no longer
        # carries them as "..." slots (the model copied the slots
        # verbatim in five live runs). The demand is for the model's
        # own computations, in the anti-fabrication voice the
        # stand-in checks already use.
        fields = [
            field for field, _types in _SKELETON_ROUTE_FIELDS.get(route, ())
        ]
        fields_guidance = ""
        if fields:
            fields_guidance = (
                " The extended branch must also report "
                + ", ".join(fields)
                + ": write the real code that computes each one "
                "inside the definition — probe the service or run "
                "the command the goal names and parse its output; "
                "where a probe can fail, attempt it and report "
                "None (False for a yes/no field) when it fails. "
                "Never assign an invented constant for a value "
                "that exists only by measuring it — a fabricated "
                "reading is a wrong answer, not a shortcut — and "
                "never assign \"...\" (a placeholder, rejected by "
                "name at planning)."
            )
        step1_guidance = (
            "Step-1 is an anchored edit of the serving module: its "
            "\"content\" is the anchored definition's current code, "
            f"exactly as it stands in the file today — the {route} "
            "branch is NOT extended yet. Return the complete new "
            "version of the anchored definition (def line included, "
            "at its indentation in the file — "
            f"{anchor_indent} spaces) with the {route} branch "
            "extended to report what the goal asks the endpoint to "
            "report, keeping the rest of the definition's code as "
            "it is; the system inserts it into the current module, "
            "so do not write the whole module. The content is code "
            "to extend, not text to copy back unchanged — a "
            "definition returned unchanged changes nothing, and "
            "the plan's own tests then fail the endpoint's new "
            "behavior at execution."
            + fields_guidance
        )
    else:
        step1_inputs = {"file_path": module_path, "content": content}
        step1_guidance = (
            "Step-1 shows the existing branch as a commented sketch "
            "— extend it with the fields the goal asks for and write the FULL "
            "module; do not copy the sketch's comment lines into the scaffold."
        )
    # Step-2's test is runnable real code (see the docstring): the old
    # skeleton's TODO heredoc was copied verbatim into the model's plan
    # twice in retry #21. The field assertions follow the route's
    # derived response fields (_SKELETON_ROUTE_FIELDS — for /health
    # the goal's three reported items under the established
    # HEREDOC_TEST fixture's key names); any other route gets the
    # generic ok/status assertions, so the test stays correct for
    # routes whose fields the goal does not name.
    field_assertions = "".join(
        f'        self.assertIn("{field}", data)\n'
        + (
            f'        self.assertIsInstance(data["{field}"], {types})\n'
            if types is not None
            else ""
        )
        for field, types in _SKELETON_ROUTE_FIELDS.get(route, ())
    )
    test_code = (
        "import json\n"
        "import sys\n"
        "import tempfile\n"
        "import unittest\n"
        "import urllib.request\n"
        "from pathlib import Path\n"
        "\n"
        f'sys.path.insert(0, "{index.root}")\n'
        "\n"
        "from freetalon.api import HiveAPIServer\n"
        "from freetalon.config import HiveConfig\n"
        "from freetalon.hive import HiveController\n"
        "\n"
        "\n"
        "class RouteEndpointTests(unittest.TestCase):\n"
        "    def setUp(self):\n"
        "        self.tmpdir = tempfile.TemporaryDirectory()\n"
        "        base = Path(self.tmpdir.name)\n"
        "        config = HiveConfig(\n"
        "            workspace=base,\n"
        '            state_path=base / "state.json",\n'
        '            audit_log_path=base / "audit.log",\n'
        "            worker_cap=2,\n"
        "            queue_multiplier=3,\n"
        "            poll_interval_seconds=0.02,\n"
        "        )\n"
        "        self.controller = HiveController(config)\n"
        "        self.controller.start()\n"
        '        self.server = HiveAPIServer(self.controller, "test-token")\n'
        '        self.server.start("127.' '0.0.1", 0)\n'
        "        port = self.server._httpd.server_address[1]\n"
        '        self.base = f"http://127.' '0.0.1:{port}"\n'
        "\n"
        "    def tearDown(self):\n"
        "        self.server.stop()\n"
        "        self.controller.stop()\n"
        "        self.tmpdir.cleanup()\n"
        "\n"
        "    def test_route_answers(self):\n"
        f'        with urllib.request.urlopen(f"{{self.base}}{route}", timeout=3) as resp:\n'
        "            status = resp.status\n"
        "            data = json.loads(resp.read())\n"
        "        self.assertEqual(status, 200)\n"
        '        self.assertTrue(data["ok"])\n'
        '        self.assertIn("status", data)\n'
        + field_assertions
        + "\n"
        "\n"
        'if __name__ == "__main__":\n'
        "    unittest.main()\n"
    )
    nodes: list[dict[str, Any]] = [
        {
            "id": "step-1",
            "objective": edit,
            "depends_on": [],
            "assigned_claw": "scaffold",
            "inputs": step1_inputs,
            "outputs": [module_path],
            "acceptance": [f"The {route} endpoint is implemented in {module_path}."],
            "criteria": [{"type": "file_exists", "path": module_path}],
        },
        {
            "id": "step-2",
            "objective": f"Write the tests for {route}",
            "depends_on": ["step-1"],
            "assigned_claw": "bash",
            "inputs": {
                "command": f"cat > {test_path} <<'EOF'\n{test_code}EOF"
            },
            "outputs": [test_path],
            "acceptance": [f"The tests for {route} exist."],
            "criteria": [{"type": "file_exists", "path": test_path}],
        },
        {
            "id": "step-3",
            "objective": f"Run the tests for {route}",
            "depends_on": ["step-2"],
            "assigned_claw": "bash",
            "inputs": {"command": f"python3 {test_path}"},
            "outputs": ["test results"],
            "acceptance": [f"The tests for {route} pass."],
            "criteria": [{"type": "exit_code", "equals": 0}],
        },
        {
            "id": "step-4",
            "objective": f"Start the API server for {route}",
            "depends_on": ["step-3"],
            "assigned_claw": "bash",
            "inputs": {
                "command": (
                    f"cd {index.root} && ./.venv/bin/python -m freetalon.cli "
                    f"stop; ./.venv/bin/python -m freetalon.cli start && "
                    f"for i in $(seq 1 30); do curl -sf "
                    f"http://localhost:{index.api_port}{route} && break; "
                    f"sleep 1; done; curl -sf "
                    f"http://localhost:{index.api_port}{route}"
                )
            },
            "outputs": ["API server running"],
            "acceptance": [f"The API server answers {route}."],
            "criteria": [{"type": "exit_code", "equals": 0}],
        },
        {
            "id": "step-5",
            "objective": f"Verify {route} live",
            "depends_on": ["step-4"],
            "assigned_claw": "bash",
            "inputs": {"command": f"curl -s http://localhost:{index.api_port}{route}"},
            "outputs": ["verification"],
            "acceptance": [f"{route} returns its JSON live."],
            "criteria": [{"type": "exit_code", "equals": 0}],
        },
    ]
    skeleton = json.dumps({"nodes": nodes}, indent=2)
    if after == "placeholder":
        lead = (
            "CONCRETE PLAN SKELETON — your previous reply was rejected as a "
            "placeholder stub (comment-only code that implements nothing). Do "
            "not return another placeholder. Complete the skeleton below with "
            "REAL code and REAL tests, then return the completed JSON as your "
            "output."
        )
    else:
        lead = (
            "CONCRETE PLAN SKELETON — your previous reply was an empty plan "
            "({\"nodes\": []}). Do not return an empty plan again. Complete the "
            "skeleton below with REAL code and REAL tests, then return the "
            "completed JSON as your output."
        )
    return (
        f"{lead} The skeleton is the SHAPE of your output, not instruction "
        "text to re-serialize: every \"# TODO\" line must be replaced with "
        f"real code. {step1_guidance} "
        "Step-2's test is runnable real code, not a stub — extend its "
        "assertions with the fields the goal asks the endpoint to report; "
        "do not replace it with a TODO comment. Copying a TODO comment "
        "into a scaffold will be rejected — the scaffold must contain the "
        f"real implementation.\n{skeleton}"
    )


_APPROACH_MARKERS: tuple[tuple[str, str], ...] = (
    (
        "Flask",
        "Do NOT write a Flask app — the serving module is built on stdlib "
        "http.server, not Flask. Instead, extend it in place: add a branch "
        "to the handler method that already serves the route, write the "
        "tests, and verify live with curl on the API port.",
    ),
    (
        "/tmp",
        "Do NOT repeat writing files under /tmp — code lives in the repo, "
        "not /tmp. Instead, write the module in the repo and the tests in "
        "the repo tests directory.",
    ),
    (
        "placeholder",
        "Do NOT scaffold a placeholder/comment-only stub over an existing "
        "module — write real code. Instead, extend the existing handler "
        "branch with the real implementation; a comment-only scaffold "
        "will be rejected again.",
    ),
    (
        "prose, not a shell command",
        "Do NOT write prose commands — write shell commands, not "
        "sentences. Instead, write a real shell command (a heredoc that "
        "writes real code, or a scaffold with real code) that performs "
        "the step.",
    ),
    (
        "hardcoded answer",
        "Do NOT echo a hardcoded JSON answer — run the real code or "
        "service and check ITS output. Instead, run the service and curl "
        "its live endpoint, and check the real response.",
    ),
    (
        # Retry #25: after the scaffold plan fell only on interpreter
        # paths, attempts 2/3 abandoned the scaffold for sed -i
        # one-liners editing api.py — the sed attractor. The marker is
        # the sed no-op rejection's own wording ("runs sed -i on ..."),
        # so a sed rejection anywhere in a call forbids the approach in
        # later repair prompts, and _repo_forbidden_approaches seeds it
        # for route goals from the start.
        "sed -i",
        "Do NOT edit a Python file with sed -i (or another in-place "
        "text substitution such as perl -pi) — a one-line substitution "
        "cannot write a real endpoint, and a pattern that does not "
        "match changes nothing while reporting success. Instead, write "
        "the edit with the scaffold claw (the full file with the real "
        "code) or a bash heredoc containing the real code.",
    ),
    (
        # Retry #28: attempts 2 and 3 answered the goal with a new,
        # smaller module in place of the existing one (dropping 11 and
        # 8 of its 12 definitions). The marker is the overwrite guard's
        # own wording ("drops N of the existing module's M
        # definitions"), so a guard rejection forbids the approach in
        # later repair prompts — and, via the returned
        # rejected_approaches metadata, in the replan that follows.
        "of the existing module's",
        "Do NOT replace an existing module with a new, smaller module "
        "— a scaffold overwrites the whole file, so every definition "
        "it omits is deleted. Instead, extend it with an anchored "
        "edit (anchor + position + only the new code — the system "
        "applies the edit to the current file), or scaffold the FULL "
        "updated module: every existing definition, kept in the same "
        "place with the same nesting, plus the new code.",
    ),
    (
        # Cycle 2: the scope lock's own key. A repair rejected for
        # leaving the rejected plan's file/dependency scope forbids
        # the approach in later repair prompts of the same call, the
        # same way the guard's rejection forbids module replacement.
        "scope",
        "Do NOT widen the plan's scope in a repair — no new files, "
        "no new dependencies. Instead, keep the rejected plan's "
        "file set and approach and fix the named defect; a wider "
        "plan must come from a re-plan, not a repair.",
    ),
)


_CODE_TO_APPROACH_KEY = {
    "framework": "Flask",
    "tmp_write": "/tmp",
    "placeholder_scaffold": "placeholder",
    "placeholder_stub": "placeholder",
    "placeholder_bash": "placeholder",
    "placeholder_delta": "placeholder",
    "prose_command": "prose, not a shell command",
    "static_standin": "hardcoded answer",
    "sed_noop": "sed -i",
    "sed_ban": "sed -i",
    "scaffold_overwrite": "of the existing module's",
    "scope_widening": "scope",
}


def _rejected_approaches(codes: Collection[str]) -> list[str]:
    """Approach names a rejection's error codes show the model already tried."""
    keys = {
        _CODE_TO_APPROACH_KEY[code]
        for code in codes
        if code in _CODE_TO_APPROACH_KEY
    }
    return [label for key, label in _APPROACH_MARKERS if key in keys]


def _forbidden_block(
    rejected_approaches: list[str],
    goal_text: str | None,
    repo_root: str | Path | None,
    repairs_used: int,
    max_repairs: int,
    spent_repair: bool,
) -> str:
    """The DO NOT repeat block for the repair prompt, with replacements.

    Retry #19: the attempt-3 repair prompt named Flask as forbidden and
    the live model wrote a Flask scaffold anyway. A bare prohibition
    does not steer a temperature-0 model whose prior for "implement a
    web endpoint" is "write a Flask app" — so each forbidden approach
    carries its concrete replacement (the labels in _APPROACH_MARKERS),
    the Flask entry is followed by the goal's grounded-move sentence
    when one exists, and the block states the consequence: a repeat is
    rejected again, and it spends a repair.
    """
    if not rejected_approaches:
        return ""
    items = "\n".join(f"- {approach}" for approach in rejected_approaches)
    grounded = ""
    if any("Flask app" in approach for approach in rejected_approaches):
        move = _grounded_move_for_goal(goal_text, repo_root).strip()
        if move:
            grounded = f"\n{move}\n"
    consequence = (
        "A plan that repeats a forbidden approach will be rejected again."
    )
    if spent_repair:
        consequence += (
            f" This is repair {repairs_used} of {max_repairs} — do not "
            "spend it on an approach that has already failed."
        )
    return (
        "\nDO NOT repeat approaches you have already tried and had "
        "rejected in this planning call:\n"
        f"{items}\n"
        f"{grounded}"
        f"{consequence}\n"
    )


def _repo_forbidden_approaches(
    goal_text: str | None, index: Any | None
) -> list[str]:
    """Approaches known-bad for this repo, regardless of this call's history.

    Retry #23: the replan branch ran twice (first time since the
    seeded-replan fix) but the seed was EMPTY both times — initial
    planning had zero rejections, so nothing was carried in, and the
    replan's first attempt was the Flask plan. The Flask prohibition
    and the placeholder prohibition are not call history: they are
    repo facts. When the goal names an existing route, the serving
    module is built on stdlib http.server, so writing a Flask app over
    it is always wrong, and a placeholder stub over an existing module
    is always a fake deliverable. Those two labels are seeded into
    every replan prompt for a route goal from the start, seeded or not.

    Retry #25 adds a third: editing the serving module with sed -i.
    When the scaffold plan fell only on interpreter paths, the repairs
    abandoned the scaffold for sed one-liners that failed shell quoting
    and pattern grounding — the sed attractor. A route goal's edit has
    a known-good mechanism (the scaffold claw with the full module, or
    a heredoc), so the in-place text substitution is seeded as
    known-bad for route goals too.
    """
    if not goal_text or index is None:
        return []
    if not _routes_named_in_goal(goal_text, index):
        return []
    markers = {"Flask", "placeholder", "sed -i"}
    return [label for marker, label in _APPROACH_MARKERS if marker in markers]


def _seed_forbidden_block(
    seed: list[str], goal_text: str | None, repo_root: str | Path | None
) -> str:
    """The DO NOT use block for a replan's FIRST prompt, with replacements.

    The seed previously only reached repair prompts (inside
    _call_llm_with_repair): a replan whose first attempt was the Flask
    plan was ACCEPTED before the seed was ever shown. Retry #23's
    replan 1 was exactly that — Flask, accepted, executed, failed at
    runtime. The seed block goes into the initial prompt too, with
    first-attempt wording: these approaches were already rejected for
    this goal (or are known-bad for this repo), and a plan that uses
    one will be rejected again. The labels carry their concrete
    replacements, like the repair-prompt block, and the Flask entry is
    followed by the goal's grounded move when one exists.
    """
    if not seed:
        return ""
    items = "\n".join(f"- {approach}" for approach in seed)
    grounded = ""
    if any("Flask app" in approach for approach in seed):
        move = _grounded_move_for_goal(goal_text, repo_root).strip()
        if move:
            grounded = f"\n{move}\n"
    return (
        "\nDO NOT use these approaches — they were already rejected for "
        "this goal (or are known-bad for this repo):\n"
        f"{items}\n"
        f"{grounded}"
        "A plan that uses a forbidden approach will be rejected again.\n"
    )


_PLANNER_NUM_CTX = PLANNER_NUM_CTX


_PLANNER_NUM_PREDICT = 16384


def plan_envelope_schema(
    *,
    require_contract: bool = False,
    strict_nodes: bool = False,
    clause_ids: Collection[str] | None = None,
    cap_prose_fields: bool = True,
) -> dict[str, Any]:
    """The plan envelope as a JSON Schema for Ollama's ``format``.

    Derived from the PlanNode contract, kept shallow on purpose
    (the survey's caveat: deeply nested schemas degrade on small
    models): the top level requires only the 'nodes' array; each
    node requires 'id' and 'objective' (PlanNode's two required
    fields) and types the remaining model-facing fields, with the
    claw name as an enum over the registry (plus "" — PlanNode's
    default, whose absence the claw validator names). 'inputs' and
    each criterion stay free-form objects: their shape is semantic,
    and the validators own it. Extra keys are not forbidden here —
    the schema guarantees the envelope, the validators judge the
    rest, and an over-tight grammar would only trade repairable
    rejections for degenerate compliance.

    ``status``, ``responds_to``, ``differs_by`` and ``reversible``
    are deliberately absent: all four are system-owned. In
    particular (BACKLOG #141) the model is no longer asked for
    ``reversible``: parse sets it deterministically from the goal
    contract's ``irreversible_actions`` (see
    parse_planner_response), because a free-emitted false on a
    read-only node paused unattended runs at a gate no caller
    could ever resume. Status is forced to DRAFT at
    materialization; responds_to / differs_by are written only by
    the repair path (the node-local repair in this module) as the
    system's own repair note, and the repeat checks read them as
    exactly that. The 2026-11-19 assessment measured the
    model-emitted versions at 93.6% of one run's entire planner
    output — one value degenerating into a 29,358-char repetition
    loop — with zero code consumers ever reading their content, so
    the model is no longer asked to produce them; parse strips them
    if they appear anyway (parse_planner_response).

    The optional top-level ``contract`` (the module contract: one
    entry per new module another file in the plan imports from) is
    the inverse case — the model IS asked to declare it, parse
    validates its shape and the plan's contents against it, and the
    validated form is pinned into the plan metadata under
    ``module_contract`` for the run's re-plans (see the module
    contract pinning section). It stays out of "required": most
    plans write no coupled new modules and need no contract.

    ``require_contract`` is the constrained re-ask variant (L1,
    2026-11-23): the same schema with ``contract`` promoted into
    "required" at minItems 1, each entry requiring ``module``
    plus a non-empty ``defines``. It exists for the single
    re-ask _call_llm_with_repair makes after an accepted plan
    couples new modules its declaration omitted: under the
    variant the decoder cannot emit the envelope without the
    array. It is never the default schema, so plans that couple
    nothing are not forced to invent hollow contract entries.

    The contract entry shape is defined once, below, and shared
    by both variants. Its ``defines`` items carry the
    bare-identifier pattern — ``_CONTRACT_NAME_RE.pattern``,
    referenced rather than copied, so the schema cannot drift
    from the pattern _normalize_contract enforces: contract
    names are bare identifiers end to end, and a dotted
    "Class.method" spelling is un-emittable under the
    constraint instead of merely rejected after the fact (exam
    re-arm #3's re-ask was discarded for exactly that spelling).
    ``module`` carries no pattern on purpose: _normalize_contract
    normalizes the spelling (whitespace, backslashes, a leading
    "./") before applying its own path check, so a schema
    pattern would forbid spellings the validator accepts.
    ``statuses`` items stay plain strings — the validator
    demands only non-empty strings there.

    ``strict_nodes`` (planner contract hardening, 2026-12-15) is
    the full-plan variant the planner installs on its own
    emission path (see _call_llm_with_repair): the banked edits'
    measured failure at 7e12949 was schema-legal empty fields —
    ``assigned_claw`` emitted as \"\" on every rejected node,
    ``criteria`` omitted entirely, clause declarations absent —
    12 of 12 Task B runs rejected on exactly those three classes
    and zero structural JSON errors. Under the strict variant the
    decoder cannot emit them: each node requires 'assigned_claw'
    (enum over the registry WITHOUT the \"\" default) and
    'criteria' (minItems 1, each item requiring a 'type' from the
    validator's own _CRITERION_TYPES), and 'inputs' types the
    'clauses' declaration object — implements/verifies items are
    strings, or the frozen clause ids themselves when
    ``clause_ids`` names them (the registry injected as
    structured data, not prose). Clause COVERAGE stays a
    validator rule: no per-node grammar can express a cross-node
    constraint. The default (non-strict) schema is unchanged --
    the formatter pass keeps it, since it legitimately restates
    content whose contract fields may already be settled
    elsewhere.

    QUEUE #183 (re-plan success slice 3): the delta-replan
    SKELETON path now installs the strict variant too (see
    _call_llm_with_repair). The e41f907 incumbent batch measured
    why the old exemption was wrong for that path: across 52
    parseable replan_skeleton attempts in 6 runs, 449 of 449
    emitted nodes carried ONLY id/objective/hypothesis --
    assigned_claw absent (the validator reads the absence as
    the "" default) and criteria absent -- while the initial
    strict-grammar pass-1 nodes were 21 of 21 complete. A delta
    node does NOT inherit its claw or criteria from the node it
    restates anywhere in code, and the re-plan prompt asks for
    a full delta plan ("Keep file_path, depends_on, criteria,
    and inputs.clauses as in a full delta plan"), so the fields
    the validator requires must be grammar-required on this
    path exactly as on the full-plan path. The formatter pass
    and every non-replan delta caller keep the default schema.
    """
    # QUEUE #181 (re-plan success slice 2): ``cap_prose_fields``
    # types the caps the validator already enforces
    # (_PROSE_FIELD_CAPS / _ACCEPTANCE_ENTRY_CAP) into the schema
    # as maxLength, so the decoder itself must close a prose
    # string at its cap instead of looping inside it. The b93c68b
    # batch's four degenerate re-plans all looped inside step_1's
    # hypothesis: an unbounded string is grammar-legal, so neither
    # the prompt-stated caps (#179) nor the post-parse validator
    # could act before the string closed -- and it never closed
    # (55k-85k chars, num_predict 16384). Installed first only
    # on the re-plan skeleton path (slice 2).
    # QUEUE #184 sweep P2: the caps are now the envelope DEFAULT
    # (cap_prose_fields=True), so every envelope caller -- full
    # plan, initial skeleton, delta re-plan, formatter re-emission
    # and the contract-constrained re-ask -- carries them, and a
    # new caller inherits them at build time instead of crashing
    # into the unbounded-string class on its own surface. The
    # audit (emission-surface-sweep-2026-12-17) named exactly
    # those uncapped callers; #179's prose-only caps had already
    # failed standalone (b93c68b, 42/102) for this reason.
    _prose_max: dict[str, int] = (
        {
            "objective": _PROSE_FIELD_CAPS["objective"],
            "hypothesis": _PROSE_FIELD_CAPS["hypothesis"],
            "acceptance": _ACCEPTANCE_ENTRY_CAP,
        }
        if cap_prose_fields
        else {}
    )
    node_properties: dict[str, Any] = {
        "id": {"type": "string"},
        "objective": {"type": "string"},
        "depends_on": {"type": "array", "items": {"type": "string"}},
        "assigned_claw": {
            "type": "string",
            "enum": sorted(KNOWN_CLAW_NAMES) + [""],
        },
        "inputs": {"type": "object"},
        "outputs": {"type": "array", "items": {"type": "string"}},
        "acceptance": {"type": "array", "items": {"type": "string"}},
        "criteria": {"type": "array", "items": {"type": "object"}},
        "timeout_s": {"type": "number"},
        "max_retries": {"type": "integer"},
        "hypothesis": {"type": "string"},
    }
    if _prose_max:
        node_properties["objective"] = {
            "type": "string",
            "maxLength": _prose_max["objective"],
        }
        node_properties["hypothesis"] = {
            "type": "string",
            "maxLength": _prose_max["hypothesis"],
        }
        node_properties["acceptance"] = {
            "type": "array",
            "items": {
                "type": "string",
                "maxLength": _prose_max["acceptance"],
            },
        }
    node_required = ["id", "objective"]
    if strict_nodes:
        node_properties["assigned_claw"] = {
            "type": "string",
            "enum": sorted(KNOWN_CLAW_NAMES),
        }
        node_properties["criteria"] = {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "properties": {
                    "type": {
                        "type": "string",
                        "enum": sorted(_CRITERION_TYPES),
                    },
                },
                "required": ["type"],
            },
        }
        clause_id_items: dict[str, Any] = {"type": "string"}
        if clause_ids:
            clause_id_items["enum"] = sorted(str(c) for c in clause_ids)
        node_properties["inputs"] = {
            "type": "object",
            "properties": {
                "clauses": {
                    "type": "object",
                    "properties": {
                        "implements": {
                            "type": "array",
                            "items": clause_id_items,
                        },
                        "verifies": {
                            "type": "array",
                            "items": dict(clause_id_items),
                        },
                    },
                },
            },
        }
        node_required = ["id", "objective", "assigned_claw", "criteria"]
    schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "nodes": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": node_properties,
                    "required": node_required,
                },
            },
            "contract": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "module": {"type": "string"},
                        "defines": {
                            "type": "array",
                            "items": {
                                "type": "string",
                                "pattern": _CONTRACT_NAME_RE.pattern,
                            },
                        },
                        "statuses": {
                            "type": "array",
                            "items": {"type": "string"},
                        },
                    },
                },
            },
            "metadata": {"type": "object"},
        },
        "required": ["nodes"],
    }
    if require_contract:
        schema["required"] = ["nodes", "contract"]
        contract_schema = schema["properties"]["contract"]
        contract_schema["minItems"] = 1
        contract_schema["items"]["required"] = ["module", "defines"]
        contract_schema["items"]["properties"]["defines"]["minItems"] = 1
    return schema


@dataclass(frozen=True)
class FormatterSettings:
    """Endpoint/model override for the optional formatter pass.

    None fields fall back to the planner call's own settings, so the
    default formatter is the same local Ollama/Gemma the planner
    uses — a local two-pass, per the steal-#7 plumbing brief.
    """

    base_url: str | None = None
    model: str | None = None


def formatter_settings_from_env() -> FormatterSettings | None:
    """The configured formatter pass, or None when not configured.

    The pass is enabled by FREETALON_FORMATTER_ENABLED (truthy) or
    by setting either endpoint variable; FREETALON_FORMATTER_OLLAMA_
    BASE_URL / FREETALON_FORMATTER_OLLAMA_MODEL then select where
    the formatter call goes (another node's Ollama needs no code
    change). With none of the three set, planning is single-pass,
    exactly as before this plumbing existed.
    """
    enabled = os.environ.get(
        "FREETALON_FORMATTER_ENABLED", ""
    ).strip().lower() in ("1", "true", "yes", "on")
    base_url = (
        os.environ.get("FREETALON_FORMATTER_OLLAMA_BASE_URL", "").strip()
        or None
    )
    model = (
        os.environ.get("FREETALON_FORMATTER_OLLAMA_MODEL", "").strip()
        or None
    )
    if not enabled and base_url is None and model is None:
        return None
    return FormatterSettings(base_url=base_url, model=model)


def reformat_plan_output(
    response_text: str,
    settings: LLMSettings,
    formatter: FormatterSettings,
) -> str:
    """Re-emit a planner response under the envelope schema (steal #7).

    The formatter call's only job is form: same plan, same content,
    exact envelope shape — enforced by passing the envelope schema
    as the call's format constraint. A formatter backend failure
    degrades to the planner's original text: the plumbing must never
    make planning more fragile than the single pass it assists, and
    the original text's own parse verdict is the honest fallback.
    """
    formatter_settings = dataclass_replace(
        settings,
        base_url=formatter.base_url or settings.base_url,
        model=formatter.model or settings.model,
        format_schema=plan_envelope_schema(),
        format_mode="schema",
    )
    prompt = (
        "Re-emit the plan below as ONE JSON object with a \"nodes\" "
        "array. Keep every node's id, objective, depends_on, "
        "assigned_claw, inputs, outputs, acceptance and criteria, plus any "
        "top-level \"contract\" array, "
        "exactly as given — change only the form, never the content "
        "or the meaning.\n\n"
        f"NODE SHAPE — {_NODE_SHAPE_EXAMPLE}\n\n"
        f"Plan to re-emit:\n{response_text}\n\n"
        "JSON Output:"
    )
    try:
        return call_llm(
            FORMATTER_SYSTEM_PROMPT, prompt, settings=formatter_settings
        )
    except LLMBackendError:
        return response_text


_INSTALL_COMMAND_RE = re.compile(
    r"\b(?:pip3?|apt-get|apt|npm|yarn|pnpm)\s+install\b"
)


def _scope_key(path: str, repo_root: str | Path | None) -> str:
    """A write path's comparison key: resolved, so the same file
    spelled absolute in one attempt and relative in another is one
    scope entry."""
    return str(_resolve_target_path(path, repo_root))


def _response_write_scope(
    response_text: str,
) -> tuple[set[str], bool]:
    """The (write paths, installs-dependencies) scope of a raw output.

    Read leniently (the output may be too malformed for PlanNode
    validation — that is why it was rejected): the lenient node view
    feeds the same written-path extraction the validators use. An
    unparseable output has no scope: it defines no baseline, and its
    own schema rejection is the signal that matters.
    """
    try:
        payload = parse_json_object(sanitize_llm_output(response_text))
    except LLMResponseError:
        return set(), False
    nodes_raw = payload.get("nodes") if isinstance(payload, dict) else None
    if not isinstance(nodes_raw, list):
        return set(), False
    paths: set[str] = set()
    installs = False
    for position, raw in enumerate(nodes_raw, start=1):
        view = _lenient_node_view(raw, position)
        if view is None:
            continue
        paths.update(_node_written_paths(view))
        if (view.assigned_claw or "") in ("bash", "shell_exec"):
            command = view.inputs.get("command") or view.inputs.get("cmd")
            if isinstance(command, str) and _INSTALL_COMMAND_RE.search(
                _strip_heredoc_bodies(command)
            ):
                installs = True
    return paths, installs


def _prompt_named_paths(prompt: str) -> set[str]:
    """Absolute paths a prompt names — the harness's own steering is
    an endorsed scope: a repair that writes a file the repair prompt
    itself put in front of the model (the grounded skeleton's test
    file, the extension block's module) is following guidance, not
    widening the plan."""
    return {
        match.group(0).rstrip("),.")
        for match in _ABS_PATH_RE.finditer(prompt)
    }


def _is_test_file_path(path: str) -> bool:
    """True for a Python test file: a test_*.py / *_test.py /
    conftest.py basename, or any .py file under a tests/ directory."""
    parts = [part for part in re.split(r"[/\\]", str(path)) if part]
    if not parts or not parts[-1].endswith(".py"):
        return False
    name = parts[-1]
    return (
        name.startswith("test_")
        or name.endswith("_test.py")
        or name == "conftest.py"
        or "tests" in parts[:-1]
    )


def _scope_widening_error(
    nodes: list[PlanNode],
    baseline_paths: set[str],
    baseline_installs: bool,
    exempt_paths: set[str],
    repo_root: str | Path | None,
    workspace: str | Path | None = None,
) -> LLMResponseError | None:
    """A 'scope_widening' rejection when a repair leaves the scope of
    the plan it repairs, else None.

    Cycle 2 (steal #5, scope lock): a repair round exists to fix the
    rejected plan, not to redesign it. A would-be-accepted repair
    that writes a file outside the endorsed scope — or that installs
    dependencies the rejected plan did not — is rejected with the
    named code and the original scope spelled out, so the model can
    either return to the plan's files or let the call escalate to a
    re-plan, where widening is legitimate. (The framework instance
    of this rule — a repair swapping the stack — is older: the
    'framework' validator owns it. This is the generalization to
    the plan's file set and dependency set.)

    The endorsed scope is the task's own territory rather than the
    model's invention: the rejected plan's files (the baseline);
    any path the harness's prompts have named in this call (its
    steering is guidance the repair is supposed to follow — the
    grounded move names the serving module and the repo test file);
    the task's workspace subtree (the scratch area the goal itself
    assigns); and test files anywhere — the canonical grounded
    shape always writes a test file for the goal (the skeleton puts
    it in the workspace, or the repo's tests/ when no workspace is
    known, as in a re-plan whose brief carries none), so which test
    file the rejected plan happened to pick does not bind the
    repair. The historical sequences pin the last two: retry #19's
    grounded repairs — in the initial call and in the re-plan —
    write the workspace test file the rejected plans never wrote.
    A test file's content is judged by the full validator stack
    like any other write; only its novelty is not held against it.
    """
    baseline_keys = {_scope_key(path, repo_root) for path in baseline_paths}
    exempt_keys = {_scope_key(path, repo_root) for path in exempt_paths}
    workspace_key = (
        _scope_key(str(workspace), repo_root) if workspace else None
    )
    records: list[PlanError] = []
    for node in nodes:
        for path in sorted(_node_written_paths(node)):
            if _is_test_file_path(path):
                continue
            key = _scope_key(path, repo_root)
            if key in baseline_keys | exempt_keys:
                continue
            if workspace_key and (
                key == workspace_key or key.startswith(workspace_key + "/")
            ):
                continue
            records.append(
                PlanError(
                    code="scope_widening",
                    message=(
                        f"Planner node '{node.id}' widens the plan's "
                        f"scope: it writes {path!r}, which the rejected "
                        "plan did not write and the repair guidance did "
                        "not name. A repair must stay within the "
                        "rejected plan's files "
                        f"({', '.join(sorted(baseline_paths))}) — "
                        "changing the plan's file set is a re-plan, not "
                        "a repair. Return a corrected plan that writes "
                        "only the original files."
                    ),
                    node_id=node.id,
                )
            )
        if (
            (node.assigned_claw or "") in ("bash", "shell_exec")
            and not baseline_installs
        ):
            command = node.inputs.get("command") or node.inputs.get("cmd")
            if isinstance(command, str) and _INSTALL_COMMAND_RE.search(
                _strip_heredoc_bodies(command)
            ):
                records.append(
                    PlanError(
                        code="scope_widening",
                        message=(
                            f"Planner node '{node.id}' widens the "
                            "plan's scope: it installs dependencies, "
                            "which the rejected plan did not do. A "
                            "repair must not add dependencies — that is "
                            "a re-plan, not a repair. Return a corrected "
                            "plan that stays within the rejected plan's "
                            "approach."
                        ),
                        node_id=node.id,
                    )
                )
    if not records:
        return None
    return _numbered_rejection(records)


_STUCK_REPEAT_LIMIT = 3


def _rejection_signature(
    response_text: str,
    records: Collection[PlanError],
) -> frozenset:
    """A rejection's stuck-detector identity: (code, node, payload).

    Campaign build #10: the signature keys on payload identity,
    not on the error code alone — the principle the judge's
    repeat-approach gate established (92448dc): a signature match
    escalates to a substance check, and only an identical payload
    convicts. Each record contributes its code, its node, and the
    whitespace-normalized payload that node carried in THIS
    response (memory.node_payload / normalize_payload — a write
    node's content, a bash node's command), read leniently from
    the raw output, since a rejected output may not validate.
    Same code on a materially different payload is iteration —
    the model is working the defect, however unsuccessfully —
    and must not accumulate toward the stuck threshold; the same
    code on the same payload is the repetition the detector
    exists to name. A record whose node's payload cannot be
    extracted (the node is absent from the output, its claw
    carries no payload, the output does not parse) contributes
    None: no payload comparison is possible, and the record keys
    on code + node exactly as before this build.
    """
    payloads: dict[str, str] = {}
    try:
        payload = parse_json_object(sanitize_llm_output(response_text))
    except Exception:
        payload = None
    nodes_raw = payload.get("nodes") if isinstance(payload, dict) else None
    if isinstance(nodes_raw, list):
        for position, raw in enumerate(nodes_raw, start=1):
            view = _lenient_node_view(raw, position)
            if view is None:
                continue
            text = node_payload(view)
            if text is not None:
                payloads[view.id] = normalize_payload(text)
    def _payload_component(record: PlanError) -> str | None:
        if record.code == "clause_coverage":
            # BACKLOG #92: key on the specific clause defect, not
            # the code alone (see _clause_coverage_defect_key).
            defect = _clause_coverage_defect_key(record.message)
            if defect is not None:
                return defect
        if record.node_id:
            return payloads.get(record.node_id)
        if record.code in _DEGENERATE_RESPONSE_CODES:
            # Campaign build #31: a truncated output never parses,
            # so no node payload can be read from it; key the record
            # on the text itself. Two DIFFERENT truncated replies
            # are then different signatures (this function's own
            # principle), so the stuck detector does not call
            # context exhaustion a repeated defect — the repair
            # budget, not the detector, ends such a call, and the
            # truncation error itself escalates. The identical
            # reply twice still keys identically, as it should.
            # (Skeleton budget fix: a repetitive output never
            # parses either, for the same reason, and keys the
            # same way.)
            return hashlib.sha256(
                response_text.encode("utf-8")
            ).hexdigest()
        return None

    # BACKLOG #154: a record against a system-synthesized node
    # (an impact-check companion, id '<node>__impact_check') that
    # is absent from the raw response has no model payload to key
    # on: its signature component would be a deterministic
    # function of the rewrite nodes the model legitimately keeps,
    # so the stuck detector convicted the model of repeating a
    # node it cannot author, edit, or remove (run 3 at f4b8b61).
    # Such records contribute nothing to the signature; a
    # rejection consisting only of them yields the empty signature
    # and the caller skips stuck detection for that attempt.
    return frozenset(
        (record.code, record.node_id, _payload_component(record))
        for record in records
        if not (
            record.node_id
            and "__impact_check" in record.node_id
            and record.node_id not in payloads
        )
    )


_CLAUSE_ID_IN_MESSAGE_RE = re.compile(r"\b(C\d+(?:-[A-Za-z0-9_]+)*)\b")


def _clause_coverage_defect_key(message: str) -> str | None:
    """The specific defect a clause_coverage record names.

    BACKLOG #92: clause-coverage errors are plan-level records
    (node_id is None and no node payload can be extracted), so the
    stuck detector keyed them on the error CODE alone -- three
    DIFFERENT clause gaps (C01 verifies -> C09 implements -> C01
    verifies, the r2-01 oscillation) collapsed to one signature
    and the detector killed runs whose repairs were in fact
    changing the defect each round. Key such a record on the
    defect it actually names: the clause id plus the side
    (implementation / verification) that is missing. Identical
    defect text still keys identically, so a genuinely repeated
    clause gap trips the detector exactly as before; a record
    whose message names no clause keeps the historical None.
    """
    match = _CLAUSE_ID_IN_MESSAGE_RE.search(message or "")
    if match is None:
        return None
    text = message or ""
    if "verification node" in text or '"verifies"' in text:
        side = "verifies"
    elif "implementation node" in text or '"implements"' in text:
        side = "implements"
    else:
        side = "other"
    return f"clause:{match.group(1)}:{side}"
