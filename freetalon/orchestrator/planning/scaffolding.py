"""Interpreter normalization, anchored-edit scaffolds, and heredoc materialization."""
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


_GROUNDED_INTERPRETER = "./.venv/bin/python"


_INTERPRETER_REWRITES = {
    "./venv/bin/python": _GROUNDED_INTERPRETER,
    "venv/bin/python": _GROUNDED_INTERPRETER,
    "python": _GROUNDED_INTERPRETER,
    "python3": _GROUNDED_INTERPRETER,
}


_INTERPRETER_SEGMENT_SPLIT_RE = re.compile(r"(\n|&&|\|\||;|\|)")


def _heredoc_body_spans(command: str) -> list[tuple[int, int]]:
    """Character spans of heredoc bodies in a bash command.

    Mirrors _strip_heredoc_bodies' detection (same regex, same line
    walk): the head line and the closing marker line are shell and stay
    unprotected; the lines between them are file content and are never
    rewritten. An unterminated heredoc protects nothing past its head
    line, exactly as the strip leaves the tail in place for validation.
    """
    spans: list[tuple[int, int]] = []
    rest_start = 0
    while True:
        match = _STRIP_HEREDOC_RE.search(command, rest_start)
        if not match:
            return spans
        head_end = command.find("\n", match.end())
        if head_end == -1:
            return spans
        body_start = head_end + 1
        marker = match.group("marker")
        cursor = body_start
        marker_start: int | None = None
        while cursor < len(command):
            line_end = command.find("\n", cursor)
            if line_end == -1:
                line_end = len(command)
            if command[cursor:line_end].strip() == marker:
                marker_start = cursor
                rest_start = line_end
                break
            cursor = line_end + 1
        if marker_start is None:
            return spans
        spans.append((body_start, marker_start))


def _scan_token_span(text: str, start: int) -> tuple[int, int] | None:
    """Raw span of the next shell token at/after ``start``.

    Quote- and escape-aware, mirroring shlex's token boundaries for the
    first tokens of a segment: whitespace separates, a backslash escapes
    the next character, single quotes are literal, double quotes allow
    backslash escapes. Returns None when only whitespace remains.
    """
    index = start
    while index < len(text) and text[index] in " \t":
        index += 1
    if index >= len(text):
        return None
    token_start = index
    while index < len(text):
        char = text[index]
        if char in " \t":
            break
        if char == "\\":
            index += 2
            continue
        if char == "'":
            close = text.find("'", index + 1)
            if close == -1:
                return token_start, len(text)
            index = close + 1
            continue
        if char == '"':
            cursor = index + 1
            while cursor < len(text):
                if text[cursor] == "\\":
                    cursor += 2
                    continue
                if text[cursor] == '"':
                    break
                cursor += 1
            index = cursor + 1 if cursor < len(text) else len(text)
            continue
        index += 1
    return token_start, index


def _normalize_segment_interpreter(segment: str) -> str:
    """Rewrite one shell segment's interpreter token, when covered.

    The interpreter token is identified exactly as _bash_interpreter_errors
    identifies it: shlex tokens, leading env assignments stripped, first
    remaining token. Only an exact match against _INTERPRETER_REWRITES is
    rewritten, at its raw span (a quoted command word loses its quotes --
    the replacement needs none). Anything else -- skip tokens, other
    binaries, paths outside the covered spellings, segments shlex cannot
    tokenize -- is returned byte-identical for the validator to judge.
    """
    try:
        tokens = shlex.split(segment)
    except ValueError:
        return segment
    index = 0
    while index < len(tokens) and re.match(
        r"^[A-Za-z_][A-Za-z0-9_]*=", tokens[index]
    ):
        index += 1
    if index >= len(tokens):
        return segment
    replacement = _INTERPRETER_REWRITES.get(tokens[index])
    if replacement is None:
        return segment
    span: tuple[int, int] | None = None
    position = 0
    for _ in range(index + 1):
        span = _scan_token_span(segment, position)
        if span is None:
            return segment
        position = span[1]
    return segment[: span[0]] + replacement + segment[span[1] :]


def _normalize_bash_interpreters(command: str) -> str:
    """Normalize every covered interpreter token in a bash command.

    Segments are split exactly as the validator splits them
    (_INTERPRETER_SEGMENT_RE); heredoc body lines are file content, not
    shell, and are never rewritten. A command with no covered token is
    returned byte-identical.
    """
    if not command:
        return command
    protected = _heredoc_body_spans(command)
    parts = _split_shell_segments(command, keep_separators=True)
    out: list[str] = []
    offset = 0
    for position, part in enumerate(parts):
        start = offset
        offset += len(part)
        if position % 2 == 1 or not part:
            out.append(part)
            continue
        if any(start < end and begin < offset for begin, end in protected):
            out.append(part)
            continue
        out.append(_normalize_segment_interpreter(part))
    return "".join(out)


def _normalize_plan_interpreters(nodes_raw: list[Any]) -> None:
    """Apply interpreter normalization to a raw plan's bash commands.

    Walks exactly the strings the validator treats as bash commands:
    the 'command'/'cmd' input of bash/shell_exec nodes (the strings
    _command_errors validates) and the 'command' of exit_code criteria
    (the strings _usable_criterion_error validates). Scaffold contents
    and every other input are file content or data, never commands, and
    are not touched. Runs on the raw node dicts before
    normalize_plan_nodes, so the PlanNodes the executor receives carry
    the normalized commands.
    """
    for node in nodes_raw:
        if not isinstance(node, dict):
            continue
        if node.get("assigned_claw") in ("bash", "shell_exec"):
            inputs = node.get("inputs")
            if isinstance(inputs, dict):
                for key in ("command", "cmd"):
                    value = inputs.get(key)
                    if isinstance(value, str):
                        inputs[key] = _normalize_bash_interpreters(value)
        criteria = node.get("criteria")
        if isinstance(criteria, list):
            for criterion in criteria:
                if isinstance(criterion, dict):
                    value = criterion.get("command")
                    if isinstance(value, str):
                        criterion["command"] = _normalize_bash_interpreters(value)


_EDIT_POSITIONS = ("replace", "after", "before")


_EDIT_SHAPE_EXAMPLE = (
    'ANCHORED EDIT — to change ONE definition of an existing module, '
    'a scaffold node\'s inputs may be {"file_path": "<path>", '
    '"anchor": "<qualified definition name, e.g. '
    'ClassName.method_name>", "position": "replace" | "after" | '
    '"before", "content": "<only the new code, written at the '
    'indentation it has in the file>"}: "replace" substitutes the '
    'anchored definition (content is its complete new version, def '
    'line included), "after"/"before" insert the content as a '
    'sibling next to it. The system applies the edit to the current '
    'file, so every other definition is preserved — never retype '
    'the whole module.'
)


