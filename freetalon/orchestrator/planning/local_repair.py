"""Local repair and scoped-edit repair (try_local_repair, try_scoped_edit_repair)."""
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


@dataclass(frozen=True)
class _LocalRepairTarget:
    """One confidently identified node-local repair (cycle 8)."""

    failed_id: str
    culprit_id: str
    target_path: str  # resolved on-disk path of the measured module
    qualified_name: str  # the definition to rewrite
    span: tuple[int, int]  # (first line, last line) inside the culprit content
    indent: int  # the definition's indentation in the file
    window: str  # the definition's text, exactly as it stands
    diagnostics: str  # the failed node's bounded diagnostics excerpt
    criterion_detail: str  # the failed criterion's one-line detail


def _node_write_target(node: PlanNode) -> str | None:
    """The file a write node writes, by the claw's own expression.

    Mirrors _missing_target_errors (cycle 7): inputs "file_path",
    else "path", else the first inputs "outputs" entry. None when
    the node is not a write node or names no target.
    """
    if node.assigned_claw not in _WRITE_CLAWS:
        return None
    inputs = node.inputs or {}
    target = inputs.get("file_path") or inputs.get("path")
    if not target:
        outputs = inputs.get("outputs")
        if isinstance(outputs, (list, tuple)) and outputs:
            target = outputs[0]
    if isinstance(target, str) and target:
        return target
    return None


def _command_script_paths(command: str) -> list[str]:
    """The .py script paths a command runs (never the interpreter).

    Plain token scan of the failed node's command: the script a test
    node executed is a token in its own command (`./.venv/bin/python
    /abs/test_health.py`), while the interpreter token never ends in
    .py. Redirect targets are writes, not runs, and are skipped.
    """
    try:
        tokens = shlex.split(command)
    except ValueError:
        return []
    scripts: list[str] = []
    previous = ""
    for token in tokens:
        if (
            token.endswith(".py")
            and previous not in (">", ">>")
            and not token.startswith("-")
            and token not in scripts
        ):
            scripts.append(token)
        previous = token
    return scripts


def _script_source(plan: ExecutionPlan, script: str, root: Path) -> str | None:
    """The source of a script a plan node ran.

    The payload of the node that wrote it when the plan carries it
    (a heredoc write or a scaffold content), else the file on disk —
    the run may have written it outside the repo root, where only
    the disk copy exists.
    """
    for node in plan.nodes:
        inputs = node.inputs or {}
        command = inputs.get("command")
        if node.assigned_claw in ("bash", "shell_exec") and isinstance(
            command, str
        ):
            sole = _sole_heredoc_write(command)
            writes = [sole] if sole is not None else [
                (target, content)
                for target, content, is_append in _bash_code_writes(command)
                if not is_append
            ]
            for target, payload in writes:
                if _same_path(target, script):
                    return payload
        target = _node_write_target(node)
        if target is not None and _same_path(target, script):
            content = inputs.get("content")
            if isinstance(content, str):
                return content
    try:
        return _resolve_plan_target(script, root).read_text(encoding="utf-8")
    except OSError:
        return None


