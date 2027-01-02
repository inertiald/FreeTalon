"""Second-pass node payload filling, chunked prose filling, and execute_direct_repair_obligation."""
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
    deterministic_declared_file_content,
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


_CONTENT_FILL_SYSTEM_PROMPT = (
    "You fill ONE write node of an already-accepted plan skeleton. "
    "The skeleton is fixed: do not propose other nodes, do not "
    "restate the plan, and do not explain. Return ONLY a JSON "
    "object carrying this node's payload, in the exact form the "
    "prompt names."
)


_CONTENT_FILL_MAX_ATTEMPTS = 3


_FILL_ANCHOR_CAP = 2000


_FILL_EDITS_MAX_ITEMS = 64


def _fill_payload_schema() -> dict[str, Any]:
    """The content-fill payload as a JSON Schema for Ollama's ``format``.

    One shallow object covering every form _fill_payload_shape
    accepts — whole-file ``content``, an ``edits`` list, an
    anchored edit (``anchor``/``position``/``content``), and the
    chunked prose form's ``done`` flag. No key is required here:
    which form a payload must take depends on the node's intent,
    and _fill_payload_shape remains the judge of that, exactly
    as before. What the grammar adds (#184 sweep P4, replacing
    the bare "json" directive this call carried through build
    #14) is decode-time bounds on the fields whose own contracts
    are bounded: the anchor's length, the position enum, and the
    edits list's size. The payload-carrying strings (``content``,
    ``search``, ``replace``) deliberately carry NO maxLength —
    a whole file has no field-length contract; the num_predict
    fuse and the truncation-repair budgets are their bound, and
    a grammar cap here would forbid legitimate files.
    """
    return {
        "type": "object",
        "properties": {
            "content": {"type": "string"},
            "edits": {
                "type": "array",
                "maxItems": _FILL_EDITS_MAX_ITEMS,
                "items": {
                    "type": "object",
                    "properties": {
                        "search": {"type": "string"},
                        "replace": {"type": "string"},
                    },
                    "required": ["search", "replace"],
                },
            },
            "anchor": {"type": "string", "maxLength": _FILL_ANCHOR_CAP},
            "position": {"type": "string", "enum": list(_EDIT_POSITIONS)},
            "done": {"type": "boolean"},
        },
    }


def _content_fill_settings(
    settings: LLMSettings | None,
) -> LLMSettings:
    """Effective settings for a fill call (planner window/fuse).

    Same derivation as _call_llm_with_repair (a caller-set num_ctx /
    num_predict is respected), except the format directive: the plan
    envelope schema constrains the SKELETON phase only — a fill
    response is one node's payload object, not a plan envelope, so
    the envelope schema is dropped here and replaced with the
    fill payload schema (_fill_payload_schema, #184 sweep P4),
    stated explicitly as mode "schema": the payload IS parsed as
    a JSON object downstream, and since P4 its bounded fields are
    grammar-bounded at decode time instead of merely shape-judged
    after the fact.
    """
    if settings is None:
        effective = LLMSettings.from_env()
    else:
        effective = settings
    if effective.num_ctx is None:
        effective = dataclass_replace(effective, num_ctx=_PLANNER_NUM_CTX)
    if effective.num_predict is None:
        effective = dataclass_replace(
            effective, num_predict=_PLANNER_NUM_PREDICT
        )
    effective = dataclass_replace(
        effective,
        format_schema=_fill_payload_schema(),
        format_mode="schema",
    )
    return effective


def _node_clause_obligations(
    node: PlanNode, clauses: list[dict[str, Any]] | None
) -> str:
    """The node's own clause obligations, with clause text."""
    if not clauses:
        return ""
    implements, verifies, _error = node_clause_declaration(node)
    wanted = {"implements": implements, "verifies": verifies}
    if not wanted["implements"] and not wanted["verifies"]:
        return ""
    by_id = {str(clause.get("id")): clause for clause in clauses}
    lines = ["This node's clause obligations (from the frozen contract):"]
    for kind in ("implements", "verifies"):
        for clause_id in wanted[kind]:
            clause = by_id.get(clause_id) or {}
            text = clause.get("text") or clause.get("heading") or ""
            lines.append(f"  {kind} {clause_id}: {text}".rstrip())
    return "\n".join(lines)


_DISPATCH_ROUTE_RE = re.compile(
    r"\b(GET|POST|PUT|DELETE|PATCH|HEAD|OPTIONS)\s+`?(/[A-Za-z0-9_.\-/<>]+)"
)


_DISPATCH_PATH_RE = re.compile(
    r"(?<![\w.\-/])(/[A-Za-z][A-Za-z0-9_.\-]*(?:/[A-Za-z0-9_.\-<>]+)*)"
)


def _dispatch_route_table(
    clauses: Collection[dict[str, Any]] | None,
) -> tuple[dict[str, list[str]], list[str]]:
    """(per-path serving methods, known paths) from clause text.

    Only method_surface clauses contribute — the same clauses
    _clauses_require_method_surface gates on. A path is known
    when the clause text names it; its serving methods are the
    ones the text pairs with it in `METHOD /path` form (the
    contract tables' own shape). Paths are normalized the way
    the probes normalize them (no trailing slash, root kept).
    """
    routes: dict[str, set[str]] = {}
    known: set[str] = set()
    for clause in clauses or []:
        if not isinstance(clause, dict) or not clause.get("method_surface"):
            continue
        text = "\n".join(
            str(clause.get(key) or "") for key in ("heading", "text")
        )
        for method, raw_path in _DISPATCH_ROUTE_RE.findall(text):
            path = raw_path.rstrip("/") or "/"
            routes.setdefault(path, set()).add(method)
            known.add(path)
        for raw_path in _DISPATCH_PATH_RE.findall(text):
            path = raw_path.rstrip("/") or "/"
            if path != "/":
                known.add(path)
    return (
        {path: sorted(methods) for path, methods in sorted(routes.items())},
        sorted(known),
    )


def _fill_dispatch_contract_block(
    clauses: Collection[dict[str, Any]] | None,
) -> str:
    """The normative dispatch contract for a method_surface fill.

    Empty when no clause is method_surface-flagged (byte-identical
    prompts for every other fill). Otherwise the block names the
    known paths, the closed method set, and ONE canonical shape —
    every do_* delegating to a single _handle_request helper that
    discriminates on the path (known path + wrong method -> 405,
    unknown path -> 404). The helper is named _handle_* because
    the dispatch probes resolve delegation only through do_* /
    _handle_* methods: a fill in this shape passes
    handler_surface_gaps, cross_method_dispatch_gaps, and
    blanket_405_dispatch_gaps by construction, and a mechanical
    probe will judge the dispatch at this fill's gate.
    """
    if not _clauses_require_method_surface(clauses):
        return ""
    routes, known = _dispatch_route_table(clauses)
    lines = [
        "DISPATCH CONTRACT — this file is judged by a mechanical "
        "dispatch probe at this fill's gate (BACKLOG #139). The "
        "probe is a hard gate, not advice: a fill whose dispatch "
        "does not discriminate on the path is REJECTED. Follow "
        "this contract from this attempt:",
        f"Closed method set: {', '.join(_CLOSED_METHODS)}. Define "
        "an explicit handler for EVERY method in the set ("
        + ", ".join(f"do_{method}" for method in _CLOSED_METHODS)
        + ") — a method with no handler falls through to the "
        "standard library's default 501, which the contract "
        "forbids.",
    ]
    if known:
        lines.append(
            "Known paths (from the contract text — these, and only "
            "these, may answer 405): " + ", ".join(known) + "."
        )
    else:
        lines.append(
            "Known paths: every path the route table in the "
            "contract text / spec above serves — those, and only "
            "those, may answer 405."
        )
    if routes:
        lines.append("Dispatch table (path -> methods that serve it):")
        for path, methods in routes.items():
            lines.append(f"  {path}: {', '.join(methods)}")
        served_pairs = ", ".join(
            f'({method!r}, {path!r})'
            for path, methods in routes.items()
            for method in methods
        )
        known_tuple = "(" + ", ".join(f"{path!r}" for path in known) + ",)"
        shape = (
            "Canonical shape — ONE delegating helper; every do_* "
            "calls it, and route bodies live inside it, "
            "discriminated by (method, path) equality:\n"
            f"  KNOWN_PATHS = {known_tuple}\n"
            f"  SERVED = {{{served_pairs}}}\n"
            "  def _handle_request(self, method):\n"
            "      if self.path not in KNOWN_PATHS:\n"
            "          self._send(404, {}); return\n"
            "      if (method, self.path) not in SERVED:\n"
            "          self._send(405, {}); return\n"
            "      # route bodies here, one branch per SERVED pair,\n"
            "      # each comparing self.path to its literal path\n"
            "  def do_GET(self): self._handle_request(\"GET\")\n"
            "  ... and do_POST / do_PUT / do_DELETE / do_PATCH / "
            "do_HEAD / do_OPTIONS likewise, each delegating to "
            "_handle_request with its own method name."
        )
        lines.append(shape)
    else:
        lines.append(
            "Canonical shape — ONE delegating helper: every do_* "
            "(and every extra-method handler) delegates to a single "
            "_handle_request(self, method) helper that FIRST "
            "checks the path: a path the route table serves, with "
            "a method that does not serve it, answers 405; a path "
            "the route table does not serve answers 404, whatever "
            "the method; route bodies run only for a (method, "
            "path) pair the table serves, each branch comparing "
            "self.path to its literal path. Never answer 405 "
            "without checking the path first (a blanket 405 is "
            "rejected), and never let a known path fall through "
            "to 404 under the wrong method (a cross-method gap "
            "is rejected)."
        )
    lines.append(
        "For a parameterized known path (e.g. /pairing/<code>), "
        "discriminate on its literal prefix with startswith — the "
        "405 decision is by path shape, before any store lookup."
    )
    return "\n".join(lines) + "\n"


CREATE_FORM_ERROR_STEERING = (
    "fill form error (QUEUE W W3-S5) \u2014 this node's declared "
    "intent is 'create' and its target does not exist yet, so a "
    "scoped 'edits' payload is the wrong FORM, not a wrong answer: "
)


def _is_edits_on_nonexistent_error(error: str) -> bool:
    """True for the scoped-edits-on-nonexistent rejection text."""
    return (
        "has scoped edits for" in error
        and "which does not exist" in error
        and "scoped edits change an existing file" in error
    )


def _is_create_edits_on_nonexistent_errors(
    errors: list[str], intent: str | None
) -> bool:
    """Sole-error form-error predicate (QUEUE W W3-S5).

    Only a candidate rejected SOLELY with the
    edits-on-nonexistent error, for a node whose declared intent
    is 'create', is the form error the diagnosis names. Any other
    intent, or any additional error alongside it, is judged
    exactly as before.
    """
    return (
        intent == "create"
        and len(errors) == 1
        and _is_edits_on_nonexistent_error(errors[0])
    )


def _create_form_error(error: str) -> str:
    """Wrap the edits-on-nonexistent rejection as a form error.

    The original rejection text is preserved verbatim (it already
    names the scaffold-'content' fix); the dedicated steering
    block leads it and restates the required form explicitly.
    """
    if CREATE_FORM_ERROR_STEERING in error:
        return error
    return (
        CREATE_FORM_ERROR_STEERING
        + error
        + " FORM FIX: answer with the scaffold form: "
        + '{"content": "<the complete file content>"}'
        + " -- with no 'edits' key at all. Do not repeat the "
        "scoped-edits payload."
    )


def _filled_candidate_errors(
    candidate: dict[str, Any],
    prior_dicts: list[dict[str, Any]],
    repo_root: str | Path | None,
    goal_text: str | None,
    plan_written: Collection[str] | None = None,
    clauses: Collection[dict[str, Any]] | None = None,
    intent: str | None = None,
) -> list[str]:
    """Per-node validators over one filled candidate node.

    The candidate (with every earlier filled node, so an edit
    against a file an earlier node creates materializes against
    that content) passes through the ordinary materialization seam
    — scoped/anchored edit application plus the build #3 edit
    grounding check — and then the per-node content validators
    (scaffold preservation, duplicate_code grounding, parse,
    placeholder, elision, stub-only, ...; _CONTENT_FILL_CODES).
    A whole-file/create payload for an existing Python file also
    faces the edit grounding check against the file's prior text:
    a rewrite may not introduce references the file cannot resolve
    any more than an edit may. Campaign build #22: the candidate's
    materialized text additionally faces cross-file import
    grounding (see _fill_import_grounding_errors) — a create has
    no prior text, so the same-file check never ran on it, and its
    imports were never judged against the tree at all. Returns
    error strings; empty = the payload is valid.
    """
    import copy as _copy

    # QUEUE W W3-S5: the node's declared intent -- the caller's
    # explicit ``intent`` wins; otherwise the candidate's own
    # declared content_intent (the fill loop pops it from the
    # candidate it builds, so its call sites pass it explicitly).
    effective_intent = intent
    if effective_intent is None:
        raw_intent = (candidate.get("inputs") or {}).get("content_intent")
        if isinstance(raw_intent, str) and raw_intent.strip():
            effective_intent = raw_intent.strip()
    dicts = [_copy.deepcopy(item) for item in prior_dicts]
    candidate_copy = _copy.deepcopy(candidate)
    dicts.append(candidate_copy)
    try:
        _materialize_plan_edits(dicts, repo_root)
    except LLMResponseError as exc:
        message = str(exc)
        if _is_create_edits_on_nonexistent_errors(
            [message], effective_intent
        ):
            return [_create_form_error(message)]
        return [message]
    try:
        node = PlanNode.model_validate(candidate_copy)
    except ValidationError as exc:
        return [f"filled node failed schema validation: {exc}"]
    records, _cheap = _collect_plan_error_records(
        [node],
        repo_root,
        goal_text,
        None,
        plan_context="enrichment",
        extra_written=plan_written,
    )
    errors = [
        record.message
        for record in records
        if record.code in _CONTENT_FILL_CODES
    ]
    inputs = candidate_copy.get("inputs") or {}
    content = inputs.get("content")
    target = _node_write_target(node)
    if (
        isinstance(content, str)
        and target is not None
        and target.endswith(".py")
        and inputs.get("_materialized_from")
        not in ("anchored_edit", "scoped_edits")
    ):
        prior_source: str | None = None
        for prior in prior_dicts:
            prior_inputs = prior.get("inputs") or {}
            if _node_write_target(
                PlanNode.model_validate(prior)
            ) == target and isinstance(prior_inputs.get("content"), str):
                prior_source = prior_inputs["content"]
        if prior_source is None:
            try:
                prior_source = _resolve_plan_target(
                    target, resolve_repo_root(repo_root)
                ).read_text(encoding="utf-8")
            except OSError:
                prior_source = None
        if prior_source is not None:
            violations = edit_grounding_violations(prior_source, content)
            if violations:
                errors.append(
                    "the filled content introduces ungrounded "
                    "references: "
                    + "; ".join(violations)
                    + " — reference only attributes the class assigns "
                    "and names the module defines or imports."
                )
    if target is not None and target.endswith(".py"):
        materialized_inputs = dicts[-1].get("inputs") or {}
        materialized_content = materialized_inputs.get("content")
        if isinstance(materialized_content, str):
            errors.extend(
                _fill_import_grounding_errors(
                    materialized_content,
                    target,
                    dicts,
                    prior_dicts,
                    repo_root,
                    plan_written,
                )
            )
            errors.extend(
                _fill_method_surface_errors(
                    materialized_content,
                    target,
                    prior_dicts,
                    repo_root,
                    clauses,
                )
            )
            # BACKLOG #124A: generated-test safety probe at the
            # same fill seam -- a test file that deadlocks on
            # shutdown()-without-serve_forever or hangs on a
            # no-timeout urlopen is declined here, not at the
            # verification node's 120s timeout.
            if "test" in Path(target).name:
                for problem in generated_test_safety_gaps(materialized_content):
                    errors.append(
                        f"the filled content in {target} has a "
                        f"generated-test safety defect: {problem}"
                    )
    return errors