_SCOPED_EDIT_SHAPE_EXAMPLE = (
    'SCOPED EDITS — to change an existing file without retyping '
    'it, a scaffold node\'s inputs may be {"file_path": "<path>", '
    '"edits": [{"search": "<text copied exactly from the current '
    'file>", "replace": "<the new text>"}, ...]} with NO "content": '
    'each search text must occur exactly once in the file as it '
    'stands, the system applies every edit mechanically, and '
    'everything outside the searched spans is preserved exactly. '
    'Use this (or an anchored edit for one Python definition) '
    'whenever the target file already exists; reserve whole-file '
    '"content" for creating a NEW file.'
)


def _definition_spans(source: str) -> list[tuple[str, int, int, int]]:
    """(qualified name, first line, last line, indent) per definition.

    The span walk mirrors repo_index.qualified_def_names exactly —
    it descends only through def/class nodes (a definition nested
    under an ``if``/``try`` inside a function is invisible to both),
    so the spans and the qualified names the guard and the
    grounding use always agree. A definition's first line is its
    first decorator line when it has decorators. [] when the
    source does not parse.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    spans: list[tuple[str, int, int, int]] = []

    def _visit(node: ast.AST, prefix: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(
                child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
            ):
                qualified = prefix + child.name
                start = child.lineno
                for decorator in child.decorator_list:
                    start = min(start, decorator.lineno)
                spans.append(
                    (
                        qualified,
                        start,
                        child.end_lineno or child.lineno,
                        child.col_offset,
                    )
                )
                _visit(child, qualified + ".")

    _visit(tree, "")
    return spans


def _route_branch_anchor(source: str, route: str) -> str | None:
    """Qualified name of the definition holding a route's branch.

    The innermost definition whose span covers an ``if`` whose test
    compares something == the route literal (the same branch shape
    repo_index._route_branch reads) — for /health in freetalon/api.py,
    HiveAPIServer.start.Handler.do_GET. None when the source does
    not parse or no such branch sits inside a definition.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None
    spans = _definition_spans(source)
    if not spans:
        return None
    for node in ast.walk(tree):
        if not isinstance(node, ast.If):
            continue
        test = node.test
        if not (
            isinstance(test, ast.Compare)
            and len(test.ops) == 1
            and isinstance(test.ops[0], ast.Eq)
            and len(test.comparators) == 1
            and isinstance(test.comparators[0], ast.Constant)
            and test.comparators[0].value == route
        ):
            continue
        containing = [
            span for span in spans if span[1] <= node.lineno <= span[2]
        ]
        if containing:
            return min(containing, key=lambda span: span[2] - span[1])[0]
    return None


def _delta_top_level_def_names(content: str) -> list[str] | None:
    """Top-level def names of a dedented edit delta, or None.

    A "replace" delta is ONE definition written at its file
    indentation; dedented, it must parse with exactly that
    definition at its top level. None when the dedented delta does
    not parse at all (a body fragment, a comment sketch, a syntax
    error) — the caller names the defect.
    """
    try:
        tree = ast.parse(textwrap.dedent(content))
    except SyntaxError:
        return None
    return [
        node.name
        for node in tree.body
        if isinstance(
            node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
        )
    ]


def _delta_syntax_detail(content: str) -> str:
    """The dedented delta's syntax error, or "" when it parses.

    Form: "<parser message> on line <n>: '<the line's text>'" — the
    line number and text are the content's own (dedent preserves
    both), so the model can find the exact line it wrote. The
    materialize rejection for an unparseable 'replace' delta names
    this defect: without it the rejection can only say "not a
    definition", which misdiagnoses a complete definition carrying
    a typo as a fragment (re-run #10 arm 3: gemma4's bracket
    mismatch, repeated verbatim 3x under the fragment text).
    """
    try:
        ast.parse(textwrap.dedent(content))
    except SyntaxError as exc:
        detail = _syntax_error_detail(exc)
        lines = content.splitlines()
        if exc.lineno is not None and 1 <= exc.lineno <= len(lines):
            return f"{detail}: {lines[exc.lineno - 1].strip()!r}"
        return detail
    return ""


_CODE_LINE_RE = re.compile(
    r"^(?:"
    r"(?:def|class|if|elif|else|for|while|try|except|finally|with|"
    r"return|import|from|pass|raise|assert|yield|await|async|lambda|"
    r"global|nonlocal|del|break|continue)\b"
    r"|@\w"
    r"|[A-Za-z_][\w.]*\s*(?:\(|\[|[+\-*/%@&|^]?=|//=|\*\*=|<<=|>>=|"
    r"==|!=|<=|>=)"
    r"|[\[{(]"
    r"|[\"']"
    r"|\d"
    r")"
)


def _delta_carries_code(content: str) -> bool:
    """True when an anchored edit's delta contains at least one real code line.

    Retry #32: retry #31's model echoed the grounded skeleton's
    delta blank — instruction prose — into the edit's content, but
    its re-wrap dropped the '#' markers from the prose lines, so
    is_placeholder_content (which strips comment lines and then
    finds prose, not a lone string) said False and
    _is_placeholder_stub (which needs a self-labeling comment)
    said False too: the delta fell through to the indentation
    gate and was rejected for starting at 0 spaces — a true fact
    naming the wrong defect, and a full-price rejection for what
    is a placeholder echo. A delta carries code when its dedented
    text parses with at least one real statement (anything but a
    lone docstring), or — when it does not parse, as with a body
    fragment or a typo'd def line — when at least one non-comment
    line is code-shaped (_CODE_LINE_RE). Comment/prose-only deltas
    carry no code, so the placeholder check in
    _materialize_scaffold_edit names them BEFORE indentation is
    judged and the rejection stays cheap; real code at the wrong
    indentation still reaches the indentation gate untouched.
    """
    try:
        tree = ast.parse(textwrap.dedent(content))
    except SyntaxError:
        tree = None
    if tree is not None:
        return any(
            not (
                isinstance(stmt, ast.Expr)
                and isinstance(stmt.value, ast.Constant)
                and isinstance(stmt.value.value, str)
            )
            for stmt in tree.body
        )
    for line in content.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith(("#", "//")):
            continue
        if _CODE_LINE_RE.match(stripped):
            return True
    return False


def _dedent_delta_lines(
    delta_lines: list[str], base_indent: int
) -> list[str] | None:
    """The delta with its own base indent removed, or None.

    The dedent a uniform copy survives: every non-blank line
    carries at least ``base_indent`` leading spaces (the first
    line is genuinely the least-indented line — a line dedented
    below the base, like a string-literal content line at
    column 0 under an indented def, breaks uniformity) and no
    line's leading whitespace mixes in a tab. Blank lines pass
    through untouched. None when the delta is not a uniform
    shift of anything — the caller keeps the indentation error.
    """
    dedented: list[str] = []
    for line in delta_lines:
        if not line.strip():
            dedented.append(line)
            continue
        whitespace = line[: len(line) - len(line.lstrip())]
        if "\t" in whitespace or len(whitespace) < base_indent:
            return None
        dedented.append(line[base_indent:])
    return dedented


def _delta_parses_as_code(lines: list[str]) -> bool:
    """True when the joined lines parse as Python code.

    The coherence bar for an "after"/"before" delta on the
    re-indent path: dedented by its own base indent, sibling
    code must parse as module-level code. ("replace" has the
    stricter bar — _delta_top_level_def_names must name exactly
    the anchored definition — applied by the shape check the
    gate already runs.)
    """
    try:
        ast.parse("\n".join(lines))
    except SyntaxError:
        return False
    return True