def _imported_module_files(source: str, root: Path) -> list[Path]:
    """Files under the repo root that a script's imports name.

    `from freetalon.api import X` names freetalon/api.py; a longer
    dotted name is shortened until a file matches, so a submodule
    import still lands on the module file that defines the code
    under test.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    modules: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.module and node.level == 0:
                modules.append(node.module)
    files: list[Path] = []
    for module in modules:
        parts = module.split(".")
        for cut in range(len(parts), 0, -1):
            candidate = root.joinpath(*parts[:cut]).with_suffix(".py")
            if candidate.is_file():
                files.append(candidate)
                break
            package = root.joinpath(*parts[:cut]) / "__init__.py"
            if package.is_file():
                files.append(package)
                break
    return files


def _route_literals(source: str) -> list[str]:
    """Route-shaped string constants ("/health") a script names."""
    routes: list[str] = []
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return routes
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            value = node.value
            if (
                value.startswith("/")
                and len(value) > 1
                and " " not in value
                and value not in routes
            ):
                routes.append(value)
    return routes


def _local_repair_target(
    plan: ExecutionPlan, brief: dict[str, Any], root: Path
) -> tuple[_LocalRepairTarget | None, tuple[str, str] | None]:
    """Map a brief's first mappable failure to its culprit edit node.

    Confidence is all-or-nothing; every requirement is mandatory and
    any failure returns None (the caller falls back to whole-task
    re-plan):

    - the failed node has an executed FAIL measurement (at least one
      measured, failing result) and a non-empty diagnostics excerpt;
    - the failed node is not itself a write node (a failed write is
      a different failure class — the seam repairs measured code,
      not failed writes);
    - exactly ONE file is linked to the failure: the test script the
      failed node ran imports it, or a traceback frame in the
      diagnostics names it — and exactly ONE completed write node in
      this plan version wrote that file;
    - exactly one window definition is identified inside the file:
      the innermost definition containing a diagnostics frame line,
      or the route-branch anchor of a route literal the test names;
    - the window text in the culprit node's content is identical to
      the text on disk, so the culprit is the file's current author
      for that definition (no later writer drifted it).

    Campaign build #2: on failure the second element is the decline
    (reason, detail) of the entry that got FURTHEST through the
    checks — the binding constraint on the seam, not the first
    entry's incidental one (an early write-node entry must not mask
    a later entry's suspect ambiguity).
    """
    nodes_by_id = {node.id: node for node in plan.nodes}
    writers: dict[str, list[PlanNode]] = {}
    for node in plan.nodes:
        target = _node_write_target(node)
        if target is None or node.status != PlanStatus.COMPLETED:
            continue
        resolved = str(_resolve_plan_target(target, root).resolve())
        writers.setdefault(resolved, []).append(node)
    if not writers:
        return None, (
            "no_writers",
            "no completed write node in this plan version",
        )
    entries = [
        entry
        for entry in brief.get("failed_nodes") or []
        if isinstance(entry, dict)
    ]
    if not entries:
        return None, ("no_failed_nodes", "the brief names no failed nodes")
    best: tuple[str, str] | None = None
    best_depth = -1
    for entry in entries:
        target, decline, depth = _local_repair_target_for_entry(
            plan, entry, nodes_by_id, writers, root
        )
        if target is not None:
            return target, None
        if decline is not None and depth > best_depth:
            best, best_depth = decline, depth
    return None, best


def _local_repair_target_for_entry(
    plan: ExecutionPlan,
    entry: dict[str, Any],
    nodes_by_id: dict[str, PlanNode],
    writers: dict[str, list[PlanNode]],
    root: Path,
) -> tuple[_LocalRepairTarget | None, tuple[str, str] | None, int]:
    """One entry's target search: (target, decline, depth).

    Depth is the ordinal of the check that failed — the caller
    keeps the deepest entry's decline as the seam's reason
    (campaign build #2 decline observability).
    """
    failed_id = entry.get("id")
    failed_node = nodes_by_id.get(failed_id) if isinstance(failed_id, str) else None
    if failed_node is None:
        return None, (
            "failed_node_unknown",
            f"failed node {failed_id!r} is not in this plan version",
        ), 0
    if _node_write_target(failed_node) is not None:
        return None, (
            "failed_node_is_write",
            f"failed node {failed_id} is itself a write node",
        ), 1
    measurement = entry.get("measurement") or failed_node.measurement or {}
    if not isinstance(measurement, dict) or measurement.get("verdict") != VERDICT_FAIL:
        return None, (
            "no_fail_measurement",
            f"failed node {failed_id} has no FAIL measurement",
        ), 2
    results = measurement.get("results") or []
    if not any(
        isinstance(result, dict) and result.get("measured") and not result.get("passed")
        for result in results
    ):
        return None, (
            "no_measured_failure",
            f"failed node {failed_id} has no measured failing result",
        ), 3
    diagnostics = entry.get("diagnostics")
    if not isinstance(diagnostics, str) or not diagnostics.strip():
        return None, (
            "no_diagnostics",
            f"failed node {failed_id} carries no diagnostics excerpt",
        ), 4
    inputs = entry.get("inputs") or failed_node.inputs or {}
    command = inputs.get("command")
    if not isinstance(command, str):
        command = (failed_node.inputs or {}).get("command") or ""

    candidate_files: list[str] = []
    frame_lines: dict[str, int] = {}
    for match in _TRACEBACK_FRAME_RE.finditer(diagnostics):
        resolved = str(_resolve_plan_target(match.group("path"), root).resolve())
        if resolved in writers and resolved not in candidate_files:
            candidate_files.append(resolved)
            frame_lines[resolved] = int(match.group("line"))
    script_sources: list[str] = []
    for script in _command_script_paths(command):
        source = _script_source(plan, script, root)
        if source is None:
            continue
        script_sources.append(source)
        for module_file in _imported_module_files(source, root):
            resolved = str(module_file.resolve())
            if resolved in writers and resolved not in candidate_files:
                candidate_files.append(resolved)
    if len(candidate_files) > 1:
        # BACKLOG #147: a mixed candidate set (a test file plus an
        # implementation file named by a traceback frame) is the
        # run 3/4 shape with the impl frame still in the excerpt --
        # decline under the seam guard, not generic ambiguity, when
        # a test file is among the candidates and an implementation
        # frame is present.
        test_cands = [c for c in candidate_files if _is_test_file_path(c)]
        impl_cands = [c for c in candidate_files if not _is_test_file_path(c)]
        if test_cands and impl_cands and any(c in frame_lines for c in impl_cands):
            return None, (
                "test_target_impl_traceback",
                "the failure links to both a test file and an "
                "implementation file named by a traceback frame -- "
                "declining the test rewrite; the implementation "
                "is the repair target",
            ), 13
    if len(candidate_files) != 1:
        return None, (
            "suspect_not_unique",
            "the failure links to "
            f"{len(candidate_files)} produced files, not exactly one",
        ), 5
    resolved = candidate_files[0]
    # BACKLOG #147 seam guard (Task C runs 3+4 at e96a252): the seam
    # spent re-plans 1-2 of both runs rewriting exactly one generated
    # test definition each while the implementation never changed.
    # When the failed node's diagnostics carry a traceback frame in
    # a non-test implementation file a write node produced, that
    # file is the culprit -- a test-file target is declined. And a
    # test file is never a local-repair target at all (the simpler,
    # safer form the diagnosis prescribes): repairing a measured
    # failure by editing the measurement is routed to the whole-task
    # re-plan, whose brief now carries the implementation traceback.
    if _is_test_file_path(resolved):
        impl_frames = [
            path for path in frame_lines if not _is_test_file_path(path)
        ]
        if impl_frames:
            return None, (
                "test_target_impl_traceback",
                "the failure's traceback lands in implementation "
                f"file {impl_frames[0]}, but the only repair "
                "candidate is the test file "
                f"{resolved} -- declining the test rewrite; the "
                "implementation is the repair target",
            ), 13
        return None, (
            "test_file_target",
            f"the only repair candidate is the test file {resolved} "
            "-- local repair does not rewrite generated tests; "
            "the whole-task re-plan owns this failure",
        ), 13
    culprits = writers[resolved]
    if len(culprits) != 1:
        if len(culprits) > 1:
            return None, (
                "multiple_writers",
                f"{len(culprits)} completed write nodes wrote {resolved}",
            ), 6
        return None, (
            "no_completed_writer",
            f"no completed write node wrote {resolved}",
        ), 6
    culprit = culprits[0]
    content = (culprit.inputs or {}).get("content")
    if not isinstance(content, str) or not content:
        return None, (
            "content_missing",
            f"culprit node {culprit.id} carries no content",
        ), 7
    try:
        disk_source = Path(resolved).read_text(encoding="utf-8")
    except OSError:
        return None, (
            "disk_unreadable",
            f"the suspect file {resolved} cannot be read from disk",
        ), 8
    spans = _definition_spans(content)
    if not spans:
        return None, (
            "no_definitions",
            f"no definition spans in {resolved}",
        ), 9
    qualified: str | None = None
    span: tuple[int, int] | None = None
    indent = 0
    if resolved in frame_lines:
        line = frame_lines[resolved]
        containing = [item for item in spans if item[1] <= line <= item[2]]
        if containing:
            chosen = min(containing, key=lambda item: item[2] - item[1])
            qualified, span, indent = chosen[0], (chosen[1], chosen[2]), chosen[3]
    if qualified is None:
        anchors: set[str] = set()
        for source in script_sources:
            for route in _route_literals(source):
                name = _route_branch_anchor(content, route)
                if name is not None:
                    anchors.add(name)
        if len(anchors) != 1:
            return None, (
                "window_not_identified",
                f"{len(anchors)} route-branch anchors in {resolved}, "
                "not exactly one, and no frame line names a window",
            ), 10
        qualified = anchors.pop()
        for item in spans:
            if item[0] == qualified:
                span, indent = (item[1], item[2]), item[3]
                break
        if span is None:
            return None, (
                "window_not_identified",
                f"anchor {qualified} has no span in {resolved}",
            ), 10
    lines = content.splitlines()
    window = "\n".join(lines[span[0] - 1 : span[1]])
    disk_lines = disk_source.splitlines()
    disk_span = {item[0]: item for item in _definition_spans(disk_source)}.get(
        qualified
    )
    if disk_span is None:
        return None, (
            "disk_window_missing",
            f"definition {qualified} is not present in {resolved} on disk",
        ), 11
    disk_window = "\n".join(disk_lines[disk_span[1] - 1 : disk_span[2]])
    if disk_window != window:
        return None, (
            "disk_drift",
            f"the on-disk text of {qualified} in {resolved} differs "
            "from the culprit node's content",
        ), 12
    return _LocalRepairTarget(
        failed_id=failed_id,
        culprit_id=culprit.id,
        target_path=resolved,
        qualified_name=qualified,
        span=span,
        indent=indent,
        window=window,
        diagnostics=diagnostics,
        criterion_detail=measurement_failed_detail(measurement),
    ), None, 13


def _local_repair_prompts(
    goal_text: str, target: _LocalRepairTarget, spec_block: str = ""
) -> tuple[str, str]:
    """The focused repair ask: the window as it stands, the failure,
    and cycle 7's demand — complete real code, computed values,
    attempt-and-fallback, no invented constants, no placeholders.
    The window is shown unnumbered, as codebase grounding shows code.

    When the goal names a spec, ``spec_block`` carries its verbatim
    text (spec grounding, 2026-11-23): the repair is a code-writing
    call for code the spec governs, so it gets the text directly —
    the planner's understanding does not transfer through the plan.
    """
    spec_section = f"{spec_block}\n\n" if spec_block else ""
    user_prompt = (
        f"THE TASK IS UNCHANGED: {goal_text}\n\n"
        f"{spec_section}"
        f"One step of the current plan (node {target.culprit_id}) wrote "
        f"{target.target_path}, and a later step (node {target.failed_id}) "
        f"measured the result and failed: {target.criterion_detail}.\n\n"
        f"Captured output from failed node {target.failed_id} (tail):\n"
        f"{target.diagnostics}\n\n"
        f"The definition below is {target.qualified_name} in "
        f"{target.target_path}, exactly as it stands in the file now:\n\n"
        f"{target.window}\n\n"
        "Return ONLY the complete new version of this one definition "
        "(def line included, at its indentation in the file — "
        f"{target.indent} spaces) with the failing behavior fixed, "
        "keeping the rest of the definition's code as it is; the system "
        "splices it into the current file, so do not write the whole "
        "module and do not add other definitions. Write the real code "
        "that computes each value the definition reports — probe the "
        "service or run the command the goal names and parse its "
        "output; where a probe can fail, attempt it and report None "
        "(False for a yes/no field) when it fails. Never assign an "
        "invented constant for a value that exists only by measuring "
        'it, and never assign "..." — both are rejected.'
    )
    return LOCAL_REPAIR_SYSTEM_PROMPT, user_prompt


def _extract_repaired_definition(
    text: str, qualified_name: str
) -> tuple[list[str], int] | None:
    """The repaired definition's lines from an LLM response.

    Deterministic extraction only (the materialization spirit): the
    first fenced block that holds the definition when fences are
    present, else the raw text; dedented; the span whose qualified
    name matches the window's — exactly, or as a trailing part of it
    (the model may return just the method, or the method inside its
    class). The deepest unique match wins. Returns (lines, the
    definition's indentation in the dedented text), or None when no
    span matches or the deepest match is ambiguous.
    """
    blocks = [match.group(1) for match in _CODE_FENCE_RE.finditer(text)]
    for candidate in blocks or [text]:
        dedented = textwrap.dedent(candidate).strip("\n")
        if not dedented.strip():
            continue
        matches = [
            item
            for item in _definition_spans(dedented)
            if item[0] == qualified_name
            or qualified_name.endswith("." + item[0])
        ]
        if not matches:
            continue
        deepest = max(item[0].count(".") for item in matches)
        best = [item for item in matches if item[0].count(".") == deepest]
        if len(best) != 1:
            return None
        _name, start, end, indent = best[0]
        return dedented.splitlines()[start - 1 : end], indent
    return None


def _shift_lines(lines: list[str], shift: int) -> list[str] | None:
    """Uniformly re-indent lines; None when a dedent would cross
    column 0 (the response's shape cannot be placed in the window).
    """
    if shift == 0:
        return list(lines)
    shifted: list[str] = []
    for line in lines:
        if not line.strip():
            shifted.append(line)
            continue
        if shift > 0:
            shifted.append(" " * shift + line)
        else:
            if not line.startswith(" " * (-shift)):
                return None
            shifted.append(line[-shift:])
    return shifted


def _local_repair_candidate_nodes(
    plan: ExecutionPlan, target: _LocalRepairTarget, new_content: str
) -> list[PlanNode]:
    """Same plan, one node replaced (cycle 8).

    Every node is deep-copied with its execution state reset — the
    state a freshly built version carries (status DRAFT, no
    measurement, no error/exit/duration, inputs shed of executor
    residue) — because build_execution_plan re-executes the version
    wholesale. Only the culprit's content changes; it also records
    what it answers (responds_to / differs_by) so the judge's delta
    validation sees a genuine, stated difference from the failed
    attempt rather than a repeat of it.
    """
    nodes: list[PlanNode] = []
    for node in plan.nodes:
        copied = node.model_copy(deep=True)
        copied.status = PlanStatus.DRAFT
        copied.measurement = {}
        copied.error = None
        copied.exit_code = None
        copied.duration_s = None
        inputs = dict(copied.inputs or {})
        for key in _EXECUTOR_RESIDUE_INPUT_KEYS:
            inputs.pop(key, None)
        copied.inputs = inputs
        if copied.id == target.culprit_id:
            copied.inputs = {**inputs, "content": new_content}
            note = (
                f"node-local repair: {target.qualified_name} rewritten in "
                f"response to the measured failure at {target.failed_id} "
                f"({target.criterion_detail})"
            )
            copied.differs_by = (
                f"{copied.differs_by}; {note}" if copied.differs_by else note
            )
            copied.responds_to = target.failed_id
        nodes.append(copied)
    return nodes


def _local_repair_shape_repair_block(target: _LocalRepairTarget) -> str:
    """The format re-ask after an unextractable answer (build #13).

    Build #8's shape-repair pattern for cycle 8's seam: the
    defect named in plain words, the exact required form
    restated (the one definition, its def line included, at the
    window's indentation — nothing else), and one minimal worked
    example of the form against a generic definition.
    """
    lines = [
        "Your previous response was REJECTED — it did not answer "
        "in the required format:",
        f"  - your previous response carried no definition "
        f"matching {target.qualified_name} that the system "
        "could extract from it",
        "",
        "The ONLY acceptable answer is the complete new version "
        f"of the one definition {target.qualified_name} — its "
        f"def line included, at the indentation the task shows "
        f"({target.indent} spaces) — and nothing else: no JSON, "
        "no prose before or after, no other definitions, and "
        "not the whole module. (A single code fence holding only "
        "the definition is accepted; prose around it is not.)",
        "",
        "Worked example of the form — a response repairing a "
        "definition named compute_total is exactly:",
        "",
        "def compute_total(items):",
        "    return sum(items)",
        "",
        "— the definition alone, at its own indentation.",
        "Return the repaired definition only.",
    ]
    return "\n".join(lines)


def _is_fabricated_error_body(response_text: str) -> bool:
    """True when a seam response is a fabricated API-error body.

    Campaign build #14: arm #23's scoped-edit seam received, in
    all six recorded responses, a JSON object shaped like an API
    error — {"error": {"message": ..., "type":
    "invalid_request_error", "code": ...}} — naming a model that
    exists nowhere on the box. Ordered by the prompt to emit edit
    blocks and by the transport to emit JSON, the model invented
    the error that explained the missing blocks. The transport
    contradiction is fixed at the settings layer; this classifier
    names the shape if it ever recurs, so a decline records
    error_body_response instead of masquerading as an ordinary
    no-blocks / no-definition answer.
    """
    text = response_text.strip()
    if not text.startswith("{"):
        return False
    try:
        payload = json.loads(text)
    except ValueError:
        return False
    if not isinstance(payload, dict):
        return False
    error = payload.get("error")
    return isinstance(error, (dict, str)) and bool(error)


def _scoped_edit_decline_reason(problem: str | None) -> str:
    """The decline reason a scoped-edit problem class records."""
    if problem == "malformed":
        return "malformed_edit_blocks"
    if problem == "error_body":
        return "error_body_response"
    return "no_edit_blocks"


def try_local_repair(
    plan: ExecutionPlan,
    brief: dict[str, Any],
    settings: LLMSettings | None = None,
    declines: list[dict[str, Any]] | None = None,
) -> list[PlanNode] | None:
    """Attempt a node-local repair of a failed plan version (cycle 8).

    Returns the replacement node list for a new version of the same
    plan — the culprit edit node's content spliced with the model's
    repaired definition, every other node preserved — or None when
    the culprit cannot be identified with confidence, the model's
    answer cannot be spliced, the splice changes nothing, or the
    candidate fails the full validator stack. None always means the
    caller proceeds with the whole-task re-plan exactly as before;
    this function never raises.

    Campaign build #2: when ``declines`` is supplied, a None return
    appends exactly one structured record to it —
    {"seam": "local_repair", "reason": <code>, "detail": <short
    string>} — including the blanket-exception path below
    (reason "internal_error"), so a decline is never again
    observable only as the absence of a success.

    Campaign build #13: every model call this seam makes is
    recorded with its full raw response (_record_seam_attempt),
    and an answer no definition can be extracted from earns one
    format re-ask inside the same invocation — arm #22's
    unrecorded seam responses are the defect this ends.
    """
    before = len(declines) if declines is not None else 0
    try:
        return _try_local_repair(plan, brief, settings, declines)
    except Exception as exc:  # noqa: BLE001 - any doubt falls back to whole-task re-plan
        if declines is not None and len(declines) == before:
            declines.append(
                {
                    "seam": "local_repair",
                    "reason": "internal_error",
                    "detail": str(exc)[:200],
                }
            )
        return None


def _try_local_repair(
    plan: ExecutionPlan,
    brief: dict[str, Any],
    settings: LLMSettings | None,
    declines: list[dict[str, Any]] | None = None,
) -> list[PlanNode] | None:
    def decline(reason: str, detail: str = "") -> None:
        if declines is not None:
            declines.append(
                {"seam": "local_repair", "reason": reason, "detail": detail}
            )
        return None

    metadata = plan.metadata or {}
    pinned_contract = _contract_from_metadata(metadata)
    stamped = metadata.get("repo_root")
    root = (
        Path(stamped)
        if isinstance(stamped, str) and stamped
        else resolve_repo_root(None)
    )
    target, target_decline = _local_repair_target(plan, brief, root)
    if target is None:
        reason, detail = target_decline or ("no_target", "")
        return decline(reason, detail)
    culprit = next(node for node in plan.nodes if node.id == target.culprit_id)
    content = (culprit.inputs or {})["content"]
    goal = brief.get("goal")
    goal_text = plan.intent.goal
    if isinstance(goal, dict) and isinstance(goal.get("objective"), str):
        goal_text = goal["objective"]
    # Spec grounding (2026-11-23): a goal-named spec reaches the
    # repair call verbatim too (see _local_repair_prompts). An
    # unloadable named spec raises SpecContextError, which
    # try_local_repair's blanket fallback turns into a whole-task
    # re-plan — where the same loader raises it loudly at planning.
    specs = goal_named_specs(goal_text, root)
    system_prompt, user_prompt = _local_repair_prompts(
        goal_text, target, format_spec_context(specs)
    )
    effective = settings or LLMSettings.from_env()
    if effective.num_ctx is None:
        effective = dataclass_replace(effective, num_ctx=_PLANNER_NUM_CTX)
    # The repair returns one definition, not a plan envelope —
    # the envelope grammar would corrupt the code payload (the
    # cycle-2 two-channel finding). Build #14: the mode is stated
    # explicitly as unconstrained — dropping the schema alone
    # used to leave the transport substituting a "json" directive
    # the prompt never ordered.
    effective = dataclass_replace(
        effective, format_schema=None, format_mode="unconstrained"
    )
    # Campaign build #13: the call is recorded (raw response
    # included), and an answer from which no matching definition
    # can be extracted earns ONE format re-ask — the scoped-edit
    # seam's treatment, and symmetric by construction: extraction
    # failure is this seam's no-blocks class, a response whose
    # SHAPE is wrong (prose, JSON, a different definition, the
    # whole module without the one definition) rather than a
    # repair that failed on substance. The re-ask restates this
    # seam's own format (build #8's shape-repair pattern); it is
    # INSIDE this invocation, so the seam still rides the
    # caller's one re-plan budget unit, and a second extraction
    # failure declines no_definition_extracted exactly as
    # before — now with both responses on record.
    seam_target = f"{target.target_path}::{target.qualified_name}"
    response = call_llm(system_prompt, user_prompt, settings=effective)
    # #184 P5: the shared post-emission census runs on EVERY
    # response on this unconstrained seam, before extraction --
    # a looped definition that extracted cleanly was previously
    # invisible here. A census hit declines without a re-ask:
    # the re-ask exists for shape failures, and a degenerate
    # loop is a degeneration failure, not a shape failure.
    census = _response_repetition_census(response, "local_repair")
    if census is not None:
        _record_seam_attempt(
            seam="local_repair",
            attempt=1,
            outcome="rejected",
            response_text=response,
            decline_reason="repetition_census",
            plan_id=plan.plan_id,
            plan_version=brief.get("plan_version"),
            target=seam_target,
        )
        return decline("repetition_census", census)
    extracted = _extract_repaired_definition(response, target.qualified_name)
    _record_seam_attempt(
        seam="local_repair",
        attempt=1,
        outcome="accepted" if extracted is not None else "rejected",
        response_text=response,
        decline_reason=(
            ""
            if extracted is not None
            else (
                "error_body_response"
                if _is_fabricated_error_body(response)
                else "no_definition_extracted"
            )
        ),
        plan_id=plan.plan_id,
        plan_version=brief.get("plan_version"),
        target=seam_target,
    )
    if extracted is None:
        response = call_llm(
            system_prompt,
            user_prompt
            + "\n\n"
            + _local_repair_shape_repair_block(target),
            settings=effective,
        )
        census = _response_repetition_census(response, "local_repair")
        if census is not None:
            _record_seam_attempt(
                seam="local_repair",
                attempt=2,
                outcome="rejected",
                response_text=response,
                decline_reason="repetition_census",
                shape_repair=True,
                plan_id=plan.plan_id,
                plan_version=brief.get("plan_version"),
                target=seam_target,
            )
            return decline("repetition_census", census)
        extracted = _extract_repaired_definition(
            response, target.qualified_name
        )
        _record_seam_attempt(
            seam="local_repair",
            attempt=2,
            outcome="accepted" if extracted is not None else "rejected",
            response_text=response,
            decline_reason=(
                ""
                if extracted is not None
                else (
                    "error_body_response"
                    if _is_fabricated_error_body(response)
                    else "no_definition_extracted"
                )
            ),
            shape_repair=True,
            plan_id=plan.plan_id,
            plan_version=brief.get("plan_version"),
            target=seam_target,
        )
    if extracted is None:
        if _is_fabricated_error_body(response):
            return decline(
                "error_body_response",
                "the model's answer was a fabricated API-error "
                "body (an invented {\"error\": ...} object), not "
                "a definition",
            )
        return decline(
            "no_definition_extracted",
            "the model's answer holds no definition matching "
            f"{target.qualified_name}",
        )
    repaired_lines, response_indent = extracted
    shifted = _shift_lines(repaired_lines, target.indent - response_indent)
    if shifted is None:
        return decline(
            "splice_indent_failed",
            "the repaired definition cannot be re-indented to the "
            "window's indentation",
        )
    lines = content.splitlines()
    new_content = "\n".join(
        lines[: target.span[0] - 1] + shifted + lines[target.span[1] :]
    )
    if content.endswith("\n"):
        new_content += "\n"
    if new_content == content:
        return decline("no_change", "the splice reproduces the file exactly")
    new_spans = {item[0]: item for item in _definition_spans(new_content)}
    new_span = new_spans.get(target.qualified_name)
    if new_span is None:
        return decline(
            "definition_vanished",
            f"the spliced file no longer defines {target.qualified_name}",
        )
    new_window = "\n".join(
        new_content.splitlines()[new_span[1] - 1 : new_span[2]]
    )
    if new_window == target.window:
        return decline(
            "window_unchanged",
            f"the repaired {target.qualified_name} is identical to "
            "the window as it stood",
        )
    # Campaign build #3: edit grounding — the spliced definition
    # must answer to the file it lands in. A reference the repair
    # introduces that the file cannot resolve (self.<attr> the
    # class never assigns, a call to an undefined name) declines
    # the candidate like any other doubt in this seam.
    # Campaign build #15: attribute chains decline under their
    # own reason — a chain the file cannot resolve (arm #24's
    # self.server.pairing_store in a file whose handler reaches
    # the store as self.store) teaches the re-plan a different
    # lesson than a bare ungrounded name, and the decline text
    # carries the file's own convention for the role.
    chain_violations = attribute_grounding_violations(content, new_content)
    if chain_violations:
        return decline("ungrounded_attribute", "; ".join(chain_violations))
    grounding = edit_grounding_violations(content, new_content)
    if grounding:
        return decline("ungrounded_reference", "; ".join(grounding))
    # BACKLOG #116 (#115 diagnosis §2): the repair-acceptance
    # probe — the seam that rewrote LogStreamHandler.__init__
    # accepted its own equally broken repair because its only
    # acceptance check for the node was file_exists. A repair
    # candidate for a handler definition that still trips the
    # handler-construction probe is declined, not accepted: the
    # whole-task re-plan gets the failure instead of a shipped
    # re-break.
    construction = dict(handler_construction_gaps(new_content))
    target_class = target.qualified_name.split(".")[0]
    if (
        target.qualified_name == target_class
        or target.qualified_name.endswith(".__init__")
    ) and construction.get(target_class):
        return decline(
            "handler_construction_probe",
            "; ".join(construction[target_class]),
        )
    nodes = _local_repair_candidate_nodes(plan, target, new_content)
    workspace = (plan.intent.constraints or {}).get("workspace")
    records, _cheap = _collect_plan_error_records(
        nodes,
        root,
        goal_text,
        workspace,
        index=build_repo_index(root),
        modules=_ModuleSourceCache(),
        contract=(
            pinned_contract
            if pinned_contract is not None
            else _CONTRACT_UNSUPPLIED
        ),
        plan_context="derivative",
    )
    if records:
        return decline(
            "validator_records",
            "candidate rejected: "
            + ", ".join(sorted({record.code for record in records})),
        )
    return nodes


_SCOPED_EDIT_MAX_FILE_CHARS = 24_000


_SCOPED_EDIT_MAX_PAIR_CHARS = 36_000


@dataclass(frozen=True)
class _ScopedEditTarget:
    """One confidently identified scoped-edit repair."""

    failed_id: str | None  # first failed node, for responds_to
    culprit_id: str
    target_path: str  # resolved on-disk path of the suspect file
    relative_path: str  # repo-root-relative, as the brief names it
    content: str  # the file exactly as it stands (node == disk)
    failing_tests: list[str]  # the brief's failing tests, in order
    criterion_detail: str  # one-line summary for the differs_by note


def _scoped_edit_targets(
    plan: ExecutionPlan,
    brief: dict[str, Any],
    root: Path,
    suspect_map: dict[str, dict[str, Any]],
    declines: list[dict[str, Any]] | None = None,
) -> list[_ScopedEditTarget] | None:
    """The seam's targets: ONE suspect file, or a minimal PAIR.

    The suspect map (from _replan_diagnostics) names, per failing
    test, the produced modules it exercises; the seam's field is
    the UNION of those modules. Campaign step 1 fired only on a
    union of exactly one; arm #10's only repair opportunity had a
    union of two (the failing poll behavior spanned store.poll and
    server.do_GET) and declined silently. Campaign build #2: a
    union of one or two files is a target — per-file requirements
    unchanged (exactly one completed writer, node content
    byte-identical to disk, the file is never a failing test's own
    file, <= the per-file size cap) plus a combined cap for the
    pair. A union of zero or of three-plus still declines: beyond
    a pair the suspect span is a re-plan's work, not a seam's.

    Every decline appends its record to ``declines`` when supplied
    (campaign build #2 observability), naming the binding reason.
    """

    def decline(reason: str, detail: str = "") -> None:
        if declines is not None:
            declines.append(
                {
                    "seam": "scoped_edit_repair",
                    "reason": reason,
                    "detail": detail,
                }
            )
        return None

    failing = [str(test) for test in brief.get("failing_tests") or []]
    if not failing:
        return decline(
            "no_failing_tests", "the brief names no failing tests"
        )
    if len(failing) > _SUSPECT_TEST_CAP and any(
        test not in suspect_map for test in failing
    ):
        # The cap guards against a suspect map computed over a
        # capped prefix of the failing tests (partial evidence).
        # It bites only when the map actually is partial: a map
        # that covers every failing entry is complete evidence
        # at any count. Build #34: probe-derived entries (one per
        # failed flow, all naming the same produced file via
        # probe_suspect_map) arrive with a complete map by
        # construction, and the enlarged probe set (positive
        # controls) pushed a single-file failure past the raw
        # count — the seam declined on complete evidence.
        return decline(
            "suspect_cap_exceeded",
            f"{len(failing)} failing tests exceed the suspect cap "
            f"of {_SUSPECT_TEST_CAP}; the suspect map would be "
            "partial evidence",
        )
    modules: set[str] = set()
    test_files: set[str] = set()
    for entry in suspect_map.values():
        if not isinstance(entry, dict):
            continue
        if isinstance(entry.get("file"), str):
            test_files.add(entry["file"])
        for module in entry.get("modules") or []:
            if isinstance(module, str):
                modules.add(module)
    if not modules:
        return decline(
            "no_suspect_module",
            "the failing tests exercise no produced module",
        )
    if len(modules) > 2:
        return decline(
            "suspect_not_unique",
            "the failing tests exercise "
            f"{len(modules)} produced modules ("
            + ", ".join(sorted(modules))
            + "); the seam targets one file or a minimal pair",
        )
    writers: dict[str, list[PlanNode]] = {}
    for node in plan.nodes:
        target = _node_write_target(node)
        if target is None or node.status != PlanStatus.COMPLETED:
            continue
        resolved = str(_resolve_plan_target(target, root).resolve())
        writers.setdefault(resolved, []).append(node)
    failed_id: str | None = None
    for entry in brief.get("failed_nodes") or []:
        if isinstance(entry, dict) and isinstance(entry.get("id"), str):
            failed_id = entry["id"]
            break
    detail = f"{len(failing)} failing test(s): {failing[0]}"
    if len(failing) > 1:
        detail += f" (+{len(failing) - 1} more)"
    targets: list[_ScopedEditTarget] = []
    for relative in sorted(modules):
        if relative in test_files:
            # An exercised "module" that is a failing test's own
            # file: editing the measurement is outside this seam.
            return decline(
                "test_file_target",
                f"suspect {relative} is a failing test's own file",
            )
        resolved_target = str(_resolve_plan_target(relative, root).resolve())
        culprits = writers.get(resolved_target) or []
        if len(culprits) != 1:
            if len(culprits) > 1:
                return decline(
                    "multiple_writers",
                    f"{len(culprits)} completed write nodes wrote "
                    f"{relative}",
                )
            return decline(
                "no_completed_writer",
                f"no completed write node wrote {relative}",
            )
        culprit = culprits[0]
        content = (culprit.inputs or {}).get("content")
        if not isinstance(content, str) or not content:
            return decline(
                "content_missing",
                f"culprit node {culprit.id} carries no content",
            )
        if len(content) > _SCOPED_EDIT_MAX_FILE_CHARS:
            return decline(
                "file_too_large",
                f"{relative} is {len(content)} chars, over the "
                f"{_SCOPED_EDIT_MAX_FILE_CHARS}-char seam cap",
            )
        try:
            disk_source = Path(resolved_target).read_text(encoding="utf-8")
        except OSError:
            return decline(
                "disk_unreadable",
                f"the suspect file {relative} cannot be read from disk",
            )
        if disk_source != content:
            return decline(
                "disk_drift",
                f"the on-disk text of {relative} differs from the "
                "culprit node's content",
            )
        targets.append(
            _ScopedEditTarget(
                failed_id=failed_id,
                culprit_id=culprit.id,
                target_path=resolved_target,
                relative_path=relative,
                content=content,
                failing_tests=failing,
                criterion_detail=detail,
            )
        )
    if len(targets) == 2:
        combined = sum(len(target.content) for target in targets)
        if combined > _SCOPED_EDIT_MAX_PAIR_CHARS:
            return decline(
                "pair_too_large",
                f"the pair is {combined} chars combined, over the "
                f"{_SCOPED_EDIT_MAX_PAIR_CHARS}-char pair cap",
            )
    return targets


def _scoped_edit_prompts(
    goal_text: str,
    targets: list[_ScopedEditTarget],
    diagnostics_block: str,
    spec_block: str = "",
) -> tuple[str, str]:
    """The scoped-edit ask: the diagnostics, the file(s) as they
    stand, and the demand — edit blocks only, copied exactly. For
    a pair (campaign build #2), both files are shown under FILE:
    headers and the answer must group its blocks under the same
    headers, one section per file. When the goal names a spec,
    ``spec_block`` carries its verbatim text (spec grounding, as
    in the other repair paths).
    """
    spec_section = f"{spec_block}\n\n" if spec_block else ""
    if len(targets) == 1:
        target = targets[0]
        user_prompt = (
            f"THE TASK IS UNCHANGED: {goal_text}\n\n"
            f"{spec_section}"
            f"One step of the current plan (node {target.culprit_id}) wrote "
            f"{target.relative_path}, and later steps measured the result: "
            f"{target.criterion_detail}.\n\n"
            f"{diagnostics_block}\n\n"
            f"The file below is {target.relative_path}, exactly as it "
            f"stands in the file now:\n\n"
            f"{target.content}\n\n"
            "Return ONLY search/replace edit blocks for this one file, "
            "in the format the system prompt shows — one block per "
            "change, every SEARCH text copied character-for-character "
            "from the file above and appearing exactly once in it. Do "
            "not write the whole file and do not touch any other file."
        )
        return _SCOPED_EDIT_PROMPT, user_prompt
    files_section = "\n\n".join(
        f"FILE: {target.relative_path}\n\n{target.content}"
        for target in targets
    )
    names = " and ".join(target.relative_path for target in targets)
    user_prompt = (
        f"THE TASK IS UNCHANGED: {goal_text}\n\n"
        f"{spec_section}"
        f"Steps of the current plan wrote {names}, and later steps "
        f"measured the result: {targets[0].criterion_detail}. The "
        "failure spans both files; each is shown below exactly as "
        f"it stands now, under its FILE: header.\n\n"
        f"{diagnostics_block}\n\n"
        f"{files_section}\n\n"
        "Return search/replace edit blocks for these two files "
        "ONLY, grouped under a line 'FILE: <path>' naming each "
        "file exactly as shown — one section per file, every "
        "SEARCH text copied character-for-character from its own "
        "file's section and appearing exactly once in that file. "
        "Do not write either whole file and do not touch any "
        "other file."
    )
    pair_addendum = (
        "\n\nPAIR FORM: this repair spans TWO files. Group the "
        "blocks under a line 'FILE: <path>' per file, exactly as "
        "the task names them; every SEARCH text belongs to the "
        "file of its own section."
    )
    return _SCOPED_EDIT_PROMPT + pair_addendum, user_prompt


def _scoped_edit_sections(
    response: str, targets: list[_ScopedEditTarget]
) -> tuple[dict[str, list[ScopedEdit]] | None, str | None]:
    """Split a scoped-edit response into per-file edit lists.

    Returns (sections, None) on success — sections maps each
    target's relative path to its edits — or (None, problem) with
    problem "malformed" (a block or FILE section that does not
    parse), "empty" (a file's section carries no blocks), or
    "missing_section" (a pair target has no section). The single-
    file form is the step-1 format unchanged: bare blocks, no
    header. The pair form requires one 'FILE: <path>' section per
    target; a block marker before the first header, an unknown or
    repeated header, is malformed — a block in the wrong section
    then fails application against that section's file, which is
    the atomicity the candidate relies on.
    """
    if len(targets) == 1:
        edits = parse_scoped_edits(response)
        if edits is None:
            return None, "malformed"
        if not edits:
            return None, "empty"
        return {targets[0].relative_path: edits}, None
    wanted = {target.relative_path for target in targets}
    sections: dict[str, list[str]] = {}
    current: str | None = None
    for line in response.splitlines():
        stripped = line.strip()
        if stripped.startswith("FILE:"):
            name = stripped[len("FILE:") :].strip()
            if name not in wanted or name in sections:
                return None, "malformed"
            sections[name] = []
            current = name
            continue
        if current is None:
            if stripped.startswith(("<<<<<<<", "=======", ">>>>>>>")):
                return None, "malformed"
            continue
        sections[current].append(line)
    if len(sections) != len(targets):
        return None, "missing_section"
    parsed: dict[str, list[ScopedEdit]] = {}
    for target in targets:
        edits = parse_scoped_edits("\n".join(sections[target.relative_path]))
        if edits is None:
            return None, "malformed"
        if not edits:
            return None, "empty"
        parsed[target.relative_path] = edits
    return parsed, None


def _scoped_edit_candidate_nodes(
    plan: ExecutionPlan,
    edited: list[tuple[_ScopedEditTarget, str]],
) -> list[PlanNode]:
    """Same plan, the edited nodes' contents replaced.

    Mirrors _local_repair_candidate_nodes (cycle 8): every node is
    deep-copied with its execution state reset, only the culprits'
    contents change, and each culprit records what it answers so
    the judge's delta validation sees a genuine, stated
    difference. ``edited`` carries one (target, new content) pair
    per edited file — one for a single-file repair, two for a pair
    (campaign build #2); each file's edit set was applied
    all-or-nothing before this builder runs, so the candidate is
    never half-applied.
    """
    replacements = {
        target.culprit_id: (target, new_content)
        for target, new_content in edited
    }
    pair = len(edited) > 1
    nodes: list[PlanNode] = []
    for node in plan.nodes:
        copied = node.model_copy(deep=True)
        copied.status = PlanStatus.DRAFT
        copied.measurement = {}
        copied.error = None
        copied.exit_code = None
        copied.duration_s = None
        inputs = dict(copied.inputs or {})
        for key in _EXECUTOR_RESIDUE_INPUT_KEYS:
            inputs.pop(key, None)
        copied.inputs = inputs
        if copied.id in replacements:
            target, new_content = replacements[copied.id]
            copied.inputs = {**inputs, "content": new_content}
            note = (
                f"scoped-edit repair"
                + (" (pair)" if pair else "")
                + f": {target.relative_path} edited in "
                f"response to the measured failure "
                f"({target.criterion_detail}); search/replace blocks "
                f"applied mechanically to the file as it stood, the "
                f"rest of the file preserved by construction"
            )
            copied.differs_by = (
                f"{copied.differs_by}; {note}" if copied.differs_by else note
            )
            if target.failed_id is not None:
                copied.responds_to = target.failed_id
        nodes.append(copied)
    return nodes


def _scoped_edit_shape_repair_block(
    problem: str | None, targets: list[_ScopedEditTarget]
) -> str:
    """The format re-ask after a no-blocks response (build #13).

    Build #8's shape-repair pattern for the seam: the previous
    response's defect named in plain words, the exact required
    block format restated, one minimal worked example against a
    generic snippet, and the contract's boundaries restated —
    prose and whole-file returns are not answers; the only
    non-block answer is the explicitly empty return the seam's
    contract already allows when the file is already correct.
    """
    if problem == "missing_section":
        defect = (
            "your previous response did not group its blocks "
            "under one 'FILE: <path>' section per file — a "
            "repair spanning two files must carry both sections, "
            "one per file, or it cannot be applied"
        )
    else:
        defect = (
            "your previous response carried no SEARCH/REPLACE "
            "edit blocks at all — no block in the required format "
            "was found in it"
        )
    lines = [
        "Your previous response was REJECTED — it did not answer "
        "in the required format:",
        f"  - {defect}",
        "",
        "The ONLY acceptable answer is search/replace edit "
        "blocks in EXACTLY this format, one block per change:",
        "",
        "<<<<<<< SEARCH",
        "<existing text, copied character-for-character from "
        "the file>",
        "=======",
        "<the new text>",
        ">>>>>>> REPLACE",
        "",
        "Worked example — changing one line of a file:",
        "",
        "<<<<<<< SEARCH",
        "LIMIT = 10",
        "=======",
        "LIMIT = 20",
        ">>>>>>> REPLACE",
        "",
        "Prose explanations, JSON, and whole-file returns are "
        "NOT acceptable answers, and neither is a summary of the "
        "change you intend: return the blocks themselves.",
    ]
    if len(targets) > 1:
        headers = " and ".join(
            f"'FILE: {target.relative_path}'" for target in targets
        )
        lines += [
            f"This repair spans TWO files: group the blocks "
            f"under the lines {headers} — one section per file, "
            "every SEARCH text copied from its own file's "
            "section above.",
            "",
        ]
    lines += [
        "One exception, from the repair contract itself: if — "
        "and only if — the file is already correct against the "
        "goal and the diagnostics, return an empty response (no "
        "text at all) rather than inventing an edit. Any other "
        "answer must be edit blocks.",
        "Return the edit blocks only.",
    ]
    return "\n".join(lines)


def try_scoped_edit_repair(
    plan: ExecutionPlan,
    brief: dict[str, Any],
    settings: LLMSettings | None = None,
    declines: list[dict[str, Any]] | None = None,
) -> list[PlanNode] | None:
    """Attempt a scoped-edit repair of a failed plan version.

    Returns the replacement node list for a new version of the same
    plan — the suspect file's (or pair's) content with the model's
    search/replace blocks applied, every other node preserved — or
    None when the suspect cannot be identified with confidence, the
    model's answer carries no applicable edit set, an edited file
    fails syntax or the full validator stack, or the edit changes
    nothing. None always means the caller proceeds with the
    whole-task re-plan exactly as before; this function never
    raises.

    Campaign build #2: when ``declines`` is supplied, a None return
    appends exactly one structured record to it —
    {"seam": "scoped_edit_repair", "reason": <code>, "detail":
    <short string>} — including the blanket-exception path below
    (reason "internal_error"). Arm #10 declined its only repair
    opportunity with no trace anywhere; that is the defect this
    record exists to end.

    Campaign build #13: every model call this seam makes is
    recorded with its full raw response (_record_seam_attempt),
    and a response carrying no parseable edit blocks earns one
    format re-ask inside the same invocation — arm #22 declined
    3/3 no_edit_blocks with the responses recorded nowhere; both
    halves of that are the defect this ends.
    """
    before = len(declines) if declines is not None else 0
    try:
        return _try_scoped_edit_repair(plan, brief, settings, declines)
    except Exception as exc:  # noqa: BLE001 - any doubt falls back to whole-task re-plan
        if declines is not None and len(declines) == before:
            declines.append(
                {
                    "seam": "scoped_edit_repair",
                    "reason": "internal_error",
                    "detail": str(exc)[:200],
                }
            )
        return None


_CRITERION_REPAIR_TYPES = ("file_matches", "file_exists", "exit_code")


def _criterion_repair_diagnostics(
    brief: dict[str, Any], root: Path
) -> tuple[str, dict[str, dict[str, Any]], list[str]]:
    """Criterion-only diagnostics for the scoped-edit seam (#175).

    Diagnosis #173: a write node that fails ONLY on deterministic
    criteria (file_matches / file_exists / exit_code) -- no failing
    tests, no probe flows -- had no repair-note channel at all:
    local_repair declines because the failed node is itself a
    write node, and this seam declined no_diagnostics because the
    brief names no failing tests. The failed criteria themselves
    are the diagnostics: each names the file the node wrote and
    the check detail the measurer recorded. When EVERY failed
    entry in the brief is a write node whose measured failures are
    all deterministic-criterion failures, this returns a
    diagnostics block, a suspect map naming each failed node's own
    written file, and synthetic failing ids (one per failed
    criterion). Any other shape returns ("", {}, []) and the seam
    declines exactly as before.
    """
    entries = [
        entry
        for entry in brief.get("failed_nodes") or []
        if isinstance(entry, dict)
    ]
    if not entries:
        return "", {}, []
    lines = [
        "Criterion diagnostics (system -- computed from this run's "
        "own criterion measurements, not from a model's account of "
        "them):"
    ]
    suspect_map: dict[str, dict[str, Any]] = {}
    failing: list[str] = []
    for entry in entries:
        node_id = entry.get("id")
        inputs = entry.get("inputs") or {}
        target = inputs.get("file_path") or inputs.get("path")
        if not isinstance(node_id, str) or not isinstance(target, str):
            return "", {}, []
        measurement = entry.get("measurement") or {}
        if not isinstance(measurement, dict):
            return "", {}, []
        if measurement.get("verdict") != "FAIL":
            return "", {}, []
        failed_results = [
            result
            for result in measurement.get("results") or []
            if isinstance(result, dict)
            and result.get("measured")
            and not result.get("passed")
        ]
        if not failed_results:
            return "", {}, []
        relative = _root_relative(str(target), root)
        for result in failed_results:
            criterion = result.get("criterion") or {}
            ctype = str(criterion.get("type") or "")
            if ctype not in _CRITERION_REPAIR_TYPES:
                return "", {}, []
            synthetic = f"criterion:{node_id}:{ctype}"
            detail = str(result.get("detail") or "")
            if synthetic not in suspect_map:
                suspect_map[synthetic] = {
                    "file": None,
                    "modules": [relative],
                }
                failing.append(synthetic)
            lines.append(
                f"Failed criterion {synthetic} on {relative}: {detail}"
            )
    if not failing:
        return "", {}, []
    lines.append(
        "Precedence (system): the criteria above are the system's "
        "own deterministic checks against the file the failed node "
        "wrote -- the suspect is that file's content, not the "
        "check. Repair the file so the recorded criteria pass."
    )
    return "\n".join(lines), suspect_map, failing


def _criterion_edit_targets(
    plan: ExecutionPlan,
    brief: dict[str, Any],
    root: Path,
    declines: list[dict[str, Any]] | None = None,
) -> list[_ScopedEditTarget] | None:
    """Targets for a criterion-only failure: the failed write
    nodes themselves (#175).

    Mirrors _scoped_edit_targets' per-file requirements -- exactly
    one writer of the file in this plan version, node content
    byte-identical to disk, the seam's size cap -- except the
    culprit may be the FAILED node itself: a criterion failure
    means the write executed and its criterion failed, so the
    node is not COMPLETED and the ordinary completed-writer rule
    can never name it. That gap is precisely the shape #173
    diagnosed. Declines append their record exactly as in
    _scoped_edit_targets.
    """

    def decline(reason: str, detail: str = "") -> None:
        if declines is not None:
            declines.append(
                {
                    "seam": "scoped_edit_repair",
                    "reason": reason,
                    "detail": detail,
                }
            )
        return None

    nodes_by_id = {node.id: node for node in plan.nodes}
    targets: list[_ScopedEditTarget] = []
    seen_files: set[str] = set()
    for entry in brief.get("failed_nodes") or []:
        if not isinstance(entry, dict):
            continue
        node_id = entry.get("id")
        node = nodes_by_id.get(node_id) if isinstance(node_id, str) else None
        if node is None:
            return decline(
                "failed_node_unknown",
                f"failed node {node_id!r} is not in this plan version",
            )
        target = _node_write_target(node)
        if target is None:
            return decline(
                "failed_node_not_write",
                f"failed node {node_id} writes no file this seam can target",
            )
        resolved = str(_resolve_plan_target(target, root).resolve())
        if resolved in seen_files:
            continue
        seen_files.add(resolved)
        writers = [
            candidate
            for candidate in plan.nodes
            if _node_write_target(candidate) is not None
            and str(
                _resolve_plan_target(
                    _node_write_target(candidate) or "", root
                ).resolve()
            )
            == resolved
        ]
        if len(writers) != 1:
            return decline(
                "multiple_writers",
                f"{len(writers)} write nodes wrote {target}",
            )
        content = (node.inputs or {}).get("content")
        if not isinstance(content, str) or not content:
            return decline(
                "content_missing",
                f"failed node {node_id} carries no content",
            )
        if len(content) > _SCOPED_EDIT_MAX_FILE_CHARS:
            return decline(
                "file_too_large",
                f"{target} is {len(content)} chars, over the "
                f"{_SCOPED_EDIT_MAX_FILE_CHARS}-char seam cap",
            )
        try:
            disk_source = Path(resolved).read_text(encoding="utf-8")
        except OSError:
            return decline(
                "disk_unreadable",
                f"the suspect file {target} cannot be read from disk",
            )
        if disk_source != content:
            return decline(
                "disk_drift",
                f"the on-disk text of {target} differs from the "
                "failed node's content",
            )
        measurement = entry.get("measurement") or {}
        details = [
            str(result.get("detail") or "")
            for result in measurement.get("results") or []
            if isinstance(result, dict)
            and result.get("measured")
            and not result.get("passed")
        ]
        targets.append(
            _ScopedEditTarget(
                failed_id=node_id,
                culprit_id=node.id,
                target_path=resolved,
                relative_path=_root_relative(target, root),
                content=content,
                failing_tests=[
                    fid
                    for fid in (
                        f"criterion:{node_id}:"
                        f"{(result.get('criterion') or {}).get('type')}"
                        for result in measurement.get("results") or []
                        if isinstance(result, dict)
                        and result.get("measured")
                        and not result.get("passed")
                    )
                ],
                criterion_detail=(
                    f"node {node_id} failed its own criteria: "
                    + "; ".join(details)
                ),
            )
        )
    if not targets:
        return decline(
            "no_criterion_targets",
            "no failed write node could be targeted",
        )
    if len(targets) > 2:
        return decline(
            "suspect_not_unique",
            f"{len(targets)} criterion-failed files; the seam "
            "targets one file or a minimal pair",
        )
    return targets


def _try_scoped_edit_repair(
    plan: ExecutionPlan,
    brief: dict[str, Any],
    settings: LLMSettings | None,
    declines: list[dict[str, Any]] | None = None,
) -> list[PlanNode] | None:
    def decline(reason: str, detail: str = "") -> None:
        if declines is not None:
            declines.append(
                {
                    "seam": "scoped_edit_repair",
                    "reason": reason,
                    "detail": detail,
                }
            )
        return None

    metadata = plan.metadata or {}
    pinned_contract = _contract_from_metadata(metadata)
    stamped = metadata.get("repo_root")
    root = (
        Path(stamped)
        if isinstance(stamped, str) and stamped
        else resolve_repo_root(None)
    )
    goal = brief.get("goal")
    goal_text = plan.intent.goal
    if isinstance(goal, dict) and isinstance(goal.get("objective"), str):
        goal_text = goal["objective"]
    # Spec grounding (2026-11-23): a goal-named spec reaches the
    # repair call verbatim too. An unloadable named spec raises
    # SpecContextError, which try_scoped_edit_repair's blanket
    # fallback turns into a whole-task re-plan — where the same
    # loader raises it loudly at planning.
    specs = goal_named_specs(goal_text, root)
    diagnostics_block, suspect_map = _replan_diagnostics(
        brief,
        root,
        has_spec=bool(specs),
        spec_paths=[spec.path for spec in specs],
    )
    targets_brief = brief
    criterion_targets: list[_ScopedEditTarget] | None = None
    if not diagnostics_block:
        # Campaign build #12: a brief with no failing tests can
        # still carry the loop's probe evidence — the timeout
        # class, where the plan's own test node hung and named
        # nothing. When the failed probe flows name exactly one
        # produced file, they stand in for the failing tests:
        # the seam targets that file with the flows as its
        # diagnostics (the failed-flow count is judged against
        # the same suspect cap in _scoped_edit_targets). Only
        # when neither source names a suspect does the seam
        # decline no_diagnostics, exactly as before.
        probe_block, probe_map, probe_failing = _probe_repair_diagnostics(
            brief,
            has_spec=bool(specs),
            spec_paths=[spec.path for spec in specs],
        )
        if probe_block:
            diagnostics_block, suspect_map = probe_block, probe_map
            targets_brief = {**brief, "failing_tests": probe_failing}
        else:
            # QUEUE #175 (diagnosis #173): a criterion-only failure
            # of a write node -- no failing tests, no probe flows --
            # still carries diagnostics: the failed criteria
            # themselves, computed from the brief's measurements.
            # Mint the repair note through this seam instead of
            # declining no_diagnostics and leaving the shape with
            # no repair channel at all.
            crit_block, crit_map, crit_failing = (
                _criterion_repair_diagnostics(brief, root)
            )
            if not crit_block:
                return decline(
                    "no_diagnostics",
                    "the brief names no failing tests, so no diagnostics "
                    "block (and no suspect map) was computed",
                )
            diagnostics_block, suspect_map = crit_block, crit_map
            targets_brief = {**brief, "failing_tests": crit_failing}
            criterion_targets = _criterion_edit_targets(
                plan, brief, root, declines
            )
            if criterion_targets is None:
                # _criterion_edit_targets recorded the reason itself.
                return None
    targets = criterion_targets or _scoped_edit_targets(
        plan, targets_brief, root, suspect_map, declines
    )
    if targets is None:
        # _scoped_edit_targets recorded the reason itself.
        return None
    system_prompt, user_prompt = _scoped_edit_prompts(
        goal_text, targets, diagnostics_block, format_spec_context(specs)
    )
    effective = settings or LLMSettings.from_env()
    if effective.num_ctx is None:
        effective = dataclass_replace(effective, num_ctx=_PLANNER_NUM_CTX)
    # The repair returns edit blocks, not a plan envelope — the
    # envelope grammar would corrupt the payload (the cycle-2
    # two-channel finding). Build #14: the mode is stated
    # explicitly as unconstrained — dropping the schema alone
    # used to leave the transport substituting a "json" directive,
    # and arm #23 proved what that contradiction produces: six
    # fabricated API-error bodies, zero edit blocks.
    effective = dataclass_replace(
        effective, format_schema=None, format_mode="unconstrained"
    )
    # Campaign build #13: every seam call is recorded (raw
    # response included), and a response carrying no parseable
    # edit blocks earns ONE format re-ask — build #8's
    # shape-repair pattern, which content fill proved on exactly
    # this failure class: the first prompt's bare format demand
    # repeated is not steering, so the re-ask names the defect in
    # plain words, restates the exact block format with a worked
    # example, and restates the contract's one non-block answer
    # (an explicitly empty return when the file is already
    # correct). The re-ask is INSIDE this invocation: the seam
    # still rides the caller's one re-plan budget unit, and a
    # second no-blocks response declines no_edit_blocks exactly
    # as before — now with both responses on record. A MALFORMED
    # response (block markers present but broken) is not
    # re-asked: it declines malformed_edit_blocks on the first
    # response, as before — the model attempted the format and
    # broke its mechanics, a different defect from never
    # attempting it.
    seam_target = ", ".join(target.relative_path for target in targets)
    response = call_llm(system_prompt, user_prompt, settings=effective)
    # #184 P5: shared post-emission census on EVERY response,
    # before section parsing (see _try_local_repair) -- a looped
    # response declines as repetition_census, with no re-ask.
    census = _response_repetition_census(response, "scoped_edit")
    if census is not None:
        _record_seam_attempt(
            seam="scoped_edit",
            attempt=1,
            outcome="rejected",
            response_text=response,
            decline_reason="repetition_census",
            plan_id=plan.plan_id,
            plan_version=brief.get("plan_version"),
            target=seam_target,
        )
        return decline("repetition_census", census)
    sections, problem = _scoped_edit_sections(response, targets)
    if sections is None and _is_fabricated_error_body(response):
        problem = "error_body"
    _record_seam_attempt(
        seam="scoped_edit",
        attempt=1,
        outcome="accepted" if sections is not None else "rejected",
        response_text=response,
        decline_reason=(
            ""
            if sections is not None
            else _scoped_edit_decline_reason(problem)
        ),
        plan_id=plan.plan_id,
        plan_version=brief.get("plan_version"),
        target=seam_target,
    )
    if sections is None and problem in ("empty", "missing_section", "error_body"):
        response = call_llm(
            system_prompt,
            user_prompt
            + "\n\n"
            + _scoped_edit_shape_repair_block(problem, targets),
            settings=effective,
        )
        census = _response_repetition_census(response, "scoped_edit")
        if census is not None:
            _record_seam_attempt(
                seam="scoped_edit",
                attempt=2,
                outcome="rejected",
                response_text=response,
                decline_reason="repetition_census",
                shape_repair=True,
                plan_id=plan.plan_id,
                plan_version=brief.get("plan_version"),
                target=seam_target,
            )
            return decline("repetition_census", census)
        sections, problem = _scoped_edit_sections(response, targets)
        if sections is None and _is_fabricated_error_body(response):
            problem = "error_body"
        _record_seam_attempt(
            seam="scoped_edit",
            attempt=2,
            outcome="accepted" if sections is not None else "rejected",
            response_text=response,
            decline_reason=(
                ""
                if sections is not None
                else _scoped_edit_decline_reason(problem)
            ),
            shape_repair=True,
            plan_id=plan.plan_id,
            plan_version=brief.get("plan_version"),
            target=seam_target,
        )
    if sections is None:
        if problem == "malformed":
            return decline(
                "malformed_edit_blocks",
                "the model's response carries a malformed edit "
                "block or FILE section",
            )
        if problem == "error_body":
            return decline(
                "error_body_response",
                "the model's response was a fabricated API-error "
                "body (an invented {\"error\": ...} object), not "
                "edit blocks",
            )
        if problem == "missing_section":
            return decline(
                "no_edit_blocks",
                "the model's response has no FILE section for one "
                "of the pair's files",
            )
        return decline(
            "no_edit_blocks",
            "the model's response carries no edit blocks",
        )
    edited: list[tuple[_ScopedEditTarget, str]] = []
    for target in targets:
        try:
            new_content = apply_scoped_edits(
                target.content, sections[target.relative_path]
            )
        except ScopedEditError as exc:
            # Candidate-level atomicity: one file's failing edit
            # set declines the whole candidate — a half-applied
            # pair is never produced.
            return decline(
                "blocks_failed_to_apply",
                f"{target.relative_path}: {exc.kind}: {exc}",
            )
        if new_content == target.content:
            return decline(
                "no_change",
                f"the edit set for {target.relative_path} changes "
                "nothing",
            )
        if target.relative_path.endswith(".py"):
            syntax = python_syntax_error(new_content)
            if syntax is not None:
                return decline(
                    "syntax_error", f"{target.relative_path}: {syntax}"
                )
            # Campaign build #3: edit grounding, as in cycle 8's
            # seam — the edited content must answer to the file it
            # lands in (arm #11: edits that applied cleanly and
            # referenced self.store for self.server.store).
            # Campaign build #15: attribute chains decline under
            # their own reason, as in cycle 8's seam above.
            chain_violations = attribute_grounding_violations(
                target.content, new_content
            )
            if chain_violations:
                return decline(
                    "ungrounded_attribute",
                    f"{target.relative_path}: "
                    + "; ".join(chain_violations),
                )
            grounding = edit_grounding_violations(target.content, new_content)
            if grounding:
                return decline(
                    "ungrounded_reference",
                    f"{target.relative_path}: " + "; ".join(grounding),
                )
        edited.append((target, new_content))
    nodes = _scoped_edit_candidate_nodes(plan, edited)
    workspace = (plan.intent.constraints or {}).get("workspace")
    records, _cheap = _collect_plan_error_records(
        nodes,
        root,
        goal_text,
        workspace,
        index=build_repo_index(root),
        modules=_ModuleSourceCache(),
        contract=(
            pinned_contract
            if pinned_contract is not None
            else _CONTRACT_UNSUPPLIED
        ),
        plan_context="derivative",
    )
    if records:
        return decline(
            "validator_records",
            "candidate rejected: "
            + ", ".join(sorted({record.code for record in records})),
        )
    return nodes