def _fill_method_surface_errors(
    content: str,
    target: str,
    prior_dicts: list[dict[str, Any]],
    repo_root: str | Path | None,
    clauses: Collection[dict[str, Any]] | None,
) -> list[str]:
    """Method-surface completeness for one filled candidate (#26).

    The fill-level half of the deterministic method-surface gate,
    mirroring build #22's import grounding at the same seam: when
    a supplied clause is method_surface-flagged, a filled handler
    class that leaves part of the closed extra-method set
    undefined is declined here — the fill's repair round re-asks
    with the missing handlers named — instead of shipping a
    server whose DELETE falls through to the stdlib 501.

    The standing-gap conservatism is grounding's own: a gap that
    already stands in the target's prior text (on disk, or in an
    earlier fill of this same plan) at the same size for the same
    class is not this fill's sin; a created file has no prior
    text and is always judged; introducing a gap, or widening a
    standing one, is declined.
    """
    if not _clauses_require_method_surface(clauses):
        return []
    gaps = handler_surface_gaps(content)
    if (
        not gaps
        and not cross_method_dispatch_gaps(content)
        and not blanket_405_dispatch_gaps(content)
        and not handler_construction_gaps(content)
    ):
        return []
    prior_source: str | None = None
    for prior in prior_dicts:
        prior_inputs = prior.get("inputs") or {}
        try:
            prior_target = _node_write_target(
                PlanNode.model_validate(prior)
            )
        except Exception:  # noqa: BLE001 — an unjudgeable prior is no prior
            continue
        if prior_target == target and isinstance(
            prior_inputs.get("content"), str
        ):
            prior_source = prior_inputs["content"]
    if prior_source is None:
        try:
            prior_source = _resolve_plan_target(
                target, resolve_repo_root(repo_root)
            ).read_text(encoding="utf-8")
        except OSError:
            prior_source = None
    prior_gaps = (
        dict(handler_surface_gaps(prior_source)) if prior_source else {}
    )
    errors: list[str] = []
    for class_name, missing in gaps:
        standing = prior_gaps.get(class_name)
        if standing is not None and set(missing) <= set(standing):
            continue
        errors.append(
            "the filled content leaves the method surface "
            f"incomplete: handler class {class_name} in {target} "
            f"does not define {', '.join(missing)}, which the "
            "contract's 405 clause requires — an unsupported "
            "method must be answered 405, not the standard "
            "library's default 501. Define the missing handlers "
            "or dispatch every method explicitly "
            "(handle_one_request / __getattr__)."
        )
    # BACKLOG #135: fill-level halves of the dispatch gates.
    for class_name, method_name, missing in cross_method_dispatch_gaps(content):
        errors.append(
            "the filled content has a cross-method dispatch gap: "
            f"handler class {class_name} in {target} dispatch "
            f"{method_name} does not answer 405 for known paths "
            f"served by other methods ({', '.join(missing)}) — a "
            "known path with the wrong method must be answered "
            "405, not 404, and an unknown route must be answered "
            "404, not 405. Add explicit path-discriminating 405 "
            "branches."
        )
    for class_name, method_name, known in blanket_405_dispatch_gaps(content):
        errors.append(
            "the filled content has a blanket-405 dispatch: "
            f"handler class {class_name} in {target} dispatch "
            f"{method_name} answers 405 for every route, including "
            f"unknown ones — 405 belongs only to known paths "
            f"({', '.join(known)}); unknown routes must be "
            "answered 404. Discriminate on the path."
        )
    # BACKLOG #116: the fill-level half of the construction gate.
    for class_name, problems in handler_construction_gaps(content):
        errors.append(
            "the filled content binds the handler store through "
            f"a broken construction pattern: handler class "
            f"{class_name} in {target} — {'; '.join(problems)}. "
            "Use the canonical pattern: no custom __init__, "
            "handler methods read self.server.store, and "
            "make_server assigns server.store = store."
        )
    return errors


def _fill_import_grounding_errors(
    content: str,
    target: str,
    dicts: list[dict[str, Any]],
    prior_dicts: list[dict[str, Any]],
    repo_root: str | Path | None,
    plan_written: Collection[str] | None,
) -> list[str]:
    """Cross-file import grounding for one filled candidate (build #22).

    The candidate's materialized text is judged against the tree
    as the plan leaves it: a from-import naming a project module
    whose text is known — on disk, overlaid with this plan's own
    fills (``dicts`` is the materialized prior+candidate list) —
    must name only names that module defines. The held-out
    screening measured why: both task-B candidate runs at build
    #21 opened with a created test module importing ``NotesStore``
    from a store defining ``NoteStore``; no validator resolved the
    import, so it detonated at execution and the verdict counted
    it against the implementation. A create has no prior text, so
    the build #3/#15 same-file grounding never ran on it.

    Conservative exits, mirroring grounding.py's: a module whose
    text is not knowable (external package, missing file, a file
    a later node of this plan will write) is never judged; a name
    that is a submodule of the imported package resolves,
    including a planned one; and for a file WITH a prior text only
    imports the candidate INTRODUCES are judged — a standing bad
    import is not this fill's sin.
    """
    root = resolve_repo_root(repo_root)
    resolved_target = _resolve_plan_target(target, root)
    # Fleet gate 2026-12-02: the fill's grounding must judge imports
    # against the tree the fill actually writes to. When the target
    # resolves outside ``root`` (an exam worktree target while the
    # configured root is the node's profile repo), the target's own
    # tree is searched FIRST for the imported module — package-local
    # resolution in the tree under construction — and ``root`` only
    # as the standing fallback. A dotted module is always resolved
    # by its full dotted path; there is no basename fallback, so a
    # module the target's tree does not carry can never silently
    # ground on a same-stem file from a different package (the
    # profile repo's freetalon/pairing/store.py stood in for
    # freetalon.notes.store exactly that way).
    search_roots: list[Path] = [root]
    target_rel = _repo_relative_target(target, root)
    if target_rel is not None:
        # The tree the target NAMES: for an absolute target, its own
        # ancestor minus the repo-relative tail — derived from the
        # target path itself, not from the resolved path, because a
        # create target does not exist yet and its resolved form is
        # the transplanted one. For a relative target the resolved
        # path under ``root`` is the only tree there is.
        named = Path(target) if Path(target).is_absolute() else resolved_target
        implied = named
        for _part in target_rel.split("/"):
            implied = implied.parent
        if implied != root:
            search_roots.insert(0, implied)
    known_sources: dict[str, str] = {}
    for item in dicts:
        item_inputs = item.get("inputs") or {}
        item_target = item_inputs.get("file_path") or item_inputs.get("path")
        if not item_target:
            outputs = item_inputs.get("outputs")
            if isinstance(outputs, (list, tuple)) and outputs:
                item_target = outputs[0]
        item_content = item_inputs.get("content")
        if isinstance(item_target, str) and isinstance(item_content, str):
            known_sources[str(_resolve_plan_target(item_target, root))] = (
                item_content
            )
    planned_paths: set[str] = set()
    if plan_written:
        for written in plan_written:
            if isinstance(written, str):
                planned_paths.add(str(_resolve_plan_target(written, root)))
    disk_cache: dict[str, str | None] = {}

    def module_paths(dotted: str) -> list[Path]:
        parts = dotted.split(".")
        paths: list[Path] = []
        for search_root in search_roots:
            paths.append(search_root.joinpath(*parts).with_suffix(".py"))
            paths.append(search_root.joinpath(*parts, "__init__.py"))
        return paths

    def _known_by_rel_tail(dotted: str) -> str | None:
        """A plan-known source for ``dotted`` matched by full rel path.

        Plan fills key known_sources by their resolved target path,
        whose tree may differ from every search root (a fill spelled
        with a relative target, resolved under ``root``, for a module
        the target tree carries). The match is on the module's FULL
        repo-relative path (``freetalon/notes/store.py``), as a path
        tail — package-local by construction, never a basename match.
        """
        for rel in dotted_module_relpaths(dotted):
            for key, source in known_sources.items():
                if key == rel or key.endswith("/" + rel):
                    return source
        return None

    def resolve_module(dotted: str) -> str | None:
        for candidate_path in module_paths(dotted):
            key = str(candidate_path)
            if key in known_sources:
                return known_sources[key]
            if key not in disk_cache:
                try:
                    disk_cache[key] = candidate_path.read_text(
                        encoding="utf-8"
                    )
                except OSError:
                    disk_cache[key] = None
            if disk_cache[key] is not None:
                return disk_cache[key]
        return _known_by_rel_tail(dotted)

    def module_planned(dotted: str) -> bool:
        if any(
            str(candidate_path) in planned_paths
            for candidate_path in module_paths(dotted)
        ):
            return True
        return any(
            planned == rel or planned.endswith("/" + rel)
            for rel in dotted_module_relpaths(dotted)
            for planned in planned_paths
        )

    importer_package: tuple[str, ...] | None = None
    importer_module: str | None = None
    try:
        rel = resolved_target.relative_to(root)
    except ValueError:
        rel = None
    if rel is not None:
        importer_package = tuple(rel.parent.parts)
        if rel.name == "__init__.py":
            importer_module = ".".join(rel.parent.parts) or None
        else:
            importer_module = ".".join(
                (*rel.parent.parts, rel.stem)
            )
    findings = import_grounding_findings(
        content,
        importer_package=importer_package,
        importer_module=importer_module,
        resolve_module=resolve_module,
        module_planned=module_planned,
    )
    if not findings:
        return []
    prior_source: str | None = None
    for prior in prior_dicts:
        prior_inputs = prior.get("inputs") or {}
        if _node_write_target(
            PlanNode.model_validate(prior)
        ) == target and isinstance(prior_inputs.get("content"), str):
            prior_source = prior_inputs["content"]
    if prior_source is None:
        try:
            prior_source = resolved_target.read_text(encoding="utf-8")
        except OSError:
            prior_source = None
    if prior_source is not None:
        prior_pairs = {
            (dotted, name)
            for dotted, name, _message in import_grounding_findings(
                prior_source,
                importer_package=importer_package,
                importer_module=importer_module,
                resolve_module=resolve_module,
                module_planned=module_planned,
            )
        }
        findings = [
            finding
            for finding in findings
            if (finding[0], finding[1]) not in prior_pairs
        ]
    if not findings:
        return []
    return [
        "the filled content introduces ungrounded imports: "
        + "; ".join(message for _d, _n, message in findings)
        + " — import only names the module defines (or submodules "
        "that exist)."
    ]