def _materialize_scaffold_edit(
    label: str,
    inputs: dict[str, Any],
    repo_root: str | Path | None,
    sources: dict[Path, str],
) -> tuple[str, bool] | None:
    """Materialize one node's anchored edit in place.

    On success the node's inputs hold the full materialized module
    as "content" (the "anchor"/"position" keys removed) and None is
    returned. On failure an (error, placeholder_delta) pair is
    returned and the inputs are left untouched: every error names
    the defect and the fix, so the repair round can steer.
    A delta whose indentation differs from the anchor's only by a
    uniform shift is re-indented to the anchor's indentation
    before splicing (retry #33); every other check judges the
    materialized module exactly as before.
    ``sources`` carries the current text per resolved target path
    across the nodes of one plan, seeded from disk: a second edit
    of the same module materializes against the first edit's
    result, not against the stale file.
    """
    anchor = inputs.get("anchor")
    position = inputs.get("position")
    target = inputs.get("file_path") or inputs.get("path")
    content = inputs.get("content")
    if not isinstance(anchor, str) or not anchor.strip():
        return (
            f"Planner node '{label}' carries a 'position' but no usable "
            "'anchor' — an anchored edit names the definition it "
            "changes: 'anchor' is a qualified definition name from the "
            "target module (e.g. 'ClassName.method_name'), 'position' "
            "is 'replace', 'after', or 'before', and 'content' holds "
            "only the new code. Drop both keys to scaffold a full file "
            "instead.",
            False,
        )
    if position not in _EDIT_POSITIONS:
        return (
            f"Planner node '{label}' anchors an edit on {anchor!r} "
            f"with position {position!r} — 'position' must be 'replace' "
            "(the content substitutes the anchored definition), "
            "'after', or 'before' (the content is inserted as a "
            "sibling next to it).",
            False,
        )
    if not isinstance(target, str) or not target:
        return (
            f"Planner node '{label}' anchors an edit on {anchor!r} but "
            "names no 'file_path' — an anchored edit needs the "
            "existing module's path in 'file_path'.",
            False,
        )
    if not isinstance(content, str):
        return (
            f"Planner node '{label}' anchors an edit on {anchor!r} in "
            f"{target!r} but its 'content' is missing or not a string "
            "— the content is the new code for the anchored "
            "definition, and nothing else.",
            False,
        )
    if not is_code_path(target) or Path(target).suffix.lower() != ".py":
        return (
            f"Planner node '{label}' anchors an edit on {target!r}, "
            "which is not a Python module — anchored edits work on "
            "existing Python modules only; scaffold the full content "
            "for anything else, without an 'anchor'.",
            False,
        )
    resolved = _resolve_plan_target(target, resolve_repo_root(repo_root))
    if resolved in sources:
        source = sources[resolved]
    else:
        try:
            source = resolved.read_text(encoding="utf-8")
        except OSError:
            return (
                f"Planner node '{label}' anchors an edit on {target!r}, "
                "which does not exist — an anchored edit changes an "
                "existing module; to create a new file, scaffold its "
                "full content without an 'anchor'.",
                False,
            )
    try:
        ast.parse(source)
    except SyntaxError as exc:
        return (
            f"Planner node '{label}' anchors an edit on {target!r}, "
            "whose current content does not parse as Python "
            f"({_syntax_error_detail(exc)}) — no definition in it can "
            "be anchored. Scaffold the full corrected module instead, "
            "without an 'anchor'.",
            False,
        )
    names = qualified_def_names(source)
    if len(names) < 4:
        return (
            f"Planner node '{label}' anchors an edit on {target!r}, "
            f"which has only {len(names)} definitions — too small for "
            "an anchored edit (the floor is four, the overwrite "
            "guard's). Scaffold the full updated module instead, "
            "without an 'anchor'.",
            False,
        )
    if (
        not content.strip()
        or is_placeholder_content(content)
        or _is_placeholder_stub(content)
        or not _delta_carries_code(content)
    ):
        return (
            f"Planner node '{label}' scaffolds {target!r} with an "
            "anchored edit whose content is placeholder content only "
            "(comments, prose, and/or a docstring — no code) — the "
            f"edit's content must be the real new code for {anchor!r}: "
            "the complete definition (def line included) for "
            "'replace', or the complete new sibling for "
            "'after'/'before', at its indentation in the file — not "
            "a comment about it, and not instructions copied from "
            "the prompt.",
            True,
        )
    spans = _definition_spans(source)
    matches = [span for span in spans if span[0] == anchor]
    if not matches:
        return (
            f"Planner node '{label}' anchors its edit on {anchor!r}, "
            f"which is not a definition of {target!r} — the module's "
            f"definitions are: {', '.join(names)}. Anchor on one of "
            "those names, exactly as written.",
            False,
        )
    if len(matches) > 1:
        return (
            f"Planner node '{label}' anchors its edit on {anchor!r}, "
            f"which names {len(matches)} definitions of {target!r} — "
            "an anchor must name exactly one. Anchor on a unique "
            "definition, or scaffold the full updated module instead.",
            False,
        )
    _name, start, end, indent = matches[0]
    delta_lines = content.splitlines()
    while delta_lines and not delta_lines[0].strip():
        delta_lines.pop(0)
    while delta_lines and not delta_lines[-1].strip():
        delta_lines.pop()
    delta_indent = len(delta_lines[0]) - len(delta_lines[0].lstrip())
    if delta_indent != indent:
        indentation_error = (
            f"Planner node '{label}' anchors an edit on {anchor!r} in "
            f"{target!r}, but the edit's content starts at "
            f"{delta_indent} spaces of indentation while {anchor!r} "
            f"sits at {indent} spaces in the file — write the new code "
            "at exactly the indentation it must have in the file (for "
            "'replace', the complete definition starting with its "
            f"def/class line at {indent} spaces).",
            False,
        )
        # Retry #33: absorb a UNIFORM shift — the model's copy
        # stripped (or added) the same columns on every line, the
        # mechanical variance the interpreter normalization
        # absorbs for command strings. The shift is uniform when
        # the delta dedents by its own base indent (the first
        # line's — the measure this gate has always used) and the
        # dedented form is coherent: for 'replace', exactly the
        # one anchored definition (the shape check below, applied
        # here to the dedented form); for 'after'/'before', it
        # parses as sibling code. Anything else — a line dedented
        # below the base, a tab-led line, a fragment, the wrong
        # definition — is not a uniform copy of the anchored code
        # and keeps the indentation error, both indents stated.
        dedented = _dedent_delta_lines(delta_lines, delta_indent)
        if dedented is None:
            return indentation_error
        if position == "replace":
            leaf = anchor.rsplit(".", 1)[-1]
            if _delta_top_level_def_names("\n".join(dedented)) != [leaf]:
                return indentation_error
        elif not _delta_parses_as_code(dedented):
            return indentation_error
        prefix = " " * indent
        delta_lines = [
            prefix + line if line.strip() else line for line in dedented
        ]
        content = "\n".join(delta_lines)
    if position == "replace":
        leaf = anchor.rsplit(".", 1)[-1]
        top = _delta_top_level_def_names(content)
        if top is None:
            # Cycle 14: the dedented content does not parse at all,
            # and the old text named only the fragment defect — but
            # the recorded failure (re-run #10 arm 3) was a COMPLETE
            # definition carrying a bracket mismatch: told to fix a
            # defect it did not have, the model repeated the content
            # verbatim 3x. Name the parser's own defect (detail +
            # the content line it lands on) first; the complete-
            # definition rule stays, as the frame the fix lands in.
            detail = _delta_syntax_detail(content)
            detail_part = f" ({detail})" if detail else ""
            return (
                f"Planner node '{label}' anchors a 'replace' edit on "
                f"{anchor!r} in {target!r}, but the content does not "
                f"parse as Python{detail_part} — for 'replace' the "
                f"content is the complete new version of {anchor!r} "
                "(decorators if any, the def/class line, and the whole "
                "body), at its indentation in the file, parsing exactly "
                "as written: find the defect named above (a bracket, "
                "quote, or indentation slip is the usual cause) and "
                "fix that line — not a fragment of its body and not a "
                "comment about it.",
                False,
            )
        if top != [leaf]:
            shown = ", ".join(top) if top else "no definition"
            return (
                f"Planner node '{label}' anchors a 'replace' edit on "
                f"{anchor!r} in {target!r}, but the content defines "
                f"{shown} at its top level — for 'replace' the content "
                f"is the complete new version of {anchor!r} alone (one "
                f"definition, named {leaf!r}), not the whole module. "
                "Put helper code inside the definition, or add it with "
                "a separate 'after' edit anchored on the same "
                "definition.",
                False,
            )
    if position == "replace":
        # Cycle 12: an elision marker inside the replacement body —
        # a comment standing in for the rest of the definition —
        # passes every check above (the content IS one complete
        # definition by shape) and the name-retention check below
        # (the definition survives; its branches do not). The delta
        # is judged here, before the splice, where the body is still
        # visible as a body. See _anchored_elision_marker.
        marker = _anchored_elision_marker("\n".join(delta_lines))
        if marker is not None:
            return (
                f"Planner node '{label}' anchors a 'replace' edit on "
                f"{anchor!r} in {target!r}, but the replacement body "
                f"elides the rest of {anchor!r} — it carries the "
                f"elision marker {marker!r}, a comment standing in "
                "for code the plan does not write. A 'replace' content "
                "substitutes the WHOLE definition: the splice keeps "
                "only what the content contains, so the code the "
                "marker stands in for is deleted (the definition "
                "keeps its name and loses its branches — a retention "
                "check on definition names cannot see the loss, and "
                "a file_exists criterion cannot either). Return the "
                f"complete new version of {anchor!r}: the current "
                "body carried over in full, with the goal's change "
                "applied — every branch the goal does not change "
                "keeps its real code, never a comment promising it.",
                False,
            )
    lines = source.splitlines()
    if position == "replace":
        lines[start - 1 : end] = delta_lines
    elif position == "after":
        lines[end:end] = delta_lines
    else:  # before
        lines[start - 1 : start - 1] = delta_lines
    materialized = "\n".join(lines)
    if source.endswith("\n"):
        materialized += "\n"
    try:
        ast.parse(materialized)
    except SyntaxError as exc:
        return (
            f"Planner node '{label}' anchors an edit on {anchor!r} in "
            f"{target!r}, but the result does not parse as Python "
            f"({_syntax_error_detail(exc)}) — the edit's content must "
            "be complete, valid code for the anchored definition at "
            "its indentation in the file.",
            False,
        )
    lost = [name for name in names if name not in qualified_def_names(materialized)]
    if lost:
        shown = ", ".join(lost[:8])
        if len(lost) > 8:
            shown += f", ... ({len(lost) - 8} more)"
        return (
            f"Planner node '{label}' anchors an edit on {anchor!r} in "
            f"{target!r}, but the result loses existing definitions: "
            f"{shown} — an anchored edit must keep every definition "
            "it does not replace. For 'replace', the content must be "
            f"the complete new version of {anchor!r} itself (same "
            "name, same indentation); inserted code must not swallow "
            "the definitions around the anchor.",
            False,
        )
    inputs["content"] = materialized
    inputs.pop("anchor", None)
    inputs.pop("position", None)
    # Provenance for the modify-path rule (campaign build #2): this
    # content was derived from an edit form, not authored whole —
    # the validator exempts it. Set only here (parse strips the key
    # from raw model nodes), never by the model.
    inputs["_materialized_from"] = "anchored_edit"
    sources[resolved] = materialized
    return None


def _materialize_scoped_edit(
    label: str,
    inputs: dict[str, Any],
    repo_root: str | Path | None,
    sources: dict[Path, str],
    *,
    identity_amnesty: bool = False,
    declarations: list[dict[str, Any]] | None = None,
) -> tuple[str, bool] | None:
    """Materialize one node's scoped-edit form in place.

    Mirrors _materialize_scaffold_edit's contract: on success the
    node's inputs hold the full materialized file as "content"
    (the "edits" key removed, "_materialized_from" stamped) and
    None is returned; on failure an (error, False) pair — a
    scoped-edit failure is never the placeholder class. The base
    text is the target's current text from the shared ``sources``
    chain (an earlier node's write in this same plan wins over the
    file on disk), application is the repair seam's deterministic
    machinery (exact match, exactly once, all-or-nothing), and the
    result feeds the chain for later nodes targeting the same file.
    """
    if "anchor" in inputs or "position" in inputs:
        return (
            f"Planner node '{label}' carries both an anchored edit "
            "('anchor'/'position') and scoped edits ('edits') — the "
            "two edit forms are alternatives: an anchored edit "
            "rewrites ONE Python definition by name, scoped edits "
            "rewrite exact text spans in any file. Keep one form.",
            False,
        )
    if "content" in inputs:
        return (
            f"Planner node '{label}' carries both 'content' and "
            "'edits' — an edit-form node carries only 'file_path' "
            "and 'edits' (the system produces the content by "
            "applying the edits to the current file); a create node "
            "carries only 'file_path' and 'content'. Drop one.",
            False,
        )
    target = inputs.get("file_path") or inputs.get("path")
    if not isinstance(target, str) or not target:
        return (
            f"Planner node '{label}' carries 'edits' but names no "
            "'file_path' — scoped edits change the existing file "
            "named in 'file_path'.",
            False,
        )
    edits_raw = inputs.get("edits")
    if not isinstance(edits_raw, list) or not edits_raw:
        return (
            f"Planner node '{label}' carries 'edits' that is not a "
            "non-empty list — 'edits' is a list of "
            '{"search": "<text copied exactly from the current '
            'file>", "replace": "<the new text>"} objects, one per '
            "change. To create a new file instead, scaffold its "
            "full 'content' and drop 'edits'.",
            False,
        )
    edits: list[ScopedEdit] = []
    for position, entry in enumerate(edits_raw, start=1):
        if (
            not isinstance(entry, dict)
            or not isinstance(entry.get("search"), str)
            or not entry.get("search")
            or not isinstance(entry.get("replace"), str)
        ):
            return (
                f"Planner node '{label}' has an 'edits' entry "
                f"(#{position}) that is not a usable edit: every "
                'edit is {"search": "<non-empty text copied exactly '
                'from the current file>", "replace": "<the new '
                'text>"} — the search text must be non-empty (an '
                "empty search is not a create form; scaffold new "
                "files with 'content').",
                False,
            )
        edits.append(
            ScopedEdit(search=entry["search"], replace=entry["replace"])
        )
    resolved = _resolve_plan_target(target, resolve_repo_root(repo_root))
    if resolved in sources:
        source = sources[resolved]
    else:
        try:
            source = resolved.read_text(encoding="utf-8")
        except OSError:
            return (
                f"Planner node '{label}' has scoped edits for "
                f"{target!r}, which does not exist — scoped edits "
                "change an existing file; to create a new file, "
                "scaffold its full 'content' instead, without "
                "'edits'.",
                False,
            )
    if identity_amnesty:
        # Bundle #143 (diagnosis #142 A): the re-plan SKELETON path
        # gets the fill path's identity-edit amnesty (build #17).
        # A condemned set mixing real edits with identity trailers
        # (run 3 attempt 3: 3 real edits + the __main__ trailer
        # copied unchanged) was rejected wholesale as no_op_edit;
        # here the identity edits that occur exactly once are
        # dropped as no-change declarations and recorded, and the
        # real edits are judged on their own. An all-identity set
        # is a no_change_declaration outcome — the node completes
        # as no-change, exactly as an all-declaration fill does —
        # never a no_op_edit rejection. Authored plans do NOT get
        # this: they are parsed without the amnesty and an identity
        # edit still rejects as no_op_edit (build #17's guard).
        real_dicts, declared = _split_identity_edits(
            [
                {"search": edit.search, "replace": edit.replace}
                for edit in edits
            ],
            source,
        )
        if declared:
            if declarations is not None:
                for entry in declared:
                    declarations.append(
                        {
                            "node": label,
                            "target": target,
                            "search_prefix": str(entry["search"])[:60],
                        }
                    )
            if not real_dicts:
                inputs["content"] = source
                inputs.pop("edits", None)
                inputs["_materialized_from"] = "no_change"
                sources[resolved] = source
                return None
            edits = [
                ScopedEdit(
                    search=entry["search"], replace=entry["replace"]
                )
                for entry in real_dicts
            ]
    # Bundle #143 (diagnosis #142 D): collect EVERY per-edit error
    # instead of raising on the first, with identity errors last —
    # apply_scoped_edits tests identity before occurrence, so a
    # set of fabricated searches wearing identity shape reported
    # only no_op_edit and masked every not_found (run 4 att. 2).
    edit_errors = collect_scoped_edit_errors(source, edits)
    if edit_errors:
        kinds = ", ".join(
            dict.fromkeys(error.kind for error in edit_errors)
        )
        details = "; ".join(str(error) for error in edit_errors)
        return (
            f"Planner node '{label}' has scoped edits for {target!r} "
            f"that do not apply ({kinds}): {details} — every search "
            "text must be copied character-for-character from the "
            "file as it stands and occur exactly once in it; widen "
            "a search text with more surrounding lines until it is "
            "unique, and never overlap two edits.",
            False,
        )
    try:
        materialized = apply_scoped_edits(source, edits)
    except ScopedEditError as exc:
        return (
            f"Planner node '{label}' has scoped edits for {target!r} "
            f"that do not apply ({exc.kind}): {exc} — every search "
            "text must be copied character-for-character from the "
            "file as it stands and occur exactly once in it; widen "
            "a search text with more surrounding lines until it is "
            "unique, and never overlap two edits.",
            False,
        )
    inputs["content"] = materialized
    inputs.pop("edits", None)
    # Provenance for the modify-path rule, as in the anchored form:
    # this content was derived from edits, not authored whole.
    inputs["_materialized_from"] = "scoped_edits"
    sources[resolved] = materialized
    return None