def _json_type_name(value: Any) -> str:
    """The JSON type name of a parsed value, for defect sentences."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "a boolean"
    if isinstance(value, str):
        return "a string"
    if isinstance(value, list):
        return "an array"
    if isinstance(value, dict):
        return "an object"
    return "a number"


def _fill_payload_shape(
    payload: dict[str, Any], intent: str
) -> tuple[dict[str, Any], list[str]]:
    """Split one fill payload into (candidate input fields, defects).

    The shape half of fill validation: is the payload one of the
    envelopes the node's intent accepts? Returns the inputs the
    payload contributes when the shape is usable, else a single
    defect sentence naming — in plain words — what the payload
    actually was, for the schema-explicit repair block. Content
    validation (materialization, scaffold preservation, grounding,
    ...) judges the fields afterwards, exactly as before.
    """
    if intent in ("create", "whole_file"):
        if "content" not in payload:
            if not payload:
                return {}, [
                    "your previous payload was an empty JSON object "
                    '({}) — it carried no "content" at all'
                ]
            keys = ", ".join(sorted(str(key) for key in payload))
            return {}, [
                'your previous payload carried no "content" string '
                f"(keys present: {keys}) — the complete file "
                'content must ride in "content"'
            ]
        content = payload["content"]
        if not isinstance(content, str):
            return {}, [
                'your previous payload\'s "content" was '
                f"{_json_type_name(content)}, not a string"
            ]
        if not content:
            return {}, [
                'your previous payload\'s "content" was an empty '
                "string — it must carry the complete file content"
            ]
        return {"content": content}, []
    edits = payload.get("edits")
    if isinstance(edits, list) and edits:
        return {"edits": edits}, []
    anchor = payload.get("anchor")
    if isinstance(anchor, str) and anchor:
        snippet = payload.get("content")
        if isinstance(snippet, str):
            return {
                "anchor": anchor,
                "position": payload.get("position", "after"),
                "content": snippet,
            }, []
        if "content" not in payload:
            return {}, [
                'your previous payload carried an "anchor" but no '
                '"content" — an anchored edit must also carry the '
                'new code in "content"'
            ]
        return {}, [
            'your previous payload\'s "content" was '
            f"{_json_type_name(snippet)}, not a string — an "
            "anchored edit must carry the new code as a string "
            'in "content"'
        ]
    if not payload:
        return {}, [
            "your previous payload was an empty JSON object "
            '({}) — it carried neither an "edits" list nor '
            'an "anchor"'
        ]
    if "edits" in payload:
        if isinstance(edits, list):
            return {}, [
                'your previous payload carried an "edits" list, '
                "but it was empty — an empty list makes no change "
                "and is not a valid payload"
            ]
        return {}, [
            'your previous payload\'s "edits" was '
            f"{_json_type_name(edits)}, not a list of edits"
        ]
    if "anchor" in payload:
        if isinstance(anchor, str):
            return {}, [
                'your previous payload\'s "anchor" was an empty '
                "string — it must be a line copied exactly from "
                "the current file"
            ]
        return {}, [
            'your previous payload\'s "anchor" was '
            f"{_json_type_name(anchor)}, not a string"
        ]
    keys = ", ".join(sorted(str(key) for key in payload))
    return {}, [
        "your previous payload carried none of the required keys "
        f"(keys present: {keys}) — it had neither a non-empty "
        '"edits" list nor an "anchor" with "content"'
    ]


_FILL_TRUNCATION_BUDGETS = (12000, 4000)


def _fill_truncation_budget(level: int) -> int:
    """The content character budget for truncation repair ``level``."""
    idx = min(max(level, 1), len(_FILL_TRUNCATION_BUDGETS)) - 1
    return _FILL_TRUNCATION_BUDGETS[idx]


def _fill_shape_repair_block(
    intent: str, defects: list[str], *, truncation_level: int = 0
) -> str:
    """The schema-explicit repair block after a shape failure.

    Names the previous payload's defect, spells the exact required
    schema for the node's intent, and shows a minimal worked
    example of the envelope — the three things the pre-build-#8
    repair prompt (the bare validator sentence, repeated) never
    gave the model.

    BACKLOG #94: when the failure was a TRUNCATION (the payload
    was cut off at the generation limit and never finished, so
    it could not parse — a length failure, not a shape failure),
    ``truncation_level`` is >= 1 and the block additionally
    carries an escalating brevity budget. The pre-#94 block only
    restated the schema and demanded the whole file with no
    elisions, which steers a truncating model to produce the
    same over-long payload again — in the r2-02 postfix run the
    second and third DECISIONS.md attempts were byte-identical
    truncations and the fill-stall detector aborted the plan.
    """
    lines = [
        "Your previous payload for this node was REJECTED — it "
        "did not match the required payload shape:",
        *(f"  - {defect}" for defect in defects),
        "",
    ]
    if truncation_level:
        budget = _fill_truncation_budget(truncation_level)
        lines += [
            "Your previous payload was TRUNCATED: it hit the "
            "generation limit and stopped mid-JSON, so it never "
            "finished and could not be parsed. LENGTH is the "
            "defect, not shape. Return a COMPLETE payload whose "
            f'"content" is at most {budget} characters. Cut '
            "verbosity, commentary, and repetition to fit: for "
            "prose, one short entry per point actually raised, "
            "and no hypothetical questions the spec does not "
            "raise; for code, keep every required definition "
            "but drop non-essential comments and docstrings. A "
            "shorter complete file is a valid answer; a longer "
            "unfinished one is not.",
            "",
        ]
    if intent in ("create", "whole_file"):
        lines += [
            f"The required payload shape for this node "
            f"(content_intent: {intent}) is EXACTLY this JSON "
            "object — nothing else is a valid payload:",
            '  {"content": "<the complete file content>"}',
            '  Worked example: {"content": "VALUE = 1\\n"}',
            "",
            'An empty object ({}), a missing "content", and an '
            'empty "content" string are NOT valid answers: '
            '"content" must carry the whole file, every '
            "definition, no elisions, no placeholders."
            if not truncation_level
            else 'An empty object ({}), a missing "content", and an '
            'empty "content" string are NOT valid answers: '
            '"content" must carry the complete file — concise '
            "under the character budget above, with every "
            "required point/definition present, no placeholders.",
            "Return a corrected payload only.",
        ]
    else:
        lines += [
            "The required payload shape for this node "
            "(content_intent: edit) is EXACTLY ONE of these two "
            "JSON objects — nothing else is a valid payload:",
            '  1. Scoped edits: {"edits": [{"search": "<text '
            'copied exactly from the current file>", "replace": '
            '"<the new text>"}]}',
            '     Worked example: {"edits": [{"search": '
            '"import os\\n", "replace": "import os\\nimport '
            'sys\\n"}]}',
            '  2. Anchored edit: {"anchor": "<a line copied '
            'exactly from the current file>", "position": '
            '"after" or "before", "content": "<the new code>"}',
            '     Worked example: {"anchor": "import os", '
            '"position": "after", "content": "import sys"}',
            "",
            'An empty object ({}) and an empty "edits" list are '
            'NOT "no change" answers. The no-change spelling is '
            'a scoped edit whose "replace" is identical to its '
            '"search" over text that already satisfies this '
            "node — an edit set of only such declarations "
            "completes the node as no-change. Otherwise the "
            "payload must carry at least one real edit or one "
            "anchored insertion. Do NOT return the whole file.",
            "Return a corrected payload only.",
        ]
    return "\n".join(lines)


def _split_identity_edits(
    edits: list[Any], existing_source: str | None
) -> tuple[list[Any], list[dict[str, Any]]]:
    """Split raw fill edits into (real edits, no-change declarations).

    An entry declares no-change when it is a usable edit dict
    whose ``replace`` is character-identical to its ``search`` —
    the exact test apply_scoped_edits raises no_op_edit on — AND
    the search text occurs exactly once in the file as it stands:
    the declaration is about THIS text, standing unchanged, so an
    identity claim over absent or ambiguous text is not one (it
    stays in the real list and meets the ordinary validators,
    which reject it as the no-op it also is). Malformed entries
    likewise stay real. When the file's current text is unknown
    (``existing_source`` is None) nothing is a declaration.
    """
    if existing_source is None:
        return list(edits), []
    real: list[Any] = []
    declared: list[dict[str, Any]] = []
    for entry in edits:
        if (
            isinstance(entry, dict)
            and isinstance(entry.get("search"), str)
            and bool(entry["search"])
            and entry.get("replace") == entry["search"]
            and existing_source.count(entry["search"]) == 1
        ):
            declared.append(entry)
        else:
            real.append(entry)
    return real, declared


def _is_test_file_target(target: str) -> bool:
    """True when a write target is a test file: a test_*.py /
    *_test.py basename, or a tests/test directory component."""
    path = Path(target)
    base = path.name
    if not base.endswith(".py"):
        return False
    return (
        base.startswith("test_")
        or base.endswith("_test.py")
        or "tests" in path.parts
        or "test" in path.parts
    )


_CODE_UNDER_TEST_FILE_CAP = 7000


_CODE_UNDER_TEST_TOTAL_CAP = 18000


def _code_under_test_block(
    target: str,
    prior_dicts: list[dict[str, Any]],
    repo_root: str | Path | None,
    plan_written: Collection[str] | None,
) -> str:
    """The code-under-test context for a test file's fill (build #22).

    A modify fill is anchored by its target's standing content
    (``existing_source``); a test file is a CREATE — it has no
    standing content, and before this build its fill saw nothing
    of the code it tests: not the baseline on disk, not the
    implementation fills produced earlier in the same pass. The
    held-out screening measured the result — tests written
    against an imagined API (a pluralized class name, a
    dict-shaped return the contract pins as a dataclass, a store
    file in a shape the store's own _save never writes). This
    block puts the actual code in the prompt: the materialized
    contents of the Python files earlier nodes of this plan
    wrote, and — for plan write targets no earlier fill covers,
    the re-plan case, where the implementation stands on disk
    from the previous version — their standing disk content.
    Test files themselves and the fill's own target are excluded.
    Best-effort by construction: any failure to assemble the
    context yields a shorter block or none, never a fill error.
    Per-file and total caps keep the block a context, not a dump.
    """
    root = resolve_repo_root(repo_root)
    collected: list[tuple[str, str]] = []
    seen: set[str] = set()

    def offer(raw_target: Any, content: Any) -> None:
        if not isinstance(raw_target, str) or not isinstance(content, str):
            return
        if not raw_target.endswith(".py") or _is_test_file_target(raw_target):
            return
        if raw_target == target:
            return
        key = str(_resolve_plan_target(raw_target, root))
        if key in seen:
            return
        seen.add(key)
        collected.append((raw_target, content))

    if prior_dicts:
        import copy as _copy

        copies = [_copy.deepcopy(item) for item in prior_dicts]
        try:
            _materialize_plan_edits(copies, repo_root)
        except Exception:  # noqa: BLE001 — context is best-effort
            copies = prior_dicts
        for item in copies:
            item_inputs = item.get("inputs") or {}
            offer(
                item_inputs.get("file_path") or item_inputs.get("path"),
                item_inputs.get("content"),
            )
    if plan_written:
        for written in sorted(plan_written):
            if not isinstance(written, str) or not written.endswith(".py"):
                continue
            if _is_test_file_target(written) or written == target:
                continue
            resolved = _resolve_plan_target(written, root)
            if str(resolved) in seen:
                continue
            try:
                text = resolved.read_text(encoding="utf-8")
            except OSError:
                continue
            offer(written, text)
    if not collected:
        return ""
    sections: list[str] = []
    total = 0
    for raw_target, content in collected:
        snippet = content
        if len(snippet) > _CODE_UNDER_TEST_FILE_CAP:
            snippet = (
                snippet[:_CODE_UNDER_TEST_FILE_CAP]
                + "\n... [truncated for length]"
            )
        if sections and total + len(snippet) > _CODE_UNDER_TEST_TOTAL_CAP:
            break
        total += len(snippet)
        sections.append(f"--- {raw_target} ---\n{snippet}")
    if not sections:
        return ""
    return (
        "\n\nCode under test — the actual current content of the "
        "Python files this plan produces or modifies. Write the "
        "tests against THESE definitions: class and function "
        "names, signatures, return shapes, and on-disk formats "
        "exactly as they stand here, not as you might assume "
        "them to be:\n" + "\n\n".join(sections)
    )


def _is_repair_patch_fill(
    node: PlanNode,
    intent: str,
    existing_source: str | None,
    attempt_phase: str,
) -> bool:
    """Is this fill the repair of a diagnosed defect?

    All four witnesses must agree: the fill belongs to a re-plan
    (a delta answering a prior version's failed measurements, so
    a prior version exists whose probes failed); the node
    declares whole_file; the target stands (an earlier fill's
    content or the file on disk) — there is a file to patch; and
    the node carries the non-empty overwrite_justification the
    skeleton validators require of exactly such a node, the
    plan's own statement of the defect the rewrite exists to
    fix. Initial fills (the content_fill phase) are construction
    even when they overwrite, and create/edit fills already have
    their forms; neither is converted.
    """
    if attempt_phase != "replan_content_fill":
        return False
    if intent != "whole_file":
        return False
    if existing_source is None:
        return False
    justification = (node.inputs or {}).get("overwrite_justification")
    return isinstance(justification, str) and bool(justification.strip())


def _repair_patch_shape_repair_block(defects: list[str]) -> str:
    """The schema-explicit repair block after a repair fill's
    shape failure (campaign build #30).

    The build #8 block's edit branch is NOT reused here: it
    teaches identity edits as the legal no-change spelling,
    which is exactly backwards for a repair node (see the build
    #30 note above). This block spells the one accepted envelope
    and the repair rule.
    """
    lines = [
        "Your previous payload for this node was REJECTED — it "
        "did not match the required payload shape:",
        *(f"  - {defect}" for defect in defects),
        "",
        "This node is a REPAIR node: it exists to fix a diagnosed "
        "defect in the file as it stands. The required payload "
        "shape is EXACTLY this JSON object — nothing else is a "
        "valid payload:",
        '  {"edits": [{"search": "<text copied exactly from the '
        'current file>", "replace": "<the new text>"}]}',
        '  Worked example: {"edits": [{"search": "import os\\n", '
        '"replace": "import os\\nimport sys\\n"}]}',
        "",
        'A whole-file {"content": ...} payload is NOT accepted '
        "for this node, however complete. Every \"search\" text "
        "must be copied character-for-character from the current "
        "file and occur exactly once in it; widen a search text "
        "with more surrounding lines until it is unique. An edit "
        'whose "replace" is identical to its "search" is a '
        "no-change declaration, and on a repair node it FAILS "
        "the attempt: the file as it stands is the file that "
        "fails.",
        "Return a corrected payload only.",
    ]
    return "\n".join(lines)


def _materialized_fill_content(
    candidate: dict[str, Any],
    prior_dicts: list[dict[str, Any]],
    repo_root: str | Path | None,
) -> str | None:
    """The content one filled candidate produces, or None.

    Mirrors _filled_candidate_errors' own materialization: the
    candidate rides with every earlier filled node through the
    ordinary materialization seam and the resulting content
    input is read back. None when materialization cannot
    produce a content string — validation has already judged
    the candidate by the time this reader runs; it serves the
    build #30 no-change comparison, which simply does not
    apply without a produced content.
    """
    import copy as _copy

    dicts = [_copy.deepcopy(item) for item in prior_dicts]
    candidate_copy = _copy.deepcopy(candidate)
    dicts.append(candidate_copy)
    try:
        _materialize_plan_edits(dicts, repo_root)
    except LLMResponseError:
        return None
    content = (dicts[-1].get("inputs") or {}).get("content")
    return content if isinstance(content, str) else None


def _repair_no_change_error(
    node: PlanNode, obligations: str
) -> str:
    """The failed-attempt sentence for a no-change repair patch.

    Restates the obligation the retry must answer: the node's
    objective, the plan's own overwrite_justification (the
    diagnosed defect as the skeleton stated it), and the node's
    clause obligations — the diagnosis artifacts the fill itself
    carries (campaign build #30).
    """
    justification = str(
        (node.inputs or {}).get("overwrite_justification") or ""
    ).strip()
    lines = [
        "your repair patch changed NOTHING: applied to the file "
        "as it stands, it produces that same file byte-for-byte, "
        "and the file as it stands is the file that fails. A "
        "repair attempt that changes nothing is a FAILED attempt "
        "on this node, not a completed repair.",
        f"This node's objective: {node.objective}",
    ]
    if justification:
        lines.append(
            "The plan's stated reason this node exists "
            f"(overwrite_justification): {justification}"
        )
    if obligations:
        lines.append(obligations)
    lines.append(
        "Return scoped edits that make a concrete change to the "
        "file — at least one edit whose replacement differs from "
        "its search text and that addresses the defect above."
    )
    return "\n".join(lines)


def _chunked_emission_enabled() -> bool:
    """Is chunked plan emission armed?

    FREETALON_CHUNKED_EMISSION_ENABLED (truthy) — the env style
    of the anchor-retry switch below. Unset or non-truthy, the
    fill path runs exactly as before this plumbing existed:
    a pre-filled skeleton stands, and a fill failure is the
    ordinary LLMResponseError. See chunked_emission.py.
    """
    return _chunked_flag()


def _anchor_retry_enabled() -> bool:
    """Is the anchor-grounding retry armed?

    FREETALON_ANCHOR_RETRY_ENABLED (truthy) — the env style of
    the critic and formatter switches. Unset or non-truthy, the
    fill loop runs exactly as before this plumbing existed.
    """
    return os.environ.get(
        "FREETALON_ANCHOR_RETRY_ENABLED", ""
    ).strip().lower() in ("1", "true", "yes", "on")


def _scoped_edit_not_found(errors: Collection[str]) -> bool:
    """Did these fill errors include a scoped-edit not_found?

    The materializer's rejection is the one place the failure
    class survives as text: "scoped edits for '<target>' that
    do not apply (not_found): ...". Only that class is a
    stale-anchor candidate — an ambiguous or overlapping edit
    is the model's own text, judged correctly against any
    version of the file.
    """
    return any("do not apply (not_found)" in error for error in errors)


def _current_target_source(
    target: str,
    prior_dicts: list[dict[str, Any]],
    repo_root: str | Path | None,
) -> str | None:
    """The target's content as validation will judge it, re-read.

    Every earlier fill materialized in plan order over the file
    on disk — the same accumulation _filled_candidate_errors
    applies a candidate against — read back through
    _standing_source_for. This is the refresh the anchor retry
    shows the model: the caller's existing_source comes from
    _standing_source_for over the UNmaterialized priors, where
    an earlier edit-form fill carries no content string yet, so
    a target an earlier node edited in edit form reads stale
    (the disk text) there. None when the priors themselves no
    longer materialize — nothing trustworthy to show.
    """
    import copy as _copy

    dicts = [_copy.deepcopy(item) for item in prior_dicts]
    try:
        _materialize_plan_edits(dicts, repo_root)
    except LLMResponseError:
        return None
    return _standing_source_for(
        target, dicts, resolve_repo_root(repo_root)
    )


def _anchor_retry_note(target: str) -> str:
    """The anchor retry's steering note (see _fill_node_payload).

    Names the miss and why it can happen to a faithful copy:
    the content the model anchored against was captured before
    an earlier node of the same plan edited the file, so the
    search text it copied exactly no longer stands. The retry's
    prompt carries the file re-read after the miss; the note
    tells the model to anchor against THAT text and to leave
    the missed search text behind.
    """
    return (
        "ANCHOR RETRY: your previous payload's search text was "
        f"not found in {target} as it now stands. The file's "
        "content above was re-read AFTER that miss — an earlier "
        "node in this same plan may have edited the file since "
        "the content you anchored against was captured, so a "
        "search text copied faithfully from that earlier text "
        "can still miss. Copy every search text "
        "character-for-character from the CURRENT content above "
        "and do not reuse the missed search text."
    )


_ANCHOR_RETRY_FILL_NOTE = (
    "anchor_retry: scoped-edit not_found answered with the "
    "target's re-read current content "
    "(FREETALON_ANCHOR_RETRY_ENABLED)"
)


_PROSE_FILL_SUFFIXES = (".md", ".markdown")


_PROSE_CHUNK_MAX_CHARS = 3000


_PROSE_CHUNK_MAX_COUNT = 8


_PROSE_FILL_MAX_CHARS = 12000


_PROSE_CHUNK_NUM_PREDICT = 1000


def _is_prose_fill_target(target: str) -> bool:
    """True when ``target`` is a prose document filled in chunks."""
    return target.lower().endswith(_PROSE_FILL_SUFFIXES)


def _assemble_prose_chunks(chunks: list[str]) -> str:
    """Reassemble chunk contents into the file, in emission order.

    Chunks are joined at section boundaries: each chunk's outer
    blank lines are normalized away and chunks are separated by
    exactly one blank line; the file ends with a single newline.
    """
    parts = [chunk.strip("\n") for chunk in chunks if chunk.strip("\n")]
    if not parts:
        return ""
    return "\n\n".join(parts) + "\n"


def _prose_chunk_payload_shape(
    payload: dict[str, Any],
) -> tuple[str, bool, list[str]]:
    """Split one prose-chunk payload into (content, done, defects).

    The chunk envelope is {"content": "<this chunk only>",
    "done": true|false}. A payload with no "done" key is a
    complete single-chunk file (the pre-#97 envelope) and is
    treated as done — back-compatibility for compliant models,
    judged against the same chunk bound.
    """
    if "content" not in payload:
        if not payload:
            return "", False, [
                "your previous chunk payload was an empty JSON "
                'object ({}) — it carried no "content" at all'
            ]
        keys = ", ".join(sorted(str(key) for key in payload))
        return "", False, [
            'your previous chunk payload carried no "content" '
            f"string (keys present: {keys}) — this chunk's text "
            'must ride in "content"'
        ]
    content = payload["content"]
    if not isinstance(content, str):
        return "", False, [
            'your previous chunk payload\'s "content" was '
            f"{_json_type_name(content)}, not a string"
        ]
    if not content.strip():
        return "", False, [
            'your previous chunk payload\'s "content" was an '
            "empty string — a chunk must carry the next part of "
            "the file, or the previous chunk must have been the "
            "last one (\"done\": true)"
        ]
    done = payload.get("done", True)
    if not isinstance(done, bool):
        return "", False, [
            'your previous chunk payload\'s "done" was '
            f"{_json_type_name(done)}, not a boolean — \"done\" "
            "must be true only when this chunk completes the file"
        ]
    if len(content) > _PROSE_CHUNK_MAX_CHARS:
        return "", False, [
            f"your previous chunk was {len(content)} characters, "
            f"over the {_PROSE_CHUNK_MAX_CHARS}-character chunk "
            "bound — a chunk is ONE section of the file, not the "
            "whole file: return only the next section, ending at "
            "a section boundary, and let later chunks carry the "
            "rest"
        ]
    return content, done, []


def _split_prose_chunk(
    content: str,
) -> tuple[str, str] | None:
    """Split oversize prose at a boundary (BACKLOG #104, fix 3).

    Returns (head, remainder) with head at most
    _PROSE_CHUNK_MAX_CHARS, cut at the last paragraph/line
    boundary inside the bound, or None when no usable boundary
    exists (an unbroken run of text stays a defect -- splitting
    it mid-token would corrupt the file). The boundary must sit
    in the second half of the window, so a salvaged head is a
    substantial chunk, not a sliver.
    """
    if len(content) <= _PROSE_CHUNK_MAX_CHARS:
        return content, ""
    window = content[:_PROSE_CHUNK_MAX_CHARS]
    cut = max(window.rfind("\n\n"), window.rfind("\n"))
    if cut < _PROSE_CHUNK_MAX_CHARS // 2:
        return None
    head = content[:cut]
    remainder = content[cut:].lstrip("\n")
    if not head.strip() or not remainder.strip():
        return None
    return head, remainder


def _prose_chunk_salvage(
    payload: dict[str, Any],
) -> tuple[str, bool] | None:
    """(content, done) when a payload is salvageable (fix 3).

    Salvageable means: shape-valid except for the bound --
    "content" is a non-empty string, "done" is a bool (or
    absent, the legacy done case), the content exceeds
    _PROSE_CHUNK_MAX_CHARS, and it splits at a usable boundary.
    Anything else returns None and the ordinary defect path
    judges it.
    """
    content = payload.get("content")
    if not isinstance(content, str) or not content.strip():
        return None
    done = payload.get("done", True)
    if not isinstance(done, bool):
        return None
    if len(content) <= _PROSE_CHUNK_MAX_CHARS:
        return None
    if _split_prose_chunk(content) is None:
        return None
    return content, done


def _extract_truncated_content_string(response_text: str) -> str | None:
    """Partial ``content`` string from a truncated payload (#118).

    A chunk payload cut off by the generation ceiling looks like
    ``{"content": "<text...`` with the string unterminated: the
    JSON never parses, so no payload-level check can see the text
    the model did write. Decode that string prefix incrementally,
    honouring JSON escapes and stopping at the truncation point
    (an incomplete trailing escape is dropped, never guessed).
    Returns None when no ``"content"`` string opens in the text.
    """
    marker = response_text.find('"content"')
    if marker < 0:
        return None
    idx = response_text.find(":", marker + len('"content"'))
    if idx < 0:
        return None
    idx += 1
    while idx < len(response_text) and response_text[idx] in " \t\r\n":
        idx += 1
    if idx >= len(response_text) or response_text[idx] != '"':
        return None
    idx += 1
    out: list[str] = []
    simple = {'"': '"', "\\": "\\", "/": "/", "b": "\b",
              "f": "\f", "n": "\n", "r": "\r", "t": "\t"}
    while idx < len(response_text):
        char = response_text[idx]
        if char == '"':
            break
        if char != "\\":
            out.append(char)
            idx += 1
            continue
        if idx + 1 >= len(response_text):
            break  # incomplete escape at the cut: drop it
        esc = response_text[idx + 1]
        if esc == "u":
            digits = response_text[idx + 2: idx + 6]
            if len(digits) < 4 or any(
                c not in "0123456789abcdefABCDEF" for c in digits
            ):
                break  # incomplete \u escape at the cut: drop it
            out.append(chr(int(digits, 16)))
            idx += 6
            continue
        if esc not in simple:
            break  # invalid escape: not a decodable string prefix
        out.append(simple[esc])
        idx += 2
    return "".join(out)


def _prose_truncation_recovery(
    response_text: str,
) -> tuple[str, str, int] | None:
    """(head, recovered, discarded) for a truncated payload (#118).

    Recovery -- the truncated sibling of #104 salvage -- applies
    only where today is a certain rejection: the recovered text
    exceeds the chunk bound and splits at a usable boundary via
    _split_prose_chunk. The head is accepted as the chunk with
    done=false; the remainder is DISCARDED, not carried as
    pending_content -- it ends mid-section, and the next chunk
    turn already re-prompts with the assembled tail as its
    continuation context. No usable boundary returns None and
    the ordinary rejection path judges the attempt unchanged.
    """
    recovered = _extract_truncated_content_string(response_text)
    if not recovered or not recovered.strip():
        return None
    if len(recovered) <= _PROSE_CHUNK_MAX_CHARS:
        return None
    split = _split_prose_chunk(recovered)
    if split is None:
        return None
    head, remainder = split
    if not remainder.strip():
        return None
    return head, recovered, len(remainder)


def _fill_prose_node_payload_chunked(
    node: PlanNode,
    intent: str,
    *,
    settings: LLMSettings,
    skeleton_json: str,
    obligations: str,
    spec_section: str,
    inventory_section: str,
    prior_dicts: list[dict[str, Any]],
    repo_root: str | Path | None,
    goal_text: str | None,
    attempt_phase: str = "content_fill",
    plan_written: set[str] | None = None,
    clauses: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], int]:
    """Fill one prose write node as bounded chunks (BACKLOG #97).

    Each chunk is its own LLM turn with its own bounded repair
    budget (_CONTENT_FILL_MAX_ATTEMPTS, with the #94 truncation
    diagnosis naming a cut-off chunk a length failure). Returns
    (candidate node dict, total attempts used) once a chunk
    signals done -- or completion is forced mechanically (the
    chunk cap, or the _PROSE_FILL_MAX_CHARS total budget: the
    87ce820 DECISIONS.md fills enumerated hypothetical entries
    for 8 chunks without ever signalling done) -- and the
    ASSEMBLED file passes the ordinary per-node validators.
    Any chunk exhausting its attempts, or an assembled file
    failing validation, raises LLMResponseError and returns
    nothing — the fill is atomic, no partial prose is applied.
    Forced completion is recorded in the outcome's errors list
    as a named salvage note, never silently.
    """
    target = _node_write_target(node) or ""
    # BACKLOG #102 (fix 2): chunk turns run under a chunk-sized
    # generation ceiling, not the caller's full fill settings.
    chunk_base = settings if settings is not None else LLMSettings.from_env()
    if (
        chunk_base.num_predict is None
        or chunk_base.num_predict > _PROSE_CHUNK_NUM_PREDICT
    ):
        chunk_settings = dataclass_replace(
            chunk_base, num_predict=_PROSE_CHUNK_NUM_PREDICT
        )
    else:
        chunk_settings = chunk_base
    chunks: list[str] = []
    total_attempts = 0
    done = False
    chunk_index = 0
    forced_completion: str | None = None

    def _force_complete(reason: str) -> None:
        nonlocal done, forced_completion
        done = True
        if forced_completion is None:
            forced_completion = reason
    # BACKLOG #104 (fix 3): content carried over from a salvaged
    # oversize payload, emitted as the next chunk(s) locally --
    # the model already wrote this text, in order; re-asking for
    # it is what produced the runaway retries at c2c8961/53a26fa.
    pending_content = ""
    pending_done = False
    while not done:
        if pending_content:
            chunk_index += 1
            if chunk_index > _PROSE_CHUNK_MAX_COUNT:
                # Salvage-complete: the model already wrote this
                # text; discarding the whole fill (and plan) over
                # a chunk-count overflow of carried content is
                # the 87ce820 failure shape. Keep what fits the
                # total budget at a boundary, drop the rest.
                assembled = _assemble_prose_chunks(chunks)
                room = _PROSE_FILL_MAX_CHARS - len(assembled)
                if room > 0:
                    split = _split_prose_chunk(
                        pending_content[:room]
                    )
                    head = (
                        split[0] if split is not None
                        else pending_content[:room]
                    )
                    if head.strip():
                        chunks.append(head)
                _force_complete(
                    f"prose fill salvage-completed at the "
                    f"{_PROSE_CHUNK_MAX_COUNT}-chunk cap with "
                    "carried content remaining; remainder beyond "
                    f"the {_PROSE_FILL_MAX_CHARS}-character total "
                    "budget was dropped"
                )
                break
            split = _split_prose_chunk(pending_content)
            if split is None:
                head, pending_content = pending_content, ""
            else:
                head, pending_content = split
            chunks.append(head)
            if not pending_content:
                done = pending_done
            if not done and len(
                _assemble_prose_chunks(chunks)
            ) >= _PROSE_FILL_MAX_CHARS:
                _force_complete(
                    f"prose fill salvage-completed at the "
                    f"{_PROSE_FILL_MAX_CHARS}-character total "
                    "budget without a done signal"
                )
            continue
        chunk_index += 1
        if chunk_index > _PROSE_CHUNK_MAX_COUNT:
            # Unreachable by construction (the final chunk and
            # the total budget both force completion below);
            # salvage-complete rather than abort if a future
            # path ever lands here with content in hand.
            if chunks:
                _force_complete(
                    f"prose fill salvage-completed past the "
                    f"{_PROSE_CHUNK_MAX_COUNT}-chunk cap without "
                    "a done signal"
                )
                break
            record_fill_outcome(
                phase=attempt_phase,
                attempt=total_attempts,
                node_id=node.id,
                target=target,
                intent=intent,
                outcome="failed",
                errors=[
                    f"prose fill exceeded {_PROSE_CHUNK_MAX_COUNT} "
                    "chunks without a chunk signalling completion"
                ],
            )
            raise LLMResponseError(
                f"Content fill for planner node '{node.id}' "
                f"(target {target!r}, intent {intent!r}) failed: "
                f"prose fill exceeded {_PROSE_CHUNK_MAX_COUNT} "
                "bounded chunks without completing the file. "
                "No partial content was applied."
            )
        written_so_far = _assemble_prose_chunks(chunks)
        tail = written_so_far[-800:] if written_so_far else ""
        errors_block = ""
        last_errors: list[str] = []
        # BACKLOG #102 (fix 1): the rejection branch clears
        # last_errors to build the retry prompt, which used to
        # leave the final record/raise reading an empty list.
        # chunk_errors preserves the most recent rejection's
        # errors for the exhaustion record/raise below.
        chunk_errors: list[str] = []
        chunk_content: str | None = None
        chunk_done = False
        for _chunk_attempt in range(1, _CONTENT_FILL_MAX_ATTEMPTS + 1):
            total_attempts += 1
            written_chars = len(written_so_far)
            if chunk_index >= _PROSE_CHUNK_MAX_COUNT:
                form = (
                    f"PROSE FILL CHUNK {chunk_index} of at most "
                    f"{_PROSE_CHUNK_MAX_COUNT} — FINAL CHUNK. "
                    f"{written_chars} of at most "
                    f"{_PROSE_FILL_MAX_CHARS} characters are "
                    "already written. There is NO next chunk "
                    "turn: close the file in this chunk and "
                    'return {"content": "<this chunk only>", '
                    '"done": true}. Start no new entry you '
                    "cannot finish inside this chunk (at most "
                    f"{_PROSE_CHUNK_MAX_CHARS} characters); a "
                    "short closing chunk is correct."
                )
            else:
                form = (
                    f"PROSE FILL CHUNK {chunk_index} of at most "
                    f"{_PROSE_CHUNK_MAX_COUNT} — this node writes "
                    f"the prose file {target} in bounded chunks "
                    "(BACKLOG #97). The COMPLETE file is at most "
                    f"{_PROSE_FILL_MAX_CHARS} characters; "
                    f"{written_chars} are already written. Write "
                    "ONLY the next part of the file: at "
                    f"most {_PROSE_CHUNK_MAX_CHARS} characters, "
                    "ending at a section or paragraph boundary. "
                    "Do NOT write or repeat any part already "
                    "written. Return "
                    '{"content": "<this chunk only>", '
                    '"done": true} '
                    "when this chunk COMPLETES the file, "
                    "otherwise "
                    '{"content": "<this chunk only>", '
                    '"done": false} '
                    "and the next chunk turn will continue it. "
                    "One short entry per point the spec actually "
                    "raises; do not enumerate hypothetical "
                    "questions the spec does not raise. A file "
                    "that covers the points the spec raises is "
                    "complete -- signal done instead of "
                    "inventing further entries."
                )
            prompt = (
                f"CONTENT FILL — node '{node.id}' writes {target} "
                f"(content_intent: {intent}).\n\n"
                f"Goal: {goal_text or ''}\n\n"
                f"Accepted plan skeleton (compact):\n{skeleton_json}\n\n"
                f"This node's objective: {node.objective}\n"
                + (f"{obligations}\n" if obligations else "")
                + f"{spec_section}"
                + f"{inventory_section}"
                + (
                    "\n\nAlready written (the file so far — "
                    "continue from its end, do not repeat it):\n"
                    + tail
                    if tail
                    else "\n\nNothing of this file is written yet; "
                    "this chunk opens it."
                )
                + f"{errors_block}\n\n"
                f"{form}\n"
                "JSON Output:"
            )
            record_fill_prompt(
                phase=attempt_phase,
                attempt=total_attempts,
                node_id=node.id,
                target=target,
                intent=intent,
                prompt=prompt,
                system_prompt=_CONTENT_FILL_SYSTEM_PROMPT,
                existing_source=None,
            )
            response_text = call_llm(
                _CONTENT_FILL_SYSTEM_PROMPT, prompt, settings=chunk_settings
            )
            response_text = sanitize_llm_output(response_text)
            trunc_recovery = None
            try:
                payload = parse_json_object(response_text)
            except Exception as exc:  # noqa: BLE001 — named to repair
                payload = None
                # Fill-path parity with the skeleton parse: a
                # degenerate repetition loop is diagnosed as
                # its own class (the skeleton fix added
                # response_repetitive there only). Unlike the
                # skeleton, a truncated chunk has a recovery
                # path (#118) -- recovery wins when it can
                # salvage a boundary head; repetition names the
                # failure only when nothing is recoverable.
                repetition = _response_repetition_detail(
                    response_text
                )
                truncation = json_truncation_diagnosis(
                    response_text
                )
                if truncation is not None:
                    trunc_recovery = _prose_truncation_recovery(
                        response_text
                    )
                if repetition is not None and trunc_recovery is None:
                    last_errors = [
                        "your previous chunk payload degenerated "
                        "into repetition (response_repetitive: "
                        f"{repetition}) -- state each thing ONCE, "
                        "do not restate or pad, and return one "
                        f"chunk of at most {_PROSE_CHUNK_MAX_CHARS} "
                        "characters"
                    ]
                elif truncation is not None:
                    last_errors = [
                        "your previous chunk payload was not a "
                        "JSON object: it was truncated "
                        f"({truncation}) at {len(response_text)} "
                        "characters — the chunk hit the generation "
                        "limit before the JSON object completed, so "
                        f"this is a length failure: return a chunk "
                        f"of at most {_PROSE_CHUNK_MAX_CHARS} "
                        f"characters: {exc}"
                    ]
                else:
                    last_errors = [
                        "your previous chunk payload was not a "
                        f"JSON object: {exc}"
                    ]
            if payload is None and trunc_recovery is not None:
                rec_head, rec_text, rec_discarded = trunc_recovery
                chunk_content = rec_head
                chunk_done = False
                _record_planner_attempt(
                    phase=attempt_phase,
                    attempt=total_attempts,
                    outcome="accepted",
                    response_text=response_text,
                    node_id=node.id,
                    target=target,
                    intent=intent,
                    fill_notes=[
                        f"BACKLOG #118: prose chunk {chunk_index} "
                        f"recovered a truncated payload "
                        f"({len(response_text)} raw chars, "
                        f"{len(rec_text)} chars recovered): accepted "
                        f"{len(rec_head)} chars at a boundary with "
                        f"done=false, discarded {rec_discarded} chars "
                        "of incomplete remainder"
                    ],
                )
                break
            content = ""
            is_done = False
            defects: list[str] = []
            if payload is not None:
                salvage = _prose_chunk_salvage(payload)
                if salvage is not None:
                    raw_content, raw_done = salvage
                    split = _split_prose_chunk(raw_content)
                    assert split is not None  # checked by salvage
                    head, remainder = split
                    pending_content = remainder
                    pending_done = raw_done
                    chunk_content = head
                    chunk_done = False
                    _record_planner_attempt(
                        phase=attempt_phase,
                        attempt=total_attempts,
                        outcome="accepted",
                        response_text=response_text,
                        node_id=node.id,
                        target=target,
                        intent=intent,
                        fill_notes=[
                            f"BACKLOG #104: prose chunk {chunk_index} "
                            f"salvaged an oversize payload "
                            f"({len(raw_content)} chars): accepted "
                            f"{len(head)} chars at a boundary, "
                            f"{len(remainder)} chars carried to the "
                            "next chunk"
                        ],
                    )
                    break
                content, is_done, defects = _prose_chunk_payload_shape(
                    payload
                )
            if payload is not None and defects:
                last_errors = defects
            if last_errors:
                _record_planner_attempt(
                    phase=attempt_phase,
                    attempt=total_attempts,
                    outcome="rejected",
                    response_text=response_text,
                    errors=last_errors,
                    node_id=node.id,
                    target=target,
                    intent=intent,
                    fill_notes=[
                        f"BACKLOG #97: prose chunk {chunk_index} "
                        "rejected"
                    ],
                )
                errors_block = (
                    "\n\nYour previous chunk payload for this node "
                    "was REJECTED:\n"
                    + "\n".join(
                        f"  - {error}" for error in last_errors
                    )
                    + "\nReturn a corrected chunk payload only."
                )
                chunk_errors = list(last_errors)
                last_errors = []
                continue
            chunk_content = content
            chunk_done = is_done
            _record_planner_attempt(
                phase=attempt_phase,
                attempt=total_attempts,
                outcome="accepted",
                response_text=response_text,
                node_id=node.id,
                target=target,
                intent=intent,
                fill_notes=[
                    f"BACKLOG #97: prose chunk {chunk_index} "
                    f"accepted ({len(content)} chars, "
                    f"done={is_done})"
                ],
            )
            break
        if chunk_content is None:
            final_errors = chunk_errors or last_errors
            record_fill_outcome(
                phase=attempt_phase,
                attempt=total_attempts,
                node_id=node.id,
                target=target,
                intent=intent,
                outcome="failed",
                errors=final_errors,
            )
            raise LLMResponseError(
                f"Content fill for planner node '{node.id}' "
                f"(target {target!r}, intent {intent!r}) failed: "
                f"prose chunk {chunk_index} failed after "
                f"{_CONTENT_FILL_MAX_ATTEMPTS} attempts. Last "
                "errors: " + "; ".join(final_errors)
                + ". No partial content was applied."
            )
        chunks.append(chunk_content)
        done = chunk_done
        if not done and chunk_index >= _PROSE_CHUNK_MAX_COUNT:
            _force_complete(
                f"prose fill salvage-completed on the final "
                f"({_PROSE_CHUNK_MAX_COUNT}th) chunk, which "
                "returned done=false; the assembled file is "
                "judged as-is instead of aborting the plan"
            )
        elif not done and len(
            _assemble_prose_chunks(chunks)
        ) >= _PROSE_FILL_MAX_CHARS:
            _force_complete(
                f"prose fill salvage-completed at the "
                f"{_PROSE_FILL_MAX_CHARS}-character total "
                "budget without a done signal"
            )
    candidate = node.model_dump(mode="json")
    candidate_inputs = dict(candidate.get("inputs") or {})
    candidate_inputs.pop("content_intent", None)
    assembled = _assemble_prose_chunks(chunks)
    if forced_completion and len(assembled) > _PROSE_FILL_MAX_CHARS:
        # Forced completion honours the stated total budget:
        # cut at the last paragraph/line boundary inside it.
        window = assembled[:_PROSE_FILL_MAX_CHARS]
        cut = max(window.rfind("\n\n"), window.rfind("\n"))
        if cut >= _PROSE_FILL_MAX_CHARS // 2:
            assembled = window[:cut].rstrip("\n") + "\n"
    candidate_inputs["content"] = assembled
    candidate["inputs"] = candidate_inputs
    validation_errors = _filled_candidate_errors(
        candidate,
        prior_dicts,
        repo_root,
        goal_text,
        plan_written=plan_written,
        clauses=clauses,
        intent=intent,
    )
    if validation_errors:
        record_fill_outcome(
            phase=attempt_phase,
            attempt=total_attempts,
            node_id=node.id,
            target=target,
            intent=intent,
            outcome="failed",
            errors=validation_errors,
        )
        raise LLMResponseError(
            f"Content fill for planner node '{node.id}' (target "
            f"{target!r}, intent {intent!r}) failed: the "
            f"assembled prose file ({len(chunks)} chunks) failed "
            "validation. Last errors: "
            + "; ".join(validation_errors)
        )
    record_fill_outcome(
        phase=attempt_phase,
        attempt=total_attempts,
        node_id=node.id,
        target=target,
        intent=intent,
        outcome="accepted",
        candidate_inputs=candidate_inputs,
        existing_source=None,
        errors=[forced_completion] if forced_completion else [],
    )
    return candidate, total_attempts


def _fill_test_safety_block(target: str) -> str:
    """The generated-test safety probe's pass patterns (#157).

    BACKLOG #157 (diagnosis taskc-65e6feb thread 2): a test
    file's fill faces generated_test_safety_gaps at this fill's
    gate, but the standing prompt never named its patterns, so
    first attempts tripped them blind (run 3 at 65e6feb:
    urlopen without timeout=, then an unconditional HEAD-body
    json parse). State the probe's three known pass patterns up
    front, on every attempt of a test-file fill; empty for every
    other fill, so non-test prompts stay byte-identical.
    """
    if not _is_test_file_target(target):
        return ""
    return (
        "GENERATED-TEST SAFETY \u2014 this file is judged by a "
        "mechanical generated-test safety probe at this fill's "
        "gate. Write it in the probe's pass patterns from this "
        "attempt:\n"
        "  - every urlopen(...) call passes an explicit timeout= "
        "(for example timeout=5) \u2014 a call without one is "
        "rejected;\n"
        "  - a helper that can issue HEAD requests never parses "
        "a response body as JSON without first checking it is "
        "non-empty: a HEAD response has no body, so guard the "
        "parse on the body;\n"
        "  - shutdown() is called only on a server whose "
        "serve_forever loop runs in a thread; for a server that "
        "was never served, call server_close() alone.\n"
    )


def _fill_node_payload(
    node: PlanNode,
    intent: str,
    *,
    settings: LLMSettings,
    skeleton_json: str,
    obligations: str,
    spec_section: str,
    inventory_section: str,
    existing_source: str | None,
    prior_dicts: list[dict[str, Any]],
    repo_root: str | Path | None,
    goal_text: str | None,
    attempt_phase: str = "content_fill",
    plan_written: set[str] | None = None,
    clauses: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], int]:
    """Fill one skeleton write node via its own LLM call(s).

    Returns (candidate node dict in unmaterialized form, attempts
    used). Bounded repair: up to _CONTENT_FILL_MAX_ATTEMPTS calls,
    each retry carrying the validator errors of the last payload.
    A node that still fails raises LLMResponseError naming the
    node, its target, its intent, and the last errors — for a
    shape failure those errors are the final payload's defect
    sentences (campaign build #8) — the plan fails with that
    precise error; nothing is silently accepted.

    Campaign build #8: a retry after a SHAPE failure carries the
    schema-explicit repair block (_fill_shape_repair_block) in
    place of the plain errors block; a retry after a
    content-validation failure keeps the plain block unchanged.

    Campaign build #9: every attempt is persisted via
    _record_planner_attempt under ``attempt_phase`` (the caller's
    fill-phase name — "content_fill" for the initial planner,
    "replan_content_fill" for a re-plan), with the node, target,
    and intent attached. The recorded text is the sanitized
    response — the payload validation actually judged. Arm #17's
    unpersisted fill payloads are the failure this removes.

    Campaign build #17: identity edits in an edit payload are
    the model's no-change declaration (see _split_identity_edits):
    they are dropped and recorded as fill_notes on the attempt,
    never counted as failures; a payload of only declarations
    completes the node as no-change on that same attempt, its
    content the file's standing text.

    Campaign build #22: when the node writes a test file, the
    prompt also carries the code under test (the materialized
    contents of the plan's earlier Python writes, plus standing
    disk content for plan targets no earlier fill covered — see
    _code_under_test_block), and every filled payload faces
    cross-file import grounding in _filled_candidate_errors.
    The held-out screening measured test fills written against
    an imagined API detonating at execution; the fill now sees
    the real definitions and is declined when it imports names
    they do not define.

    Campaign build #30: a REPAIR fill (see _is_repair_patch_fill)
    is executed in patch form — the model answers in scoped
    edits, build #17's identity-edit partition does not apply,
    and an attempt whose materialized result is byte-identical
    to the file as it stood fails with the obligation restated
    (see _repair_no_change_error). Arm #38's lineage trace is
    the evidence: whole-file repair fills returned the standing
    files unchanged while the same model, handed the defects
    directly, patched all five.

    BACKLOG #157: the retry prompt carries the CUMULATIVE,
    deduplicated defect memory of this fill (see seen_errors
    below) \u2014 every defect from every earlier attempt, not
    only the last attempt's \u2014 and a test file's prompt
    states the generated-test safety probe's pass patterns up
    front (see _fill_test_safety_block). Run 3 at 65e6feb
    oscillated between two probe gaps for three attempts
    because attempt N's prompt named only attempt N-1's defect,
    undeduplicated, so whole-file regeneration traded gaps and
    never held both fixes at once.

    Anchor retry (2026-11-29): the held-out screening's 16
    runs at b99696e measured 3 planner-emission failures, 2 of
    them one class — a scoped edit's search text not found at
    validation. The mechanism is visible in the B5 trace: an
    earlier node's accepted edit changed the target after the
    content this fill was shown had been captured (the caller's
    standing source reads unmaterialized priors, so an edit-form
    earlier fill is invisible to it), and the model anchored
    faithfully against stale text. Behind
    FREETALON_ANCHOR_RETRY_ENABLED (default off), the first
    not_found rejection whose re-read current content DIFFERS
    from the content shown earns ONE retry: the prompt carries
    the re-read content plus an explicit anchor-miss note, the
    attempt cap extends by one when the miss spent the last
    budgeted attempt, and the retry attempt's record carries
    the anchor_retry fill note so screening can count saves
    against deaths. A miss against unchanged content is an
    ordinary miscopy and takes the ordinary retry path; a
    second miss fails exactly as before. Flag off, nothing in
    this function changes.
    """
    target = _node_write_target(node) or ""
    # BACKLOG #97: a prose create/whole_file fill (never a repair
    # patch fill) is emitted as bounded chunks, not one unbounded
    # generation — see _fill_prose_node_payload_chunked.
    if (
        intent in ("create", "whole_file")
        and _is_prose_fill_target(target)
        and not _is_repair_patch_fill(
            node, intent, existing_source, attempt_phase
        )
    ):
        return _fill_prose_node_payload_chunked(
            node,
            intent,
            settings=settings,
            skeleton_json=skeleton_json,
            obligations=obligations,
            spec_section=spec_section,
            inventory_section=inventory_section,
            prior_dicts=prior_dicts,
            repo_root=repo_root,
            goal_text=goal_text,
            attempt_phase=attempt_phase,
            plan_written=plan_written,
            clauses=clauses,
        )
    repair_patch = _is_repair_patch_fill(
        node, intent, existing_source, attempt_phase
    )
    # The three fill forms (payload-envelope instructions),
    # one per fill STRATEGY, built unconditionally so a stalled
    # fill can be re-aimed at a different representation
    # mid-fill (BACKLOG #164, A-2; see the stall handling in
    # the attempt loop below). "whole_file": the complete-
    # content envelope. "edits": the patch envelope -- the
    # repair form for a repair fill, the edits/anchor form
    # otherwise.
    _repair_form = (
        "REPAIR FILL \u2014 this node repairs a diagnosed defect "
        "in the file as it stands (its current content is "
        "given above). Although the skeleton declared "
        'content_intent "whole_file", repair fills are '
        "executed in patch form (campaign build #30): return "
        '{"edits": [{"search": "<text copied exactly from '
        'the current file>", "replace": "<the new text>"}]} '
        "\u2014 targeted scoped edits that fix the defect named "
        "in this node's objective and overwrite "
        "justification. Every search text must be copied "
        "character-for-character from the current file and "
        "occur exactly once in it; widen a search text with "
        "more surrounding lines until it is unique. Do NOT "
        "return the whole file. An edit whose \"replace\" "
        'is identical to its "search" declares that text '
        "needs no change; on a repair node such a "
        "declaration is NOT accepted \u2014 the file as it "
        "stands is the file that fails, and a payload that "
        "changes nothing FAILS this node."
    )
    _content_form = (
        'Return {"content": "<the complete file content>"} \u2014 '
        "the whole file, every definition, no elisions, no "
        "placeholders."
    )
    if target.lower().endswith(".md"):
        # BACKLOG #94: a prose file's content is bounded only
        # by what the model decides to enumerate, and the
        # waitlist CONTRACT's open-ended "record each choice"
        # instruction made DECISIONS.md fills enumerate
        # hypothetical silences until the generation limit
        # truncated them mid-JSON (55-66K chars, every
        # r2-02 run). Code fills are bounded by the API they
        # implement; prose fills get an explicit conciseness
        # bound in the first-attempt form instead.
        _content_form += (
            " This target is a prose document: keep it "
            "concise \u2014 one short entry per point the spec "
            "actually raises, a few lines each, and do not "
            "enumerate hypothetical questions the spec does "
            "not raise. Target a complete file well under "
            "12,000 characters."
        )
    _edit_form = (
        'Return EITHER {"edits": [{"search": "<text copied '
        'exactly from the current file>", "replace": "<the new '
        'text>"}]} (scoped edits) OR {"anchor": "<a line copied '
        'exactly from the current file>", "position": "after" '
        'or "before", "content": "<the new code>"} (an anchored '
        "edit). An edit whose \"replace\" is identical to its "
        '\"search\" declares that text needs no change; if every '
        "edit is such a declaration, the node completes as "
        "no-change with the file as it stands. Do NOT return "
        "the whole file."
    )
    # BACKLOG #164 (A-2): the fill's strategy state -- the
    # representation the model is currently asked for, the
    # shape mode payloads are judged under, and the strategies
    # that have already stalled on this node. The initial values
    # reproduce the pre-#164 behavior exactly.
    strategy = (
        "whole_file"
        if not repair_patch and intent in ("create", "whole_file")
        else "edits"
    )
    shape_mode = "scoped_edits" if repair_patch else intent
    stalled_strategies: list[str] = []
    strategy_note = ""

    def _form_for_strategy(strategy_name: str) -> str:
        if strategy_name == "whole_file":
            return _content_form
        return _repair_form if repair_patch else _edit_form

    form = _form_for_strategy(strategy)
    existing_block = ""
    if existing_source is not None:
        existing_block = (
            f"\n\nCurrent content of {target} (the file as it "
            f"stands before this node):\n{existing_source}"
        )
    # Campaign build #22: a test file's fill also sees the code
    # under test (see _code_under_test_block) — a create has no
    # standing content of its own to anchor it, and the screening
    # measured tests written against imagined APIs without it.
    # BACKLOG #139: the dispatch contract rides EVERY attempt of
    # a method_surface .py fill, attempt 1 included — see
    # _fill_dispatch_contract_block. Empty for all other fills.
    dispatch_block = (
        _fill_dispatch_contract_block(clauses)
        if target.endswith(".py")
        else ""
    )
    # BACKLOG #157: the safety probe's pass patterns ride every
    # attempt of a test file's fill (see _fill_test_safety_block).
    test_safety_block = _fill_test_safety_block(target)
    code_under_test_block = ""
    if _is_test_file_target(target):
        code_under_test_block = _code_under_test_block(
            target, prior_dicts, repo_root, plan_written
        )
    errors_block = ""
    last_errors: list[str] = []
    # BACKLOG #157: every defect this fill has produced so far,
    # deduplicated, in first-seen order -- the retry prompt's
    # cumulative memory (see the errors_block build below).
    seen_errors: list[str] = []
    last_defects: list[str] = []
    # BACKLOG #94: how many attempts of this fill have truncated
    # so far, and whether the CURRENT attempt truncated — the
    # repair block escalates its brevity budget per truncation.
    truncation_count = 0
    attempt_truncated = False
    anchor_retry_armed = _anchor_retry_enabled()
    # Fill stagnation (2026-11-30): behind
    # FREETALON_FILL_STAGNATION_ENABLED (default off), a
    # tracker fingerprints each failed fill attempt in this
    # node fill (see stagnation.py). Flag off, the tracker
    # is None and nothing in this loop changes.
    fill_stagnation_tracker = (
        FillStagnationTracker(limit=fill_stagnation_limit())
        if fill_stagnation_enabled()
        else None
    )
    anchor_retry_used = False
    # QUEUE W W3-S5: whether this fill's one form-error retry
    # (see the fingerprinting below) has been spent.
    create_form_retry_used = False
    anchor_note_pending = False
    attempt_cap = _CONTENT_FILL_MAX_ATTEMPTS
    attempt = 0
    while attempt < attempt_cap:
        attempt += 1
        prompt = (
            f"CONTENT FILL — node '{node.id}' writes {target} "
            f"(content_intent: {intent}).\n\n"
            f"Goal: {goal_text or ''}\n\n"
            f"Accepted plan skeleton (compact):\n{skeleton_json}\n\n"
            f"This node's objective: {node.objective}\n"
            + (f"{obligations}\n" if obligations else "")
            + f"{spec_section}"
            + f"{inventory_section}"
            + f"{existing_block}"
            + f"{code_under_test_block}"
            + (f"{dispatch_block}" if dispatch_block else "")
            + (f"{test_safety_block}" if test_safety_block else "")
            + f"{errors_block}\n\n"
            f"{form}\n"
            "JSON Output:"
        )
        # Campaign build #29: the exact assembled prompt rides the
        # lineage sink to the run record before the call is made —
        # what the fill was actually told, per attempt, is a fact
        # the battery showed the loop could not reconstruct after
        # the fact. Observability only (see lineage.py).
        record_fill_prompt(
            phase=attempt_phase,
            attempt=attempt,
            node_id=node.id,
            target=target,
            intent=intent,
            prompt=prompt,
            system_prompt=_CONTENT_FILL_SYSTEM_PROMPT,
            existing_source=existing_source,
        )
        response_text = call_llm(
            _CONTENT_FILL_SYSTEM_PROMPT, prompt, settings=settings
        )
        response_text = sanitize_llm_output(response_text)
        candidate = node.model_dump(mode="json")
        candidate_inputs = dict(candidate.get("inputs") or {})
        candidate_inputs.pop("content_intent", None)
        try:
            payload = parse_json_object(response_text)
        except Exception as exc:  # noqa: BLE001 — named to the repair
            payload = None
            attempt_truncated = False
            # BACKLOG #94: the build-#31 truncation diagnosis,
            # applied to fills. A payload cut off at the
            # generation limit is a LENGTH failure: name it as
            # such, so the repair block below can steer on
            # brevity instead of only restating the schema (the
            # pre-#94 defect text was the bare parse sentence
            # for truncations and shape failures alike).
            truncation = json_truncation_diagnosis(response_text)
            if truncation is not None:
                attempt_truncated = True
                truncation_count += 1
                last_defects = [
                    "your previous payload was not a JSON object: "
                    f"it was truncated ({truncation}) at "
                    f"{len(response_text)} characters — the output "
                    "hit the generation limit before the JSON "
                    f"object completed, so this is a length "
                    f"failure, not a shape failure: {exc}"
                ]
            else:
                last_defects = [
                    f"your previous payload was not a JSON object: {exc}"
                ]
        fields: dict[str, Any] = {}
        fill_notes: list[str] = []
        if payload is not None:
            attempt_truncated = False
            fields, last_defects = _fill_payload_shape(
                payload, shape_mode
            )
        if (
            not repair_patch
            and not last_defects
            and isinstance(fields.get("edits"), list)
        ):
            # Campaign build #17: partition the payload's identity
            # edits out as no-change declarations before validation
            # judges the rest (see _split_identity_edits). A mixed
            # payload proceeds on its real edits alone; a payload
            # of only declarations completes the node as no-change
            # on this attempt — the declaration is an answer, not
            # a failure, so it spends no attempt budget.
            real_edits, declared = _split_identity_edits(
                fields["edits"], existing_source
            )
            if declared:
                fill_notes = [
                    "identity edit declared no-change and was "
                    "dropped (search begins "
                    + repr(str(entry["search"])[:60])
                    + ")"
                    for entry in declared
                ]
                if real_edits:
                    fields = {**fields, "edits": real_edits}
                else:
                    fields = {}
                    candidate_inputs.pop("edits", None)
                    candidate_inputs["content"] = existing_source
                    candidate_inputs["_materialized_from"] = "no_change"
        candidate_inputs.update(fields)
        candidate["inputs"] = candidate_inputs
        if last_defects:
            last_errors = last_defects
        else:
            last_errors = _filled_candidate_errors(
                candidate,
                prior_dicts,
                repo_root,
                goal_text,
                plan_written=plan_written,
                clauses=clauses,
                intent=intent,
            )
        if repair_patch and not last_errors:
            # Campaign build #30: the net-effect net. Validation
            # passed, but a repair whose materialized result is
            # the file as it stood has repaired nothing — the
            # attempt fails and the retry carries the restated
            # obligation (see _repair_no_change_error). Scoped
            # edits already refuse no-change inside
            # apply_scoped_edits; this comparison is the same
            # rule for every patch shape that reaches acceptance
            # (an anchored insert of nothing, a whole-file
            # payload the shape gate somehow passed).
            materialized = _materialized_fill_content(
                candidate, prior_dicts, repo_root
            )
            if (
                materialized is not None
                and existing_source is not None
                and materialized == existing_source
            ):
                last_errors = [
                    _repair_no_change_error(node, obligations)
                ]
        if anchor_note_pending:
            # The retry attempt's records carry the anchor
            # marker (accepted or rejected alike) — the
            # counting key for anchor-retry saves vs deaths.
            fill_notes = [*fill_notes, _ANCHOR_RETRY_FILL_NOTE]
            anchor_note_pending = False
        if not last_errors:
            if repair_patch:
                fill_notes = [
                    *fill_notes,
                    "campaign build #30: repair fill executed in "
                    "patch form (scoped edits / anchored edit), "
                    "not whole-file regeneration",
                ]
            _record_planner_attempt(
                phase=attempt_phase,
                attempt=attempt,
                outcome="accepted",
                response_text=response_text,
                node_id=node.id,
                target=target,
                intent=intent,
                fill_notes=fill_notes,
            )
            # Campaign build #29: the accepted candidate's shape
            # for the lineage record — whole-content hash and its
            # byte-identity against the file as it stood, or the
            # scoped-edit / anchor form it arrived in.
            record_fill_outcome(
                phase=attempt_phase,
                attempt=attempt,
                node_id=node.id,
                target=target,
                intent=intent,
                outcome="accepted",
                candidate_inputs=candidate_inputs,
                existing_source=existing_source,
            )
            return candidate, attempt
        # Fill stagnation: fingerprint this failed attempt
        # (normalized delta + failure signature) before the
        # record is written, so a stalled attempt is recorded
        # AS stalled.
        fill_fp = None
        fill_count = 0
        fill_stalled = False
        # BACKLOG #164 (A-2): set when this stalled attempt is
        # the FIRST stall under the current strategy -- the fill
        # then changes strategy instead of aborting (below).
        strategy_switch: tuple[str, str] | None = None
        # QUEUE W W3-S5: a create-intent fill rejected SOLELY
        # with the edits-on-nonexistent form error gets one
        # genuinely re-steered retry: its first fingerprint is
        # excluded from the materially-identical stall count.
        # The attempt is still recorded as rejected (above/below)
        # with the form-error steering in its errors; a second
        # identical form error counts toward the stall normally.
        create_form_error = _is_create_edits_on_nonexistent_errors(
            last_errors, intent
        )
        if (
            fill_stagnation_tracker is not None
            and create_form_error
            and not create_form_retry_used
        ):
            create_form_retry_used = True
            fill_notes = [
                *fill_notes,
                "w3_s5_create_form_retry: first create-intent "
                "edits-on-nonexistent form error excluded from "
                "the fill stagnation count for one re-steered "
                "retry (QUEUE W W3-S5)",
            ]
        elif fill_stagnation_tracker is not None:
            fill_fp = repair_fingerprint(
                response_text, (), last_errors
            )
            fill_count = fill_stagnation_tracker.observe(fill_fp)
            fill_stalled = fill_stagnation_tracker.stalled(fill_fp)
            if fill_stalled and fill_fp is not None:
                fill_notes = [
                    *fill_notes,
                    f"{FILL_STAGNATION_NOTE_PREFIX} identical "
                    f"fill delta {fill_count} times under the "
                    f"same failure signature (fingerprint "
                    f"{fill_fp.fingerprint[:16]})",
                ]
            if (
                fill_stalled
                and fill_fp is not None
                and not stalled_strategies
            ):
                _new_strategy = (
                    "whole_file" if strategy == "edits" else "edits"
                )
                strategy_switch = (strategy, _new_strategy)
                fill_notes = [
                    *fill_notes,
                    f"fill_strategy_change: {strategy} -> "
                    f"{_new_strategy} after stall "
                    "(BACKLOG #164 A-2)",
                ]
        _record_planner_attempt(
            phase=attempt_phase,
            attempt=attempt,
            outcome="stalled" if fill_stalled else "rejected",
            response_text=response_text,
            errors=last_errors,
            node_id=node.id,
            target=target,
            intent=intent,
            fill_notes=fill_notes,
        )
        if fill_stalled and fill_fp is not None and strategy_switch is None:
            raise StalledFillError(
                "Content fill stalled: the same failure "
                "signature repeated with a materially "
                f"identical fill delta {fill_count} times "
                f"for planner node {node.id!r} (target "
                f"{target!r}, intent {intent!r}; fingerprint "
                f"{fill_fp.fingerprint[:16]}), so this fill "
                "stops early instead of spending the "
                "remaining attempts. Outcome: stalled. "
                "Last errors: " + "; ".join(last_errors),
                fingerprint=fill_fp.fingerprint,
                failure_signature=fill_fp.failure_signature,
                stagnation_count=fill_count,
            )
        if strategy_switch is not None:
            # BACKLOG #164 (A-2): the stall response escalates
            # per node first. The detector was right -- the
            # deltas were genuinely identical no-ops -- but at
            # base its blast radius was the whole plan
            # (verification #7 run 18: one node's repeated
            # no_op_edit fill aborted everything). The fill now
            # changes strategy for THIS node -- a different
            # representation of the same work -- under a fresh
            # stagnation tracker with its own attempt budget;
            # StalledFillError (and the plan abort it becomes)
            # fires only when a SECOND distinct strategy stalls
            # on the same node. The stalled attempt above is
            # recorded as stalled either way: the accounting
            # keeps the fact, only the consequence changes.
            stalled_strategies.append(strategy)
            strategy = strategy_switch[1]
            form = _form_for_strategy(strategy)
            shape_mode = (
                "whole_file"
                if strategy == "whole_file"
                else ("scoped_edits" if repair_patch else "edit")
            )
            # Tracker #184 P3: the fill stagnation tracker is NOT
            # re-minted here. Before P3 a strategy switch minted a
            # fresh tracker (and the extended cap below), so each
            # strategy carried its own budget and a fill could cycle
            # strategies without ever exhausting a stagnation
            # budget. The switch now counts against the SAME
            # tracker: a second strategy that repeats the stalled
            # fingerprint reaches the cap on the shared count and
            # StalledFillError fires. The attempt-cap extension
            # stays -- it is the total-work budget (#164's per-node
            # escalation), not the stagnation budget.
            attempt_cap = max(
                attempt_cap, attempt + _CONTENT_FILL_MAX_ATTEMPTS
            )
            strategy_note = (
                "Fill strategy change (system, BACKLOG #164): "
                f"this fill stalled under the {strategy_switch[0]} "
                "strategy -- the same failing payload repeated "
                "with no material change. The fill now proceeds "
                f"under the {strategy} strategy: answer in the "
                "form below, a DIFFERENT representation of the "
                "same work, not another copy of the stalled "
                "payload."
            )
        if repair_patch:
            # Campaign build #30: a rejected repair attempt is a
            # lineage fact in its own right — the patch text rides
            # the planner attempt record above; this outcome
            # record carries its disposition (and, for a payload
            # that wrongly returned whole content, whether that
            # content was byte-identical to the file as it stood).
            record_fill_outcome(
                phase=attempt_phase,
                attempt=attempt,
                node_id=node.id,
                target=target,
                intent=intent,
                outcome="rejected",
                candidate_inputs=candidate_inputs,
                existing_source=existing_source,
                errors=last_errors,
            )
        # BACKLOG #157: cumulative defect memory -- this
        # attempt's defects join every earlier attempt's,
        # deduplicated, and the retry prompt carries the whole
        # set: a defect fixed in an earlier attempt must stay
        # fixed. Run 3 at 65e6feb traded the urlopen gap for the
        # HEAD gap and back because attempt N's prompt named
        # only attempt N-1's defects (listed twice, even --
        # the probe reports a gap per call site).
        for error in last_errors:
            if error not in seen_errors:
                seen_errors.append(error)
        if last_defects:
            errors_block = "\n\n" + (
                _repair_patch_shape_repair_block(last_defects)
                if repair_patch and strategy == "edits"
                else _fill_shape_repair_block(
                    shape_mode,
                    last_defects,
                    truncation_level=(
                        truncation_count if attempt_truncated else 0
                    ),
                )
            )
            errors_block += (
                "\n\nALL defects seen so far in this fill, "
                "deduplicated \u2014 fix every one, and do not "
                "reintroduce a defect an earlier attempt already "
                "fixed:\n"
                + "\n".join(f"  - {error}" for error in seen_errors)
            )
        else:
            errors_block = (
                "\n\nYour previous payload for this node was REJECTED:\n"
                + "\n".join(f"  - {error}" for error in seen_errors)
                + "\nThe defects above are ALL defects seen so far "
                "in this fill, deduplicated \u2014 fix every one, "
                "and do not reintroduce a defect an earlier "
                "attempt already fixed."
                + "\nReturn a corrected payload only."
            )
        if (
            anchor_retry_armed
            and not anchor_retry_used
            and not last_defects
            and _scoped_edit_not_found(last_errors)
        ):
            # Anchor retry (2026-11-29): the miss may be
            # staleness, not a miscopy — re-read the target
            # as validation judges it, and when it truly
            # moved, spend the one retry with the current
            # content in the prompt. The cap extends only
            # when the miss spent the last budgeted attempt,
            # so the retry is exactly one and never eats
            # another failure's budget.
            refreshed = _current_target_source(
                target, prior_dicts, repo_root
            )
            if refreshed is not None and refreshed != existing_source:
                anchor_retry_used = True
                anchor_note_pending = True
                attempt_cap = max(attempt_cap, attempt + 1)
                existing_source = refreshed
                existing_block = (
                    f"\n\nCurrent content of {target} (the file as it "
                    f"stands before this node):\n{existing_source}"
                )
                errors_block = (
                    "\n\n" + _anchor_retry_note(target) + errors_block
                )
        if strategy_note:
            # BACKLOG #164 (A-2): the strategy-change directive
            # rides every later attempt of this fill (the errors
            # block is rebuilt per attempt above, so the note is
            # re-appended here at the loop's foot).
            errors_block += "\n\n" + strategy_note
    # Campaign build #29: the fill's terminal failure is a lineage
    # fact too — the node was planned and scheduled, and its fill
    # produced nothing acceptable in the attempts it was given.
    record_fill_outcome(
        phase=attempt_phase,
        attempt=attempt,
        node_id=node.id,
        target=target,
        intent=intent,
        outcome="failed",
        errors=last_errors,
    )
    raise LLMResponseError(
        f"Content fill for planner node '{node.id}' (target "
        f"{target!r}, intent {intent!r}) failed after "
        f"{attempt} attempts. Last errors: "
        + "; ".join(last_errors)
    )


def _standing_source_for(
    target: str,
    prior_dicts: list[dict[str, Any]],
    root: Path,
) -> str | None:
    """The content ``target`` stands at, given a plan's earlier writes.

    The last earlier node dict that wrote ``target`` with string
    content wins; otherwise the file on disk; otherwise None.
    This is the lookup _fill_plan_contents has always done inline
    for a node being filled (campaign build #31 factors it out so
    the pre-filled branch can ask the same question of a node that
    arrived carrying its content).
    """
    source: str | None = None
    for prior in prior_dicts:
        prior_inputs = prior.get("inputs") or {}
        prior_target = prior_inputs.get("file_path") or prior_inputs.get(
            "path"
        )
        if prior_target == target and isinstance(
            prior_inputs.get("content"), str
        ):
            source = prior_inputs["content"]
    if source is None:
        try:
            source = _resolve_plan_target(target, root).read_text(
                encoding="utf-8"
            )
        except OSError:
            source = None
    return source


def _prefilled_reroute_standing(
    node: PlanNode,
    prior_dicts: list[dict[str, Any]],
    root: Path,
    attempt_phase: str,
) -> str | None:
    """The standing source when ``node`` is a rerouted pre-fill, else None.

    Campaign build #31: a node that arrived carrying its content
    (the legacy single-shot shape) is rerouted through the fill
    path when build #30's repair predicate holds for it and the
    carried content is byte-identical to the file as it stands —
    such a node has not repaired anything, and the patch-form /
    no-change discipline of a repair fill is exactly what it must
    meet. The declared intent defaults to "whole_file" when the
    node declares none: a carried content string IS a whole-file
    payload, whatever the (absent) declaration says. Changed
    pre-filled content is not rerouted — it was judged whole at
    the skeleton phase and stands as before.
    """
    inputs = node.inputs or {}
    content = inputs.get("content")
    if not isinstance(content, str):
        return None
    declared = inputs.get("content_intent")
    intent = (
        str(declared)
        if isinstance(declared, str) and declared.strip()
        else "whole_file"
    )
    target = _node_write_target(node) or ""
    standing = _standing_source_for(target, prior_dicts, root)
    if standing is None or content != standing:
        return None
    if not _is_repair_patch_fill(node, intent, standing, attempt_phase):
        return None
    return standing


def _fill_node_payload_atomic(node, intent, **kwargs):
    """One chunk turn, with chunked atomicity when armed.

    Flag off, this is _fill_node_payload unchanged. Flag on, a
    chunk failure is re-raised as ChunkedEmissionError: the
    caller (_fill_plan_contents) returns nothing, the chunks
    already filled in this call are discarded with its local
    state, and plan_task_intent records a FAILED plan with
    zero nodes — the plan is never partially applied. The
    failed plan survives only as its attempt records.
    """
    try:
        return _fill_node_payload(node, intent, **kwargs)
    except LLMResponseError as exc:
        if _chunked_emission_enabled():
            raise ChunkedEmissionError(
                "chunked emission aborted \u2014 the plan is not "
                f"applied: chunk for node {node.id!r} failed: {exc}"
            ) from exc
        raise


def _fill_plan_contents(
    nodes: list[PlanNode],
    *,
    settings: LLMSettings | None,
    goal_text: str | None,
    repo_root: str | Path | None,
    clauses: list[dict[str, Any]] | None,
    spec_section: str,
    inventory_section: str,
    attempt_phase: str = "content_fill",
) -> tuple[list[dict[str, Any]], dict[str, int], list[str], list[str]] | None:
    """Phase 2: fill every content-less write node of a skeleton.

    Returns None when no node needs filling and no pre-filled
    node needs rerouting (the plan was emitted pre-filled, the
    legacy single-shot shape — assembly is then unnecessary and
    the skeleton nodes stand as accepted). Otherwise returns
    (filled raw node dicts for assembly, per-node content
    attempt counts, pre-filled node ids, rerouted node ids).
    Nodes fill in skeleton (topological) order, so an edit node
    sees the filled content of every earlier write to its target.

    Campaign build #31: a pre-filled node that build #30's
    repair predicate convicts — a re-plan repair node whose
    carried content is byte-identical to the file as it stands
    (see _prefilled_reroute_standing) — does NOT stand as
    pre-filled: it is rerouted through the fill below, where the
    patch form and the no-change failed-attempt rule apply, and
    its id is returned among the rerouted ids so the caller's
    emission record says so. Changed pre-filled content, and
    every pre-filled node of an initial plan, stand exactly as
    before.

    Campaign build #9: this helper is the ONE fill implementation
    for both planning calls — plan_task_intent (initial plans) and
    replan_from_brief (repair deltas) — parameterized only by
    ``attempt_phase``, the persistence label its per-node attempts
    are recorded under. There is no second fill path for the
    re-plan to drift from.
    """
    effective = _content_fill_settings(settings)
    # Chunked emission (2026-11-29, flag-gated): the manifest
    # is judged BEFORE any payload turn runs — file list and
    # intent only, no payloads (see chunked_emission.py). A
    # manifest error aborts the plan whole, before a single
    # chunk is spent.
    chunked = _chunked_emission_enabled()
    if chunked:
        manifest_errors = _validate_plan_manifest(
            _build_plan_manifest(nodes)
        )
        if manifest_errors:
            raise ChunkedEmissionError(
                "chunked emission aborted \u2014 the plan is not "
                "applied: " + "; ".join(manifest_errors)
            )
    skeleton_json = json.dumps(
        [
            {
                "id": node.id,
                "objective": node.objective,
                "depends_on": list(node.depends_on or []),
                "assigned_claw": node.assigned_claw,
                "inputs": {
                    key: value
                    for key, value in (node.inputs or {}).items()
                    if key != "content"
                },
            }
            for node in nodes
        ]
    )
    filled_dicts: list[dict[str, Any]] = []
    attempts: dict[str, int] = {}
    prefilled: list[str] = []
    rerouted: list[str] = []
    root = resolve_repo_root(repo_root)
    # Campaign build #20: the whole skeleton's written paths travel
    # with each fill, so the per-node validation judges the plan
    # the node belongs to (the duplicate_code new-package
    # exemption reads them — a package's __init__ node may fill
    # after the module it licenses).
    plan_written: set[str] = set()
    for skeleton_node in nodes:
        plan_written.update(_node_written_paths(skeleton_node))
    for node in nodes:
        raw = node.model_dump(mode="json")
        if (node.assigned_claw or "") not in ("scaffold", "file_writer"):
            filled_dicts.append(raw)
            continue
        inputs = node.inputs or {}
        if isinstance(inputs.get("content"), str):
            # Campaign build #31: a pre-filled REPAIR node whose
            # content is byte-identical to the file as it stands
            # has not repaired anything — it is rerouted through
            # the fill below (patch form; a no-change attempt
            # fails) instead of standing as pre-filled. Changed
            # pre-filled content stands exactly as before: it was
            # judged whole at the skeleton phase.
            if (
                _prefilled_reroute_standing(
                    node, filled_dicts, root, attempt_phase
                )
                is None
                and not chunked
            ):
                raw_inputs = dict(raw.get("inputs") or {})
                raw_inputs.pop("content_intent", None)
                raw["inputs"] = raw_inputs
                prefilled.append(node.id)
                filled_dicts.append(raw)
                continue
            rerouted.append(node.id)
            # The fill builds its candidate from the node's own
            # dict and updates the inputs with the fill's fields,
            # so the carried payload must go: the rerouted node is
            # presented to the fill exactly as a content-less
            # skeleton node would be.
            fill_inputs = dict(inputs)
            fill_inputs.pop("content", None)
            fill_inputs.pop("edits", None)
            node = node.model_copy(update={"inputs": fill_inputs})
            declared = inputs.get("content_intent")
            intent = (
                str(declared)
                if isinstance(declared, str) and declared.strip()
                else "whole_file"
            )
            target = _node_write_target(node) or ""
        else:
            intent = str(inputs.get("content_intent"))
            target = _node_write_target(node) or ""
        existing_source: str | None = None
        if intent in ("edit", "whole_file"):
            existing_source = _standing_source_for(
                target, filled_dicts, root
            )
        candidate, used = _fill_node_payload_atomic(
            node,
            intent,
            settings=effective,
            skeleton_json=skeleton_json,
            obligations=_node_clause_obligations(node, clauses),
            spec_section=spec_section,
            inventory_section=inventory_section,
            existing_source=existing_source,
            prior_dicts=filled_dicts,
            repo_root=repo_root,
            goal_text=goal_text,
            attempt_phase=attempt_phase,
            plan_written=plan_written,
            clauses=clauses,
        )
        attempts[node.id] = used
        filled_dicts.append(candidate)
    if not attempts:
        # Nothing was filled and nothing was rerouted: the plan
        # was emitted fully pre-filled (or carries no write nodes
        # at all) — the caller's signal to skip assembly, exactly
        # what the pre-build-#31 early return said.
        return None
    return filled_dicts, attempts, prefilled, rerouted


def _direct_repair_node_id(defect_id: str) -> str:
    """The attempt-record node id for one direct-repair obligation."""
    return f"direct-repair:{defect_id}"


def _direct_repair_no_change_error(
    defect_id: str,
    record: dict[str, Any],
    target: str,
    family_failures: list[dict[str, Any]] | None = None,
) -> str:
    """The failed-attempt sentence for a no-change obligation patch.

    Build #30's _repair_no_change_error restates the node's
    obligation; an obligation's restatement is the probe record
    itself — the measured failure the patch exists to move.
    Build #33: a family obligation's restatement is the family's
    failing records, all of them — the whole measured set the
    patch exists to move.
    """
    if family_failures and len(family_failures) > 1:
        measured = "; ".join(
            f"defect {entry.get('defect_id')} — "
            f"{entry.get('detail') or 'the probe failed with no detail'}"
            for entry in family_failures
        )
        return (
            "the repair patch left "
            f"{target} byte-for-byte unchanged, but this repair "
            "obligation exists because the file as it stands was "
            f"MEASURED failing: {measured} "
            "A patch that changes nothing cannot fix a measured "
            "failure; the attempt FAILS. Return edits that change "
            "the code the failures name."
        )
    return (
        "the repair patch left "
        f"{target} byte-for-byte unchanged, but this repair "
        "obligation exists because the file as it stands was "
        f"MEASURED failing: defect {defect_id} — "
        f"{record.get('detail') or 'the probe failed with no detail'} "
        "A patch that changes nothing cannot fix a measured "
        "failure; the attempt FAILS. Return edits that change "
        "the code the failure names."
    )


def _direct_repair_family_scope(
    scope: list[dict[str, Any]] | None,
    *,
    defect_id: str,
    record: dict[str, Any],
    target: str,
) -> list[dict[str, Any]] | None:
    """The effective family scope an obligation renders (build #33).

    The loop's enumeration, normalized at the seam: entries are
    confined to the obligation's own target file, and the headline
    defect is guaranteed present among the failing entries (the
    loop builds the scope from the same run's records, so it
    always is; the guarantee keeps the prompt honest if a caller
    hands a partial scope). Returns None when the effective scope
    holds at most one measurement — a singleton renders build
    #32's single-defect prompt, byte-identically.
    """
    if not scope:
        return None
    entries = [
        dict(entry)
        for entry in scope
        if isinstance(entry, dict) and entry.get("file") == target
    ]
    if not any(
        entry.get("defect_id") == defect_id and not entry.get("ok")
        for entry in entries
    ):
        entries.insert(
            0,
            {
                "defect_id": defect_id,
                "clause_id": record.get("clause_id"),
                "probe": record.get("probe"),
                "flow": record.get("flow"),
                "ok": False,
                "detail": record.get("detail") or "",
                "file": target,
            },
        )
    if len(entries) <= 1:
        return None
    return entries


def _direct_repair_coherence_errors(
    target: str, new_content: str, repo_root: str | Path
) -> list[str]:
    """Module-contract coherence for one direct-repair result (#124C).

    The repair paths were the one validator bypass: a scoped edit
    could plant an import of a name the source module does not
    define (r2-02: ``_handle_store_error`` imported from a server
    defining only ``main``/``make_server``), and the validated
    re-plan path then fatally rejected its own repairs poison.
    Judge the post-edit content here: every from-import naming a
    project module resolvable under ``repo_root`` must name only
    names that module defines (its on-disk content, or the edited
    content itself for a self-import). Unresolvable / external
    modules are never judged, mirroring fill grounding.
    """
    try:
        tree = ast.parse(new_content)
    except (SyntaxError, ValueError):
        return []
    root_path = Path(repo_root)
    errors: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom) or not node.module:
            continue
        parts = node.module.split(".")
        candidate = root_path.joinpath(*parts).with_suffix(".py")
        init_candidate = root_path.joinpath(*parts, "__init__.py")
        source: str | None = None
        rel: str | None = None
        for cand in (candidate, init_candidate):
            try:
                rel = str(cand.relative_to(root_path))
            except ValueError:
                continue
            if rel == target:
                source = new_content
                break
            try:
                if cand.is_file():
                    source = cand.read_text(encoding="utf-8", errors="replace")
                    break
            except OSError:
                continue
        if source is None:
            continue
        defined = _content_defined_names(source)
        for alias in node.names:
            if alias.name != "*" and alias.name not in defined:
                errors.append(
                    f"the repair patch makes {target} import "
                    f"'{alias.name}' from '{rel}', but that module "
                    f"does not define it (defines: "
                    f"{', '.join(sorted(defined))}) -- a direct "
                    "repair may not plant an undeclared cross-module "
                    "import the module contract does not carry"
                )
    return errors


def _direct_repair_edits(
    fields: dict[str, Any],
) -> tuple[list[ScopedEdit] | None, list[str]]:
    """Validate a direct-repair payload's edits list.

    The payload shape (_fill_payload_shape, scoped_edits intent)
    already guarantees an "edits" key when it passes; the entries
    themselves are judged here, in the build #8/#30 sentence
    style, so a malformed entry is a shape failure the retry
    block can teach against.
    """
    raw = fields.get("edits")
    if not isinstance(raw, list) or not raw:
        return None, [
            'the payload\'s "edits" must be a non-empty list of '
            '{"search", "replace"} objects'
        ]
    edits: list[ScopedEdit] = []
    defects: list[str] = []
    for index, entry in enumerate(raw):
        if not isinstance(entry, dict):
            defects.append(
                f"edits[{index}] is not an object with \"search\" "
                "and \"replace\" string fields"
            )
            continue
        search = entry.get("search")
        replace = entry.get("replace")
        if not isinstance(search, str) or not isinstance(replace, str):
            defects.append(
                f"edits[{index}] must carry \"search\" and "
                "\"replace\" as strings"
            )
            continue
        edits.append(ScopedEdit(search=search, replace=replace))
    if defects:
        return None, defects
    return edits, []


def _direct_repair_prompt(
    *,
    defect_id: str,
    record: dict[str, Any],
    target: str,
    standing: str,
    goal_text: str | None,
    errors_block: str,
    scope: list[dict[str, Any]] | None = None,
) -> str:
    """One obligation attempt's prompt: defect + standing file.

    The battery's direct-repair condition, verbatim in structure:
    the goal for context, the diagnosed defect with its measured
    evidence, the file as it stands, and build #30's patch-form
    instruction. No plan, no skeleton, no other defects.

    Build #33: when the obligation carries a family scope (the
    defect's whole repair family, enumerated by the loop), the
    prompt names every failing member as a co-defect and renders
    the SCOPE block — every measurement of the family, passing
    ones included — as simultaneous constraints on the shared
    handling. With no scope (or a singleton), the prompt is
    build #32's, byte for byte.
    """
    family = scope if scope and len(scope) > 1 else None
    failing = (
        [entry for entry in family if not entry.get("ok")]
        if family
        else []
    )
    if family:
        lines = [
            f"DIRECT REPAIR — diagnosed defects in {target} "
            "sharing one measured behavior.",
            "",
        ]
    else:
        lines = [
            f"DIRECT REPAIR — one diagnosed defect in {target}.",
            "",
        ]
    if goal_text:
        lines += [f"Goal: {goal_text}", ""]
    if family:
        lines += [
            "The contract probes measured these defects in the "
            "file as it stands — one family of measurements of a "
            "single shared behavior:",
        ]
        for entry in failing:
            lines += [
                f"  defect: {entry.get('defect_id')}",
                f"  clause: {entry.get('clause_id') or ''}",
                f"  probe: {entry.get('probe') or ''} / flow: "
                f"{entry.get('flow') or ''}",
                f"  measured failure: {entry.get('detail') or ''}",
            ]
        lines += [
            "",
            "SCOPE — the complete measurement set for this "
            "behavior. The probe took every measurement below in "
            "one run, in this order, against the same code (and, "
            "for a live probe, against server state the earlier "
            "flows built for the later ones). They are "
            "simultaneous constraints on the code the family "
            "shares:",
        ]
        for entry in family:
            label = entry.get("flow") or "(the probe record)"
            if entry.get("ok"):
                lines.append(
                    f"  PASSING  flow {label} — "
                    f"{entry.get('detail') or ''}"
                )
            else:
                lines.append(
                    f"  FAILING  flow {label} — "
                    "one of the defects above"
                )
        lines += [
            "Repair the shared handling so every FAILING "
            "measurement passes and every PASSING one stays "
            "passing. A patch that turns one failing measurement "
            "green by turning a passing one red has not repaired "
            "this behavior — the repaired tree is judged on the "
            "whole set at once.",
            "",
            f"Current content of {target} (the file as it stands):",
            standing,
            "",
        ]
    else:
        lines += [
            "The contract probes measured this defect in the file as "
            "it stands:",
            f"  defect: {defect_id}",
            f"  clause: {record.get('clause_id') or ''}",
            f"  probe: {record.get('probe') or ''} / flow: "
            f"{record.get('flow') or ''}",
            f"  measured failure: {record.get('detail') or ''}",
            "",
            f"Current content of {target} (the file as it stands):",
            standing,
            "",
        ]
    if errors_block:
        lines += [errors_block, ""]
    lines += [
        "REPAIR — this call exists to fix the diagnosed "
        + ("defects " if family else "defect ")
        + "above in the file as it stands (its current content is "
        "given above). Return "
        '{"edits": [{"search": "<text copied exactly from the '
        'current file>", "replace": "<the new text>"}]} — '
        "targeted scoped edits that fix the defect. Every search "
        "text must be copied character-for-character from the "
        "current file and occur exactly once in it; widen a "
        "search text with more surrounding lines until it is "
        "unique. Do NOT return the whole file. An edit whose "
        '"replace" is identical to its "search" declares that '
        "text needs no change; on a repair call such a "
        "declaration is NOT accepted — the file as it stands is "
        "the file that fails, and a payload that changes nothing "
        "FAILS this repair.",
        "JSON Output:",
    ]
    return "\n".join(lines)


def _direct_repair_apply_retry_block(
    defects: list[str],
    *,
    defect_id: str,
    record: dict[str, Any],
    target: str,
) -> str:
    """The retry block after an obligation patch failed to apply.

    Shape failures reuse build #30's schema block; an apply
    failure (search text absent or ambiguous, an unparseable
    result, a no-change patch) is answered with the failure
    itself plus, for the no-change case, the obligation
    restated — the escalated-retry discipline of the fill path.
    """
    lines = [
        "Your previous repair attempt was REJECTED — it did not "
        "repair the file:",
        *(f"  - {defect}" for defect in defects),
        "",
        "Return a corrected payload only: "
        '{"edits": [{"search": "<text copied exactly from the '
        'current file>", "replace": "<the new text>"}]}. Every '
        "search text must be copied character-for-character from "
        "the current file above and occur exactly once in it; "
        "widen a search text with more surrounding lines until "
        "it is unique.",
    ]
    return "\n".join(lines)


def _direct_repair_flip_errors(
    flips: list[dict[str, Any]], target: str
) -> list[str]:
    """The failed-attempt sentences for a re-probe flip (build #34).

    The patch applied, but the post-patch re-probe found it
    regressed measurement(s) that were passing on the standing
    tree — the attempt is refused, and the flips are named, one
    sentence each, so the retry aims at the regression as well
    as the defect. A repair that breaks passing behavior is a
    failed attempt exactly as a patch that changes nothing is.
    """
    errors = [
        "the repair patch applied, but the post-patch re-probe "
        "refused it: it regressed measurement(s) that were "
        f"passing on {target} before the patch:"
    ]
    for entry in flips:
        errors.append(
            f"  - regressed: defect {entry.get('defect_id')} — "
            f"{entry.get('detail') or 'the measurement now fails'}"
        )
    errors.append(
        "Return edits that fix the defect AND keep every "
        "regressed measurement passing."
    )
    return errors


def execute_direct_repair_obligation(
    *,
    defect_id: str,
    record: dict[str, Any],
    target: str,
    repo_root: str | Path,
    goal_text: str | None,
    settings: LLMSettings | None = None,
    scope: list[dict[str, Any]] | None = None,
    reprobe: Callable[[], list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Execute one direct repair obligation (campaign build #32).

    One diagnosed defect, one file, patch form only: the model
    receives the standing file content and the defect's probe
    record and answers with scoped edits, applied through
    apply_scoped_edits — build #30's machinery, driven without
    the planner. A patch that does not apply, does not parse, or
    changes nothing is a failed attempt; retries carry the
    failure and are bounded by _CONTENT_FILL_MAX_ATTEMPTS. On
    success the patched content is WRITTEN to the live file (the
    loop snapshots and re-verifies it as a candidate version);
    the outcome dict reports every attempt. Never raises: an
    internal failure is a declined outcome, recorded like any
    other (the repair seams' contract with the loop).

    Build #33: ``scope`` is the defect's repair family as the
    loop enumerated it (contract_clauses.repair_family_scope) —
    every measurement of the shared behavior, passing ones
    included. A multi-measurement scope renders the family form
    of the prompt and is reported on the outcome ("family",
    "scope"); a singleton or absent scope is build #32 exactly.

    Build #34: ``reprobe``, when the loop supplies it, is called
    after an applied patch is written and before the attempt is
    accepted. It re-runs the standing measurement set against
    the patched tree and returns the flips — measurements that
    were passing and now fail (contract_clauses.probe_flips).
    A flip makes the attempt a FAILED one: the standing bytes
    are restored, the flips are named in the retry block and on
    the outcome ("reprobe_flips"), and the obligation retries
    inside the same budget. No hook, no re-probe — build #33
    exactly.
    """
    outcome: dict[str, Any] = {
        "defect_id": defect_id,
        "clause_id": record.get("clause_id"),
        "probe": record.get("probe"),
        "flow": record.get("flow"),
        "target": target,
        "source": "direct",
        "status": "declined",
        "reason": None,
        "detail": "",
        "attempts": [],
        "changed": False,
        "before_sha256": None,
        "after_sha256": None,
    }
    try:
        _execute_direct_repair_obligation(
            defect_id=defect_id,
            record=record,
            target=target,
            repo_root=repo_root,
            goal_text=goal_text,
            settings=settings,
            outcome=outcome,
            scope=scope,
            reprobe=reprobe,
        )
    except Exception as exc:  # noqa: BLE001 — a seam never fails a run
        if outcome["status"] == "declined" and outcome["reason"] is None:
            outcome["reason"] = "internal_error"
            outcome["detail"] = (
                f"{type(exc).__name__}: {exc}"[:300]
            )
    return outcome


def _execute_direct_repair_obligation(
    *,
    defect_id: str,
    record: dict[str, Any],
    target: str,
    repo_root: str | Path,
    goal_text: str | None,
    settings: LLMSettings | None,
    outcome: dict[str, Any],
    scope: list[dict[str, Any]] | None = None,
    reprobe: Callable[[], list[dict[str, Any]]] | None = None,
) -> None:
    root = Path(repo_root)
    node_id = _direct_repair_node_id(defect_id)
    # Build #33: the effective family scope (None = build #32's
    # single-defect form). The outcome reports what the model
    # was actually shown, so the lineage can judge the repair
    # against the scope it was given.
    effective_scope = _direct_repair_family_scope(
        scope, defect_id=defect_id, record=record, target=target
    )
    family_failures = (
        [entry for entry in effective_scope if not entry.get("ok")]
        if effective_scope
        else None
    )
    if effective_scope is not None:
        outcome["family"] = sorted(
            entry.get("defect_id") for entry in family_failures or []
        )
        outcome["scope"] = effective_scope
    try:
        resolved_root = root.resolve()
        resolved = (root / target).resolve()
    except OSError as exc:
        outcome["reason"] = "target_unresolvable"
        outcome["detail"] = f"{type(exc).__name__}: {exc}"[:300]
        return
    if resolved != resolved_root and resolved_root not in resolved.parents:
        outcome["reason"] = "target_outside_root"
        outcome["detail"] = (
            f"the implicated file {target} resolves outside the "
            "repository root; a direct repair never writes there"
        )
        return
    if not resolved.is_file():
        # Run-347 slice (2027-01-02): a missing declared file the
        # plan itself was to create gets a deterministic direct
        # repair attempt here -- before any planner re-plan and
        # before the verdict seam can fail on its absence. Only
        # contract-pinned content is written (see
        # contract_clauses.deterministic_declared_file_content);
        # anything else falls through to target_unreadable below.
        content = deterministic_declared_file_content(target, root)
        if content is not None:
            try:
                resolved.parent.mkdir(parents=True, exist_ok=True)
                resolved.write_text(content, encoding="utf-8")
            except OSError as exc:
                outcome["reason"] = "target_unwritable"
                outcome["detail"] = f"{type(exc).__name__}: {exc}"[:300]
                return
            after_sha = hashlib.sha256(content.encode("utf-8")).hexdigest()
            outcome["attempts"].append(
                {
                    "attempt": 1,
                    "form": "deterministic_declared_files",
                    "outcome": "accepted",
                    "errors": [],
                    "result_sha256": after_sha,
                }
            )
            outcome["status"] = "patched"
            outcome["changed"] = True
            outcome["before_sha256"] = None
            outcome["after_sha256"] = after_sha
            outcome["detail"] = (
                "missing declared file created with deterministic "
                "contract-pinned content; the candidate is the "
                "probes' to judge"
            )
            return
    try:
        standing = resolved.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        outcome["reason"] = "target_unreadable"
        outcome["detail"] = f"{type(exc).__name__}: {exc}"[:300]
        return
    outcome["before_sha256"] = hashlib.sha256(
        standing.encode("utf-8")
    ).hexdigest()
    effective = _content_fill_settings(settings or LLMSettings.from_env())
    errors_block = ""
    for attempt in range(1, _CONTENT_FILL_MAX_ATTEMPTS + 1):
        prompt = _direct_repair_prompt(
            defect_id=defect_id,
            record=record,
            target=target,
            standing=standing,
            goal_text=goal_text,
            errors_block=errors_block,
            scope=effective_scope,
        )
        record_fill_prompt(
            phase="direct_repair",
            attempt=attempt,
            node_id=node_id,
            target=target,
            intent="scoped_edits",
            prompt=prompt,
            system_prompt=_CONTENT_FILL_SYSTEM_PROMPT,
            existing_source=standing,
        )
        response_text = sanitize_llm_output(
            call_llm(_CONTENT_FILL_SYSTEM_PROMPT, prompt, settings=effective)
        )
        defects: list[str] = []
        shape_failure = False
        fields: dict[str, Any] = {}
        payload: dict[str, Any] | None = None
        try:
            payload = parse_json_object(response_text)
        except Exception as exc:  # noqa: BLE001 — a rejection, not a crash
            defects = [f"your previous payload was not a JSON object: {exc}"]
            shape_failure = True
        edits: list[ScopedEdit] | None = None
        if payload is not None:
            fields, shape_defects = _fill_payload_shape(
                payload, "scoped_edits"
            )
            if shape_defects:
                defects = list(shape_defects)
                shape_failure = True
            elif "edits" not in fields or "anchor" in fields:
                # The shape passed an anchored payload (anchor +
                # content, the whole-replacement form); this
                # path's applier is apply_scoped_edits, so that
                # form is a shape failure here, never applied.
                # (An anchor riding alongside an edits list is
                # consumed by the shape as a form marker and
                # returns edits only — those edits are then
                # judged on whole-file uniqueness, strictly
                # stricter than the anchor's scoping.)
                defects = [
                    "your previous payload carried an anchored "
                    "edit — a direct repair accepts ONLY an "
                    '"edits" list of {"search", "replace"} pairs'
                ]
                shape_failure = True
            else:
                edits, entry_defects = _direct_repair_edits(fields)
                if entry_defects:
                    defects = entry_defects
                    shape_failure = True
        new_content: str | None = None
        if edits is not None:
            try:
                new_content = apply_scoped_edits(standing, edits)
            except ScopedEditError as exc:
                defects = [
                    f"your repair patch could not be applied "
                    f"({exc.kind}): {exc}"
                ]
                if exc.kind in ("no_op_edit", "no_change"):
                    defects.append(
                        _direct_repair_no_change_error(
                            defect_id,
                            record,
                            target,
                            family_failures=family_failures,
                        )
                    )
            if new_content is not None and target.endswith(".py"):
                syntax = python_syntax_error(new_content)
                if syntax is not None:
                    defects = [
                        f"your repair patch leaves {target} "
                        f"unparseable Python: {syntax}"
                    ]
                    new_content = None
            if new_content is not None and target.endswith(".py"):
                coherence = _direct_repair_coherence_errors(target, new_content, root)
                if coherence:
                    defects = coherence
                    new_content = None
            if new_content is not None and new_content == standing:
                # apply_scoped_edits already refuses a no-change
                # result; this net is build #30's, kept so the
                # obligation's rule does not depend on the
                # applier's internals.
                defects = [
                    _direct_repair_no_change_error(
                        defect_id,
                        record,
                        target,
                        family_failures=family_failures,
                    )
                ]
                new_content = None
        attempt_record: dict[str, Any] = {
            "attempt": attempt,
            "outcome": "rejected",
            "errors": list(defects),
            "edits_count": len(edits) if edits is not None else None,
            "result_sha256": None,
        }
        outcome["attempts"].append(attempt_record)
        if new_content is None:
            _record_planner_attempt(
                phase="direct_repair",
                attempt=attempt,
                outcome="rejected",
                response_text=response_text,
                errors=defects,
                node_id=node_id,
                target=target,
                intent="scoped_edits",
            )
            record_fill_outcome(
                phase="direct_repair",
                attempt=attempt,
                node_id=node_id,
                target=target,
                intent="scoped_edits",
                outcome="rejected",
                candidate_inputs=(
                    {"edits": fields.get("edits")} if fields else None
                ),
                existing_source=standing,
                errors=defects,
            )
            if shape_failure:
                errors_block = _repair_patch_shape_repair_block(defects)
            else:
                errors_block = _direct_repair_apply_retry_block(
                    defects,
                    defect_id=defect_id,
                    record=record,
                    target=target,
                )
            continue
        # The patch applied and parses: write it to the live
        # file. The loop snapshots the tree and re-runs the
        # probes — only that verification can call the defect
        # fixed; this function's success is a candidate, nothing
        # more.
        try:
            resolved.write_bytes(new_content.encode("utf-8"))
        except OSError as exc:
            attempt_record["errors"] = [
                f"the applied patch could not be written to "
                f"{target}: {type(exc).__name__}: {exc}"
            ]
            _record_planner_attempt(
                phase="direct_repair",
                attempt=attempt,
                outcome="rejected",
                response_text=response_text,
                errors=attempt_record["errors"],
                node_id=node_id,
                target=target,
                intent="scoped_edits",
            )
            record_fill_outcome(
                phase="direct_repair",
                attempt=attempt,
                node_id=node_id,
                target=target,
                intent="scoped_edits",
                outcome="rejected",
                candidate_inputs={"edits": fields.get("edits")},
                existing_source=standing,
                errors=attempt_record["errors"],
            )
            outcome["status"] = "exhausted"
            outcome["detail"] = (
                "the patch applied but could not be written; "
                "retrying a failing write inside the budget "
                "cannot succeed"
            )
            return
        # Campaign build #34: the post-patch re-probe. The patch
        # is on disk; before the attempt may be accepted, the
        # loop's hook re-measures the tree. A flip — a passing
        # measurement the patch turned failing — refuses the
        # attempt: restore the standing bytes, record the
        # rejection with the flips named, and spend the next
        # attempt on a patch that fixes the defect without
        # breaking what was green.
        if reprobe is not None:
            try:
                flips = [
                    dict(entry) for entry in (reprobe() or [])
                ]
            except Exception as exc:  # noqa: BLE001 — a seam
                # never fails a run; an un-runnable re-probe is
                # judged as a flip, not waved through.
                flips = [
                    {
                        "defect_id": "reprobe",
                        "detail": (
                            "the post-patch re-probe could not "
                            f"run: {type(exc).__name__}: {exc}"
                        ),
                    }
                ]
            if flips:
                try:
                    resolved.write_bytes(standing.encode("utf-8"))
                except OSError as exc:
                    attempt_record["errors"] = [
                        "the flipped patch could not be rolled "
                        f"back on {target}: "
                        f"{type(exc).__name__}: {exc}"
                    ]
                    outcome["status"] = "exhausted"
                    outcome["detail"] = (
                        "a patch that regressed a passing "
                        "measurement could not be rolled back; "
                        "the tree may hold the flipped patch"
                    )
                    return
                flip_errors = _direct_repair_flip_errors(flips, target)
                attempt_record["outcome"] = "rejected"
                attempt_record["errors"] = flip_errors
                attempt_record["flips"] = [
                    str(entry.get("defect_id")) for entry in flips
                ]
                outcome.setdefault("reprobe_flips", []).extend(flips)
                _record_planner_attempt(
                    phase="direct_repair",
                    attempt=attempt,
                    outcome="rejected",
                    response_text=response_text,
                    errors=flip_errors,
                    node_id=node_id,
                    target=target,
                    intent="scoped_edits",
                )
                record_fill_outcome(
                    phase="direct_repair",
                    attempt=attempt,
                    node_id=node_id,
                    target=target,
                    intent="scoped_edits",
                    outcome="rejected",
                    candidate_inputs={"edits": fields.get("edits")},
                    existing_source=standing,
                    errors=flip_errors,
                )
                errors_block = _direct_repair_apply_retry_block(
                    flip_errors,
                    defect_id=defect_id,
                    record=record,
                    target=target,
                )
                continue
        after_sha = hashlib.sha256(
            new_content.encode("utf-8")
        ).hexdigest()
        attempt_record["outcome"] = "accepted"
        attempt_record["errors"] = []
        attempt_record["result_sha256"] = after_sha
        _record_planner_attempt(
            phase="direct_repair",
            attempt=attempt,
            outcome="accepted",
            response_text=response_text,
            node_id=node_id,
            target=target,
            intent="scoped_edits",
        )
        record_fill_outcome(
            phase="direct_repair",
            attempt=attempt,
            node_id=node_id,
            target=target,
            intent="scoped_edits",
            outcome="accepted",
            candidate_inputs={
                "content": new_content,
                "_materialized_from": "scoped_edits",
                "edits": fields.get("edits"),
            },
            existing_source=standing,
        )
        outcome["status"] = "patched"
        outcome["changed"] = True
        outcome["after_sha256"] = after_sha
        outcome["detail"] = (
            f"patch applied on attempt {attempt}; the candidate "
            "is the probes' to judge"
        )
        return
    outcome["status"] = "exhausted"
    outcome["detail"] = (
        f"no acceptable patch in {_CONTENT_FILL_MAX_ATTEMPTS} "
        "attempts; the standing file is untouched"
    )