def _materialize_plan_edits(
    nodes_raw: list[Any],
    repo_root: str | Path | None,
    *,
    identity_amnesty: bool = False,
    declarations: list[dict[str, Any]] | None = None,
) -> None:
    """Rewrite edit-form scaffold nodes to full-content nodes.

    Runs on the raw node dicts in parse_planner_response, after
    interpreter normalization and before normalize_plan_nodes — the
    same in-place raw-dict seam. A node is an edit-form node when it
    is a scaffold/file_writer node whose inputs carry an "anchor"
    (or a stray "position" — a malformed edit, named as such) or
    "edits" (the scoped form, campaign build #2). Legacy full-content
    nodes are untouched. Errors from every edit node are collected
    into ONE numbered rejection in the house format, naming the
    model's own raw node ids; when every error is a placeholder
    delta, the rejection is cheap (the retry-#17 placeholder rule:
    a comment stub costs the model nothing to replace with real
    code, so the re-prompt is free) — and its records carry the
    'placeholder_delta' code, so the repair loop answers it with
    the grounded skeleton. Scoped-edit errors carry 'scoped_edit'.
    """
    errors: list[tuple[str, str]] = []
    sources: dict[Path, str] = {}
    for node_position, raw in enumerate(nodes_raw, start=1):
        if not isinstance(raw, dict):
            continue
        if raw.get("assigned_claw") not in ("scaffold", "file_writer"):
            continue
        inputs = raw.get("inputs")
        if not isinstance(inputs, dict):
            continue
        if (
            "anchor" not in inputs
            and "position" not in inputs
            and "edits" not in inputs
        ):
            continue
        raw_id = raw.get("id")
        label = raw_id if isinstance(raw_id, str) else f"position {node_position}"
        # Campaign build #3: the target's text BEFORE this node's
        # edit materializes (an earlier node's write in this plan
        # wins over disk, exactly as in the materializers), kept
        # for the grounding check below.
        target_value = inputs.get("file_path") or inputs.get("path")
        prior_source: str | None = None
        if isinstance(target_value, str) and target_value.endswith(".py"):
            resolved_prior = _resolve_plan_target(
                target_value, resolve_repo_root(repo_root)
            )
            if resolved_prior in sources:
                prior_source = sources[resolved_prior]
            else:
                try:
                    prior_source = resolved_prior.read_text(encoding="utf-8")
                except OSError:
                    prior_source = None
        if "edits" in inputs:
            outcome = _materialize_scoped_edit(
                label,
                inputs,
                repo_root,
                sources,
                identity_amnesty=identity_amnesty,
                declarations=declarations,
            )
            if outcome is not None:
                errors.append((outcome[0], "scoped_edit"))
                continue
        else:
            outcome = _materialize_scaffold_edit(label, inputs, repo_root, sources)
            if outcome is not None:
                error, placeholder = outcome
                errors.append(
                    (error, "placeholder_delta" if placeholder else "anchored_edit")
                )
                continue
        # Campaign build #3: edit grounding. The edit applied; now
        # its content must answer to the file it lands in. Arm #11's
        # anchored edits applied cleanly and then referenced
        # self.store for self.server.store — form success, content
        # failure, and the server hung. A reference the edit
        # INTRODUCES that the target cannot resolve (an attribute
        # the class never assigns, a call to a name the module does
        # not define or import) is a plan error here, in the same
        # rejection, with the same authored gating as every other
        # materialization defect.
        materialized_content = inputs.get("content")
        if prior_source is not None and isinstance(materialized_content, str):
            violations = edit_grounding_violations(
                prior_source, materialized_content
            )
            if violations:
                errors.append(
                    (
                        f"Planner node '{label}' has an edit for "
                        f"{target_value!r} whose new code introduces "
                        "ungrounded references: "
                        + "; ".join(violations)
                        + " — reference only attributes the class "
                        "assigns (in any of its methods, or through a "
                        "base class) and names the module defines or "
                        "imports; if the reference is the right one, "
                        "assign the attribute in the class as part of "
                        "the edit.",
                        "ungrounded_reference",
                    )
                )
    if not errors:
        return
    # Structured records (A/B refactor): a placeholder delta carries
    # its own code — it is cheap, and its repair round answers with
    # the grounded skeleton, not the materialization steering block.
    records = [
        PlanError(
            code=code,
            message=error,
            node_id=_node_id_from_message(error),
            stage=STAGE_MATERIALIZE,
        )
        for error, code in errors
    ]
    suffix_parts: list[str] = []
    if any(code in ("anchored_edit", "placeholder_delta") for _error, code in errors):
        suffix_parts.append(_EDIT_SHAPE_EXAMPLE)
    if any(code == "scoped_edit" for _error, code in errors):
        suffix_parts.append(_SCOPED_EDIT_SHAPE_EXAMPLE)
    raise _numbered_rejection(
        records,
        # BACKLOG #159 (F2): a scoped_edit rejection is cheap too --
        # an applicability fact about the search text (absent /
        # ambiguous / overlapping), repairable in one re-prompt by
        # widening it, exactly the #154(b) mechanical class. At
        # 5d2ec08 this stage's cheap flag covered only
        # placeholder_delta, so verification run 4's ambiguous-
        # search-text attempts spent both repairs per re-plan call
        # while their clause_coverage partners were free. Mixed
        # rejections (any other code alongside) stay
        # repair-spending, as before.
        cheap=all(
            code in ("placeholder_delta", "scoped_edit")
            for _error, code in errors
        ),
        suffix="\n" + "\n".join(suffix_parts),
    )


def _sole_heredoc_write(command: str) -> tuple[str, str] | None:
    """The (target, payload) of a bash command whose ONLY effect is one
    plain ``cat > target <<marker`` heredoc write, else None.

    The payload channel (cycle 2, steal #1b) may only reroute a write
    it can judge whole: exactly one extracted write, not an append,
    and nothing else in the command — no second write, no command
    chained after the closing marker, no ``cd`` prefix. Tee and echo
    writes are not this shape (their extraction differs) and keep the
    validator path they have today. The stripped shell (heredoc
    bodies removed) of a sole write is exactly two non-blank lines:
    the cat head and the closing marker.
    """
    writes = _bash_code_writes(command)
    if len(writes) != 1:
        return None
    target, content, is_append = writes[0]
    if is_append:
        return None
    shell = _strip_heredoc_bodies(command)
    lines = [line.strip() for line in shell.splitlines() if line.strip()]
    if len(lines) != 2:
        return None
    head, marker_line = lines
    match = _HEREDOC_RE.fullmatch(head)
    if match is None or marker_line != match.group("marker"):
        return None
    return target, content


def _indent_block_body(lines: list[str], header_index: int) -> list[str] | None:
    """Indent the body a compound header is missing, or None.

    The repair for the payload defect of CP2 / retry #33: a header
    line (``if __name__ == "__main__":``) whose body statement sits
    at the header's own indent (``unittest.main()`` at column 0), so
    the payload cannot parse at all. The un-indented statement has
    exactly one parseable reading — it is the header's body — so
    indenting it (and the lines that belong to it: the following
    lines indented deeper than it) by one level is a deterministic
    repair, verified by the caller re-parsing the result. None when
    the shape is anything else: no following statement, a body that
    is already indented (the error is elsewhere), or tabs in the
    indentation being shifted.
    """
    if header_index < 0 or header_index >= len(lines):
        return None
    header = lines[header_index]
    if not header.strip():
        return None
    header_indent = len(header) - len(header.lstrip(" "))
    body_index: int | None = None
    for index in range(header_index + 1, len(lines)):
        if lines[index].strip():
            body_index = index
            break
    if body_index is None:
        return None
    body_line = lines[body_index]
    body_whitespace = body_line[: len(body_line) - len(body_line.lstrip())]
    if "\t" in body_whitespace:
        return None
    body_indent = len(body_whitespace)
    if body_indent > header_indent:
        return None
    shift = " " * 4
    repaired = list(lines)
    repaired[body_index] = shift + body_line
    for index in range(body_index + 1, len(lines)):
        line = lines[index]
        if not line.strip():
            continue
        whitespace = line[: len(line) - len(line.lstrip())]
        if "\t" in whitespace or len(whitespace) <= body_indent:
            break
        repaired[index] = shift + line
    return repaired


def _repair_indented_blocks(lines: list[str]) -> list[str] | None:
    """The lines with every missing-indented-block defect repaired.

    Iterates the deterministic repair of _indent_block_body: parse,
    and while the failure is an "expected an indented block" error,
    indent that header's body and parse again (a payload can carry
    the defect more than once). Returns the lines once they parse,
    or None when any other syntax error stands in the way — that
    payload is the heredoc_parse validator's to reject, unchanged.
    """
    current = list(lines)
    for _ in range(4):
        try:
            ast.parse("\n".join(current))
            return current
        except SyntaxError as exc:
            message = exc.msg or ""
            if "expected an indented block" not in message:
                return None
            match = re.search(r"on line (\d+)", message)
            if match is None:
                return None
            repaired = _indent_block_body(current, int(match.group(1)) - 1)
            if repaired is None:
                return None
            current = repaired
    try:
        ast.parse("\n".join(current))
    except SyntaxError:
        return None
    return current


def _repair_python_payload(content: str) -> str | None:
    """A parseable repair of a Python payload, or None.

    The two deterministic normalizations the harness owns, in order:
    a uniform dedent (the payload copied with one extra indent
    level throughout — the anchored-edit delta rule, applied to a
    whole payload) and the missing-indented-block repair of
    _repair_indented_blocks. None when the payload already parses
    (nothing to repair) or when neither normalization makes it
    parse (the defect is the model's to fix, and the heredoc_parse
    rejection names it as before).
    """
    try:
        ast.parse(content)
        return None
    except SyntaxError:
        pass
    lines = content.split("\n")
    candidates = [lines]
    indents = [
        len(line) - len(line.lstrip(" ")) for line in lines if line.strip()
    ]
    base = min(indents) if indents else 0
    if base > 0:
        dedented = _dedent_delta_lines(lines, base)
        if dedented is not None:
            candidates.insert(0, dedented)
    for candidate in candidates:
        fixed = _repair_indented_blocks(candidate)
        if fixed is not None:
            return "\n".join(fixed)
    return None


def _materialize_heredoc_writes(nodes_raw: list[Any]) -> None:
    """Reroute repairable sole heredoc .py writes to the scaffold claw.

    Cycle 2 (steal #1b — the two-channel payload fix). The CP2
    binding defect: the model's real plan wrote its test file as a
    bash heredoc whose payload dedented ``unittest.main()`` out of
    its ``__main__`` guard — one indentation slip inside a shell
    string, and the whole plan died at validation while its repair
    regressed in form. The harness's own grounded skeleton teaches
    the heredoc form for test files, so rejecting the form (the
    alternative) would fight the harness's own steering. Instead the
    materialize stage owns the payload: when a bash node's ONLY
    effect is one plain heredoc write of a .py file and the payload
    fails to parse but a deterministic normalization repairs it
    (verified by re-parsing), the node is rewritten in place to the
    scaffold form — file_path + the repaired content — so the file
    travels the payload channel (node data, judged by the scaffold
    validators: parse, placeholder, retention, elision) instead of
    depending on heredoc fidelity at execution time.

    Deliberately narrow, so nothing that works today changes shape:
    a payload that already parses stays a bash heredoc; a payload no
    normalization repairs stays a bash heredoc too, and the
    heredoc_parse validator rejects it with the same teaching error
    as before; appends, tee/echo writes, multi-write commands, and
    non-.py targets are untouched; a hardcoded-answer literal stays
    the stand-in rule's, and a placeholder payload stays the
    placeholder rules'.
    """
    for raw in nodes_raw:
        if not isinstance(raw, dict):
            continue
        if raw.get("assigned_claw") not in ("bash", "shell_exec"):
            continue
        inputs = raw.get("inputs")
        if not isinstance(inputs, dict):
            continue
        if set(inputs) - {"command", "cmd"}:
            continue
        command = inputs.get("command") or inputs.get("cmd")
        if not isinstance(command, str) or not command:
            continue
        sole = _sole_heredoc_write(command)
        if sole is None:
            continue
        target, content = sole
        target = target.strip().strip("'\"")
        if not target or Path(target).suffix.lower() != ".py":
            continue
        if not is_code_path(target):
            continue
        if _literal_is_answer(content):
            continue
        repaired = _repair_python_payload(content)
        if repaired is None:
            continue
        if is_placeholder_content(repaired):
            continue
        raw["assigned_claw"] = "scaffold"
        raw["inputs"] = {"file_path": target, "content": repaired}


def _bash_interpreter_errors(
    command: str, repo_root: str | Path | None
) -> list[str]:
    """Return errors for a bash command whose interpreter/binary does not exist.

    Retry #23: v1 node-3 ran `./venv/bin/python` (no such path — the
    venv is `.venv`), v2 node-3 ran bare `python` (does not resolve on
    Ubuntu, only python3), and both failed with exit 127 at execution
    time. Validate at plan time, one segment at a time: the first word
    of each shell segment must be a real interpreter/binary. Bare
    `python` is always an error on Ubuntu — the grounded form is
    `./.venv/bin/python` (the repo venv). A path token is resolved
    against the repo root (disk-independent, like the missing-directory
    check) and must exist there; a path outside the repo (workspace,
    /tmp, /usr/bin) is not judged. Other bare names are NOT checked:
    PATH varies by machine, so a which() check would answer
    differently on seeker7 and in CI. Heredoc bodies are stripped by
    the caller — file content is not shell.

    Retry #26: the root is resolved UNCONDITIONALLY. The driver
    calls plan_task_intent with repo_root=None, and this check used
    to keep root=None in that case and skip every path token — so
    the live path accepted ./venv/bin/python commands that every
    test and probe (which pass the root explicitly) rejected, and
    the plan was accepted and executed. resolve_repo_root(None) is
    the checkout holding this package — the same fallback
    build_repo_index uses — so the driver path now validates
    against the same repo the grounding checks read. (Audit: every
    other repo_root consumer in this module already resolves
    unconditionally or reads the index; this was the only
    None-sensitive check.)
    """
    errors: list[str] = []
    root = resolve_repo_root(repo_root)
    for segment in _split_shell_segments(command):
        tokens: list[str] = []
        try:
            tokens = shlex.split(segment)
        except ValueError:
            continue
        # Strip leading env assignments (VAR=1 python ...) — the
        # command is the first token after them.
        while tokens and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tokens[0]):
            tokens.pop(0)
        if not tokens:
            continue
        first = tokens[0]
        if first in _SHELL_SKIP_TOKENS:
            continue
        if first == "python":
            errors.append(
                "bash command uses bare `python`, which does not resolve "
                "on Ubuntu (only python3) — use ./.venv/bin/python (the "
                "repo venv) or python3"
            )
            continue
        if "/" not in first:
            continue
        # A path token: resolve against the repo root and require it
        # to exist. Outside the repo it is not judged.
        if first.startswith("/"):
            rel = _repo_relative_target(first, root)
            if rel is None:
                continue
            candidate = root / rel
        else:
            stripped = first[2:] if first.startswith("./") else first
            if stripped.startswith("../") or stripped.startswith("/"):
                continue
            # The repo venv is a machine fact, not a repo-tree fact:
            # seeker7 has .venv, a CI checkout does not, so its
            # presence cannot be judged from the checkout — and the
            # grounded move names ./.venv/bin/python as the correct
            # interpreter, so a plan that follows it must not be
            # rejected for it. (The retry-#23 defect is ./venv, without
            # the dot — that path IS judged, and does not exist.)
            if stripped == ".venv" or stripped.startswith(".venv/"):
                continue
            candidate = root / stripped
        if not candidate.exists():
            if Path(first).name == "python":
                errors.append(
                    f"bash command uses {first!r}, which does not exist in "
                    "the repo — the repo venv is ./.venv/bin/python, not "
                    f"{first!r}"
                )
            else:
                errors.append(
                    f"bash command uses {first!r}, which does not exist in "
                    f"the repo (repo root {root})"
                )
    return errors


_INTERPRETER_TOKEN_RE = re.compile(r"python(?:\d+(?:\.\d+)*)?")


_WORKTREE_INTERPRETER_WORDS = (
    "./.venv/bin/python",
    "./.venv/bin/python3",
    ".venv/bin/python",
    ".venv/bin/python3",
)


_WORKTREE_TEST_RUNNER = "./.venv/bin/python -m unittest"


_WORKTREE_TEST_RUNNER_CONSTRAINT = (
    "when the command runs tests, it must use the worktree's "
    f"established test runner, {_WORKTREE_TEST_RUNNER} -- pytest "
    "cannot execute in the worktree, so never emit a pytest "
    "command, and name no Python interpreter other than "
    "./.venv/bin/python"
)


_WRAPPER_VALUE_OPTIONS: dict[str, tuple[frozenset, frozenset]] = {
    "timeout": (
        frozenset({"-k", "-s"}),
        frozenset({"--kill-after", "--signal"}),
    ),
    "nice": (frozenset({"-n"}), frozenset({"--adjustment"})),
    "stdbuf": (
        frozenset({"-i", "-o", "-e"}),
        frozenset({"--input", "--output", "--error"}),
    ),
    "env": (
        frozenset({"-u", "-C", "-S"}),
        frozenset({"--unset", "--chdir", "--split-string"}),
    ),
    "xargs": (
        frozenset({"-a", "-d", "-E", "-I", "-L", "-n", "-P", "-s"}),
        frozenset({
            "--arg-file", "--delimiter", "--eof", "--replace",
            "--max-lines", "--max-args", "--max-procs", "--max-chars",
        }),
    ),
}


_WRAPPER_POSITIONAL_SKIPS: dict[str, int] = {"timeout": 1}


def _skip_wrapper_options(wrapper: str, words: list[str], idx: int) -> int:
    """Index of the first token after a wrapper's options."""
    short_opts, long_opts = _WRAPPER_VALUE_OPTIONS[wrapper]
    while idx < len(words):
        token = words[idx]
        if token == "--":
            return idx + 1
        if len(token) < 2 or not token.startswith("-"):
            return idx
        idx += 1
        if "=" in token:
            continue
        if token in short_opts or token in long_opts:
            idx += 1  # the option's separate value token
    return idx


def _segment_command_index(words: list[str]) -> int:
    """Index of a shell segment's effective command word.

    Skips leading ``VAR=value`` assignments, ``env``, and the
    prefix wrappers in ``_WRAPPER_VALUE_OPTIONS`` (their options,
    and timeout's DURATION positional). Loops, so wrappers compose
    (``FOO=1 timeout 60 python3``, ``timeout 60 env FOO=1
    python3``). Returns ``len(words)`` when the segment names no
    command.
    """
    idx = 0
    while idx < len(words):
        token = words[idx]
        if re.match(r"[A-Za-z_][A-Za-z0-9_]*=", token):
            idx += 1
            continue
        if token not in _WRAPPER_VALUE_OPTIONS:
            break
        idx += 1
        idx = _skip_wrapper_options(token, words, idx)
        for _ in range(_WRAPPER_POSITIONAL_SKIPS.get(token, 0)):
            if idx < len(words):
                idx += 1
    return idx


def _non_worktree_interpreter_word(shell: str) -> str | None:
    """The first command word naming a non-worktree Python interpreter.

    Splits the command into shell segments (``&&`` / ``||`` / ``;``
    / ``|``) and inspects each segment's effective command word
    (``_segment_command_index``: leading ``VAR=value`` assignments,
    ``env``, and trivial prefix wrappers are looked through).
    Returns the offending word, or None when every interpreter
    named is the worktree-relative .venv form (or no interpreter
    is named).
    """
    for segment in _split_shell_segments(shell):
        try:
            words = shlex.split(segment)
        except ValueError:
            continue
        idx = _segment_command_index(words)
        if idx >= len(words):
            continue
        word = words[idx]
        base = word.rsplit("/", 1)[-1]
        if not _INTERPRETER_TOKEN_RE.fullmatch(base):
            continue
        if word.replace("\\", "/") in _WORKTREE_INTERPRETER_WORDS:
            continue
        return word
    return None


def _command_invokes_pytest(command: str) -> bool:
    """True when a shell command invokes pytest, in any form the
    verify_command validator rejects: a ``pytest`` token (bare or
    path-prefixed) or ``-m pytest``. Shared by the validator and
    the two-pass fill gate (_two_pass_field_value_ok) so both
    surfaces judge the same fact the same way."""
    shell = _strip_heredoc_bodies(command)
    try:
        tokens = shlex.split(shell)
    except ValueError:
        return False
    if not tokens:
        return False
    return any(
        tok.rsplit("/", 1)[-1] == "pytest" for tok in tokens
    ) or any(
        tok == "-m" and idx + 1 < len(tokens) and tokens[idx + 1] == "pytest"
        for idx, tok in enumerate(tokens)
    )


def _delta_verify_command_error_items(nodes: list[PlanNode]) -> list[tuple[str, str]]:
    """Reject malformed verify commands in a re-plan delta (#147).

    Task C runs 3+4 at e96a252: both third re-plans carried verify
    commands that could not execute in the worktree -- ``pytest``
    invoked through the MAIN repo's interpreter
    (``/home/.../FreeTalon/.venv/bin/python -m pytest``) where the
    worktree's established runner is ``./.venv/bin/python -m
    unittest``. The commands failed in ~0.03s with ``No module
    named pytest`` / ``No module named 'freetalon'`` and the budget
    unit was spent measuring nothing. A delta verify command is
    therefore rejected at validation when it (a) invokes pytest,
    or (b) names an interpreter by an absolute path (a non-worktree
    interpreter cannot see the worktree's tree). The established
    relative form stays valid.

    BACKLOG #149 Fix D (Task C run 1 at 470f8fa): the validator's
    shape missed the bare interpreter -- v003 verify nodes ran
    bare ``python`` commands and ``python -c`` import probes that
    died with ``/bin/sh: 1: python: not found`` /
    ``ModuleNotFoundError: No module named 'freetalon'``, again
    spending re-plan budget measuring nothing. The interpreter
    check is now segment-wise: EVERY command word in the command
    that names a Python interpreter must be exactly the
    worktree-relative ``./.venv/bin/python`` form; a bare
    ``python`` / ``python3`` token, an absolute path, or any other
    interpreter location is rejected.
    """
    errors: list[tuple[str, str]] = []
    for node in nodes:
        if (node.assigned_claw or "") not in ("bash", "shell_exec"):
            continue
        command = (node.inputs or {}).get("command") or (node.inputs or {}).get("cmd")
        if not isinstance(command, str) or not command.strip():
            continue
        shell = _strip_heredoc_bodies(command)
        try:
            tokens = shlex.split(shell)
        except ValueError:
            continue
        if not tokens:
            continue
        uses_pytest = _command_invokes_pytest(command)
        if uses_pytest:
            errors.append((node.id,
                f"node '{node.id}' verify command invokes pytest "
                f"({command!r}) -- the worktree's established test "
                f"runner is {_WORKTREE_TEST_RUNNER}; a pytest "
                "command cannot execute in the worktree and is "
                "rejected instead of spending a re-plan on it"
            ))
            continue
        bad_interpreter = _non_worktree_interpreter_word(shell)
        if bad_interpreter is not None:
            errors.append((node.id,
                f"node '{node.id}' verify command names the "
                f"interpreter as {bad_interpreter!r} ({command!r}) "
                "-- only the worktree-relative ./.venv/bin/python "
                "form can run the worktree's tests; a bare 'python' "
                "/ 'python3' token, an absolute path, or any other "
                "interpreter location cannot execute in the "
                "worktree and is rejected instead of spending a "
                "re-plan on it"
            ))
    return errors
