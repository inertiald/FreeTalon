"""Response parsing, sanitization, normalization, and node/criterion helpers."""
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


def _validate_raw_nodes(
    raw_nodes: list[Any],
    repo_index: Any | None = None,
    goal_text: str | None = None,
    repo_root: str | Path | None = None,
) -> list[PlanNode]:
    """Validate raw node dicts, collecting per-node schema errors.

    Per-node schema errors (a missing required field, an unknown
    extra-forbidden field, a wrong field type) are collected into ONE
    numbered LLMResponseError in the same format as the collected
    validation errors in _collect_plan_errors, so the repair loop can
    fix them in one round. (Retry #7: the model invented write_file /
    execute_command node types with no objective and no assigned_claw;
    the old code raised a structural "did not match PlanNode schema"
    error that burned the whole repair budget before validation could
    name the problem.) Genuinely structural problems — bad JSON,
    duplicate ids, dependency cycles — still raise first in
    normalize_plan_nodes, as today.

    When schema errors exist, the stand-in check also runs on lenient
    views of the raw nodes (retry #13): a fake whose ids are the wrong
    type must still be named as a fake, and the rejection is cheap —
    the repair loop re-prompts for free instead of spending a repair
    round on output that was never a plan. The placeholder checks run
    on the lenient views too (retry #21): attempt 2 carried BOTH a
    placeholder heredoc and a typo ("assigned_claws"), and the
    placeholder defect never reached the repair prompt, so the model
    fixed the typo and returned the same placeholder plan. ``repo_index``/
    ``goal_text`` are the repo index and goal for the grounded-move
    sentence; ``repo_root`` is the repo root for the placeholder
    scaffold's exists-on-disk check. All three are optional
    (hand-built plans pass none of them).

    The nodes that DID validate also contribute their own per-node
    validation records (gap closure, 2026-11-20): a valid sibling's
    real defect — a banned command, an unknown claw, a placeholder
    value — was invisible until the schema round was fixed, spending
    a second repair round to surface what the first rejection
    already knew. The merge is scoped (per-node codes only,
    deduplicated, subset artifacts filtered); see
    _schema_path_merged_records.
    """
    nodes: list[PlanNode] = []
    errors: list[str] = []
    failed_positions: set[int] = set()
    for position, raw in enumerate(raw_nodes, start=1):
        if isinstance(raw, dict) and isinstance(raw.get("id"), str):
            label = f"'{raw['id']}'"
        else:
            label = f"at position {position}"
        try:
            nodes.append(PlanNode.model_validate(raw))
        except ValidationError as exc:
            failed_positions.add(position)
            errors.extend(_schema_error_text(label, err) for err in exc.errors())
    if errors:
        views = [
            view
            for view in (
                _lenient_node_view(raw, position)
                for position, raw in enumerate(raw_nodes, start=1)
            )
            if view is not None
        ]
        standin_errors = _static_standin_errors(
            views,
            index=repo_index,
            goal_text=goal_text,
        )
        standin_records = _error_records("static_standin", standin_errors)
        # Retry #21: the same masking as the stand-in check, one fix
        # later — attempt 2 carried BOTH a placeholder heredoc (step-1)
        # and a typo (step-4 "assigned_claws"), and the schema-error path
        # ran only the stand-in check, so the placeholder defect never
        # reached the repair prompt; the model fixed the typo and returned
        # the same placeholder plan, burning another round. Run the
        # placeholder checks on the lenient views too, with the same
        # dedup as _collect_plan_errors (a scaffold placeholder already
        # names the defect; the heredoc one is the same defect, not a new
        # one). The full _collect_plan_errors is deliberately NOT run
        # here: several of its errors duplicate the schema errors (an
        # unknown claw for a missing assigned_claw, a no-criteria error
        # for a missing criteria field), which would change the pinned
        # counts for the retry-#7/#11 invented-schema fixtures — the
        # placeholder/stand-in checks are the fake-naming checks that
        # belong in the schema path. The collector DOES now run on the
        # nodes that validated (gap closure, 2026-11-20) and their
        # per-node records merge in below — scoped so the duplication
        # and count objections above do not apply; see
        # _schema_path_merged_records.
        placeholder_records = _placeholder_scaffold_error_records(
            views, repo_root, index=repo_index, goal_text=goal_text
        )
        if not placeholder_records:
            placeholder_records = _error_records(
                "placeholder_bash",
                _placeholder_bash_errors(
                    views, repo_root, index=repo_index, goal_text=goal_text
                ),
            )
        all_records = (
            placeholder_records
            + standin_records
            + _error_records("node_schema", errors, stage=STAGE_SCHEMA)
        )
        all_records = all_records + _schema_path_merged_records(
            nodes,
            raw_nodes,
            failed_positions,
            repo_index,
            goal_text,
            repo_root,
            {record.message for record in all_records},
        )
        raise _numbered_rejection(
            all_records,
            cheap=bool(standin_records or placeholder_records),
            suffix=f"\n{_NODE_SHAPE_EXAMPLE}",
        )
    return nodes


_SCHEMA_PATH_MERGED_CODES = frozenset(
    {
        "unknown_claw",
        "criteria",
        "command",
        "prose_command",
        "duplicate_code",
        "heredoc_parse",
        "code_append",
        "scaffold_parse",
        "static_standin",
        "scaffold_overwrite",
        "elision",
        "placeholder_value",
        "stub_only_module",
        "sed_noop",
        "sed_ban",
        "placeholder_scaffold",
        "placeholder_stub",
        "placeholder_bash",
        "tmp_write",
        "framework",
        "wrong_location",
        "missing_target",
        "suite_criterion_command",
        "field_too_long",
        "repetition_loop",
    }
)


_CRITERION_UNWRITTEN_PATH_RE = re.compile(
    r"file_(?:exists|matches) path (.+?) is not a file this node "
    r"writes or runs"
)


def _schema_path_merged_records(
    nodes: list[PlanNode],
    raw_nodes: list[Any],
    failed_positions: set[int],
    repo_index: Any | None,
    goal_text: str | None,
    repo_root: str | Path | None,
    seen_messages: set[str],
) -> list[PlanError]:
    """The valid nodes' own defects, collected on the schema-error path.

    When one node failed schema validation, _validate_raw_nodes named
    the schema errors plus the stand-in/placeholder fakes (lenient
    views) — and nothing else, so a sibling that DID validate but
    carried a real defect was invisible until the schema round was
    fixed. The full collector now runs on the nodes that validated
    and their per-node records merge into the schema rejection.

    The merge is scoped, on the recorded retry-#21 evidence (a naive
    merge duplicates the schema errors and moves the pinned
    retry-#7/#11 counts): (a) only per-node codes merge — plan-level
    records are computed against the whole plan and misfire on a
    subset; (b) a record whose message already appears (the
    lenient-view stand-in/placeholder records) is dropped; (c) a
    criteria record blaming a valid node for a file-criterion path a
    schema-BROKEN sibling demonstrably writes is an artifact of the
    subset view and is dropped — fixing the broken node's schema
    restores the credit. When no node validated there is nothing to
    merge, so the pinned all-broken fixtures are untouched. A
    collector failure falls back to no merge: enrichment must never
    mask the schema rejection. The cheap flag is the caller's and is
    unchanged — it is computed from the stand-in/placeholder records
    exactly as before.
    """
    if not nodes:
        return []
    try:
        records, _cheap = _collect_plan_error_records(
            nodes,
            repo_root,
            goal_text,
            None,
            index=repo_index,
            plan_context="enrichment",
        )
    except Exception:
        return []
    broken_written: set[str] = set()
    for position, raw in enumerate(raw_nodes, start=1):
        if position not in failed_positions:
            continue
        view = _lenient_node_view(raw, position)
        if view is not None:
            broken_written.update(_node_written_paths(view))
    merged: list[PlanError] = []
    for record in records:
        if record.code not in _SCHEMA_PATH_MERGED_CODES:
            continue
        if record.message in seen_messages:
            continue
        if record.code == "criteria" and broken_written:
            match = _CRITERION_UNWRITTEN_PATH_RE.search(record.message)
            if match is not None:
                try:
                    claimed = ast.literal_eval(match.group(1))
                except (SyntaxError, ValueError):
                    claimed = None
                if isinstance(claimed, str) and any(
                    _same_path(claimed, target) for target in broken_written
                ):
                    continue
        seen_messages.add(record.message)
        merged.append(record)
    return merged


def _coerce_nodes(
    nodes: list[PlanNode] | list[dict[str, Any]],
    repo_index: Any | None = None,
    goal_text: str | None = None,
    repo_root: str | Path | None = None,
) -> list[PlanNode]:
    if nodes and isinstance(nodes[0], PlanNode):
        return list(nodes)
    return _validate_raw_nodes(
        list(nodes), repo_index=repo_index, goal_text=goal_text, repo_root=repo_root
    )


def _unknown_dependency_error(
    node: PlanNode, node_map: dict[str, PlanNode], dependency: str
) -> str:
    """One unknown depends_on entry as a plain sentence naming the fix.

    The error names the bad value, the node ids that exist in this plan,
    and -- when the value is an output name of some node -- which node
    produces it and the id to depend on instead. Retry #10 attempt 3
    depended on "endpoint_implemented" (an output of step_1) and
    "tests_written" (an output of step_2); the bare raise said only
    "unknown node", so the model never learned the fix.
    """
    producers = [
        other.id
        for other in node_map.values()
        if dependency in (other.outputs or [])
    ]
    hint = ""
    if producers:
        hint = (
            f" '{dependency}' is an output of node '{producers[0]}' — "
            f"depend on '{producers[0]}' (the node id), not on its output name."
        )
    return (
        f"Planner node '{node.id}' depends on unknown node '{dependency}' — "
        f"'depends_on' lists node ids only, never output names."
        f"{hint} The nodes in this plan are: "
        f"{', '.join(sorted(node_map))}."
    )


def _structural_rejection(
    structural: PlanError,
    nodes: list[PlanNode],
    repo_root: str | Path | None,
    goal_text: str | None,
    workspace: str | None,
    repo_index: Any | None,
) -> LLMResponseError:
    """A structural rejection, enriched with the plan's content errors.

    Duplicate ids, a self-dependency, and a dependency cycle raise in
    normalize_plan_nodes before _collect_plan_errors can run, so a
    plan carrying BOTH a structural defect and a stand-in/placeholder
    fake was rejected for the structure alone — the repair round
    fixed the structure and returned the same fake (the masking
    family; retry #15 fixed exactly this for unknown dependencies in
    the same function, and this helper gives the other three raises
    the same treatment). When the collected content records are
    non-empty, the rejection is the numbered form with the structural
    record first; when they are empty, the bare structural rejection
    is returned unchanged. A failure inside the enrichment falls
    back to the bare rejection — enrichment must never mask the
    structural error with a crash. (_ancestor_node_ids is
    visited-set based, so the collector is safe on the cyclic plans
    this helper exists for.)
    """
    try:
        records, _cheap = _collect_plan_error_records(
            nodes,
            repo_root,
            goal_text,
            workspace,
            index=repo_index,
            plan_context="enrichment",
        )
    except Exception:
        records = []
    if not records:
        return _attach_plan_errors(
            LLMResponseError(structural.message), [structural]
        )
    return _numbered_rejection([structural] + records)


def normalize_plan_nodes(
    nodes: list[PlanNode] | list[dict[str, Any]],
    repo_index: Any | None = None,
    goal_text: str | None = None,
    repo_root: str | Path | None = None,
    workspace: str | None = None,
    id_labels: dict[str, str] | None = None,
) -> list[PlanNode]:
    """Validate a DAG, topologically order it, and assign deterministic node ids.

    ``repo_index``/``goal_text`` are threaded to the schema check so a
    fake with wrong-typed ids is named as a fake (retry #13); both
    optional (hand-built plans pass neither). ``repo_root``/``workspace``
    are threaded to the dependency check so the unknown-dependency
    rejection can also name the other validation errors (retry #15);
    both optional. ``repo_root`` is also threaded to the schema check so
    a placeholder defect is named alongside a schema error (retry #21). ``id_labels`` is an optional out-parameter: when
    given, it is filled with {normalized_id: original_id} so a caller
    can name the model's own ids in a rejection (retry #17: the
    placeholder error named 'node-1' while the plan's id was
    'step-1').
    """
    nodes = _coerce_nodes(
        nodes, repo_index=repo_index, goal_text=goal_text, repo_root=repo_root
    )
    if not nodes:
        # Cheap rejection (retry #12): an empty plan is a degenerate
        # output, not a plan that needs a repair round to fix.
        raise _attach_plan_errors(
            EmptyPlanError("Planner response must include at least one plan node."),
            [
                PlanError(
                    code="empty_plan",
                    message="Planner response must include at least one plan node.",
                    stage=STAGE_SCHEMA,
                )
            ],
        )

    node_map = {node.id: node for node in nodes}
    if len(node_map) != len(nodes):
        raise _structural_rejection(
            PlanError(
                code="duplicate_node_ids",
                message="Planner response contained duplicate node ids.",
                stage=STAGE_SCHEMA,
            ),
            nodes,
            repo_root,
            goal_text,
            workspace,
            repo_index,
        )

    # Unknown dependencies are a repairable rejection, not a structural
    # raise: retry #10 attempt 3 put output names ("endpoint_implemented",
    # "tests_written") in depends_on, and the bare raise never showed the
    # model the shape or the available node ids, so the repair budget died
    # on the same error. Collect every unknown dependency into ONE
    # numbered rejection in the same format as _validate_raw_nodes, so the
    # repair loop gets a round to fix them. Duplicate ids, dependency
    # cycles, and self-dependency still raise first, as before.
    unknown_dep_errors: list[str] = []
    for node in nodes:
        for dependency in node.depends_on:
            if dependency == node.id:
                raise _structural_rejection(
                    PlanError(
                        code="self_dependency",
                        message=f"Planner node '{node.id}' cannot depend on itself.",
                        node_id=node.id,
                        stage=STAGE_SCHEMA,
                    ),
                    nodes,
                    repo_root,
                    goal_text,
                    workspace,
                    repo_index,
                )
            if dependency not in node_map:
                unknown_dep_errors.append(
                    _unknown_dependency_error(node, node_map, dependency)
                )
    if unknown_dep_errors:
        # Retry #15 attempt 2: the dependency error was the ONLY error the
        # model saw, so the repair round fixed the dependency and kept the
        # Flask heredoc to /tmp -- the framework and /tmp signals were lost
        # because normalize raises before _collect_plan_errors runs. Append
        # the other validation errors of the plan (framework, /tmp, prose,
        # stand-in, ...) so the repair round sees the real defects in the
        # same rejection. Duplicate ids, cycles, and self-dependency still
        # raise first, as before.
        extra_records, _cheap = _collect_plan_error_records(
            nodes,
            repo_root,
            goal_text,
            workspace,
            index=repo_index,
            plan_context="enrichment",
        )
        all_records = _error_records(
            "unknown_dependency", unknown_dep_errors, stage=STAGE_SCHEMA
        ) + extra_records
        raise _numbered_rejection(
            all_records, suffix=f"\n{_DEPENDS_ON_SHAPE}"
        )

    original_order = {node.id: index for index, node in enumerate(nodes)}
    adjacency: dict[str, list[str]] = {node.id: [] for node in nodes}
    indegree = {node.id: 0 for node in nodes}

    for node in nodes:
        unique_dependencies: list[str] = []
        seen_dependencies: set[str] = set()
        for dependency in node.depends_on:
            if dependency not in seen_dependencies:
                seen_dependencies.add(dependency)
                unique_dependencies.append(dependency)
        indegree[node.id] = len(unique_dependencies)
        for dependency in unique_dependencies:
            adjacency[dependency].append(node.id)

    ready = [(original_order[node.id], node.id) for node in nodes if indegree[node.id] == 0]
    heapq.heapify(ready)
    ordered_ids: list[str] = []
    while ready:
        _, current = heapq.heappop(ready)
        ordered_ids.append(current)
        for downstream in sorted(adjacency[current], key=original_order.__getitem__):
            indegree[downstream] -= 1
            if indegree[downstream] == 0:
                heapq.heappush(ready, (original_order[downstream], downstream))

    if len(ordered_ids) != len(nodes):
        raise _structural_rejection(
            PlanError(
                code="dependency_cycle",
                message="Planner response contained a dependency cycle.",
                stage=STAGE_SCHEMA,
            ),
            nodes,
            repo_root,
            goal_text,
            workspace,
            repo_index,
        )

    original_to_normalized_id = {
        original_id: f"node-{index}" for index, original_id in enumerate(ordered_ids, start=1)
    }
    if id_labels is not None:
        id_labels.update(
            {
                normalized: original
                for original, normalized in original_to_normalized_id.items()
            }
        )
    normalized_nodes: list[PlanNode] = []
    for original_id in ordered_ids:
        node = node_map[original_id]
        normalized_dependencies = sorted(
            {original_to_normalized_id[dependency] for dependency in node.depends_on},
            key=_normalized_node_sort_key,
        )
        normalized_nodes.append(
            node.model_copy(
                update={
                    "id": original_to_normalized_id[original_id],
                    "depends_on": normalized_dependencies,
                    "status": PlanStatus.DRAFT,
                    "error": None,
                }
            )
        )
    return normalized_nodes


def sanitize_llm_output(raw_text: str) -> str:
    """Clean raw SentencePiece UNK_BYTE token artifacts output by Gemma models."""
    # Replaces patterns like '[UNK_BYTE_0xe29681▁a]a' with ' a'. The hex in
    # the artifact is the UTF-8 encoding of U+2581 itself, so the space
    # this pass restores is the same space marker the bare-character pass
    # below converts -- one artifact arriving through two decode paths.
    cleaned = re.sub(r'\[UNK_BYTE_[^\]]+▁?([^\]]*)\]', r' \1', raw_text)
    # Convert any leftover lower block characters to the spaces they are.
    # A bare U+2581 IS the SentencePiece space marker, and in longer
    # generations Gemma emits whole indentation runs as bare markers;
    # deleting them (the old behavior) stripped every indented line
    # flush-left and the scaffold failed the plan-time parse check --
    # retry #24 lost all three attempts to exactly that. The mojibake
    # 3-char form is the same marker mangled by a latin-1 decode. Order
    # matters: the UNK_BYTE pass above runs first and consumes the
    # bracketed artifacts whole (the markers inside them included), so
    # this pass only ever converts the bare runs.
    cleaned = cleaned.replace("\xe2\x96\x81", " ").replace("▁", " ")
    return cleaned


_PLAN_PAYLOAD_KEYS = frozenset(
    {"nodes", "metadata", "plan_id", "intent", "status", "created_at", "updated_at"}
)


def _looks_like_prose_reserialization(payload: dict[str, Any]) -> bool:
    """True when a JSON object with no 'nodes' array reads like prompt prose turned into JSON.

    Retry #8 replan 1 re-serialized the ROUTE GOAL shape as a tokenized
    object ({"health": true, "served": false, "freetalon": "/api.py",
    "on": "port", "8765": true, "node": "1", ...}) — keys are single
    words or fragments of the prompt's sentences, values are booleans or
    sentence fragments, and there is no "nodes" array. A real plan
    payload carries recognized top-level keys (nodes, metadata, plan_id,
    intent); prose carries none of those, and its keys are mostly short
    tokens. This is general: any prompt prose, not just the ROUTE GOAL
    block, tokenizes the same way.
    """
    keys = [str(key) for key in payload]
    if len(keys) < 3:
        return False
    if _PLAN_PAYLOAD_KEYS & set(keys):
        return False
    prose_like = 0
    for key in keys:
        if re.fullmatch(r"[A-Za-z0-9]{1,16}", key):
            prose_like += 1
        elif any(ch in key for ch in " ()\"'.,;:"):
            prose_like += 1
    return prose_like * 2 >= len(keys)


_RESERVED_NODE_FIELDS = ("outputs", "acceptance", "criteria")


def _reserved_field_shape_ok(field: str, value: Any) -> bool:
    """True when ``value`` has the shape ``field`` carries at node level.

    outputs/acceptance are string lists (a bare string is the shape the
    parse seam's own coercions already accept for them at top level);
    criteria is a list of criterion objects — dicts carrying a string
    "type" — or a single such dict (the bare-dict shape the same
    coercions accept). Anything else is not the field's shape: a claw
    input that merely shares the name is left alone.
    """
    if field in ("outputs", "acceptance"):
        if isinstance(value, str):
            return True
        return isinstance(value, list) and all(
            isinstance(item, str) for item in value
        )
    if isinstance(value, dict):
        return isinstance(value.get("type"), str)
    return isinstance(value, list) and all(
        isinstance(item, dict) and isinstance(item.get("type"), str)
        for item in value
    )


def _nested_field_hoistable(node: dict[str, Any], field: str) -> bool:
    """True when ``field`` sits in node's inputs in hoistable form.

    All-or-nothing per field: the field is present in "inputs", the
    node does NOT already carry it at its own level, and the nested
    value has the field's shape. Both levels present, or a value that
    is not the field's shape, is not hoistable — the node is left
    exactly as written and the nesting rejection proceeds as before.
    """
    inputs = node.get("inputs")
    if not isinstance(inputs, dict) or field not in inputs:
        return False
    if field in node:
        return False
    return _reserved_field_shape_ok(field, inputs[field])


def _hoist_nested_node_fields(nodes_raw: list[Any]) -> None:
    """Move hoistable reserved fields out of "inputs" to the node level.

    Runs on the raw node dicts in parse_planner_response, before the
    coercions, schema validation, and error collection, so every later
    stage sees the node the model meant to write. _duplicate_key_errors
    applies the same gate when deciding whether nesting is an error at
    all, so a hoisted field is never also named as a nesting defect.
    """
    for node in nodes_raw:
        if not isinstance(node, dict):
            continue
        inputs = node.get("inputs")
        if not isinstance(inputs, dict):
            continue
        for field in _RESERVED_NODE_FIELDS:
            if _nested_field_hoistable(node, field):
                node[field] = inputs.pop(field)


def _duplicate_key_errors(
    raw_text: str,
) -> tuple[list[str], list[dict[str, Any]]]:
    """Duplicate JSON keys in the raw planner output, as named rejections.

    Retry #15 attempt 2: the three nodes were concatenated into a single
    object (the separators between nodes were missing, and
    outputs/acceptance/criteria were nested inside inputs), so the
    last-wins collapse turned three nodes into one node-3 depending on
    the nonexistent node-2 -- and the only error the model saw was the
    unknown dependency, nothing about the real defect (a Flask heredoc
    to /tmp). Runs on the RAW text before the normal parse collapses it;
    returns ([], []) when the text is not parseable JSON (the normal parse
    raises "not valid JSON" then) or has no duplicates.

    Also returns the split nodes: when a node-shaped object has duplicate
    keys, the merged object is split back into the nodes it was
    concatenated from (a new node starts whenever a key repeats), with
    outputs/acceptance/criteria hoisted out of inputs — so the caller can
    run the per-node validation on what the model meant to write, instead
    of only on the collapsed node.

    Cycle 9: nesting that the deterministic hoist can repair (right
    shape, no top-level twin — see _hoist_nested_node_fields) is not
    reported as an error here at all; only a nesting the hoist must
    leave alone is named.

    Only node-shaped objects count: a flat prose object whose keys are
    repeated words (retry #8 tokenized prose) is a prose re-serialization,
    not a node collapse -- the prose check names it, so duplicate keys
    must not shadow it. Nested fields only count inside an actual inputs
    dict: a node that merely has command and criteria at the same level
    (retry #7 invented schema) is a schema error, not a nesting.
    """
    stripped = raw_text.strip()
    if stripped.startswith("```"):
        lines = stripped.splitlines()
        if len(lines) >= 3 and lines[-1].strip() == "```":
            stripped = "\n".join(lines[1:-1]).strip()
    attempts = [stripped]
    start = stripped.find("{")
    end = stripped.rfind("}")
    if start != -1 and end != -1 and start < end:
        attempts.append(stripped[start : end + 1])
    for attempt in attempts:
        found: list[tuple[str, list[str], list[int]]] = []
        nested_fields: set[str] = set()
        split_nodes: list[dict[str, Any]] = []

        def hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
            obj: dict[str, Any] = {}
            counts: dict[str, int] = {}
            for key, value in pairs:
                counts[key] = counts.get(key, 0) + 1
                obj[key] = value
            dups = [key for key, count in counts.items() if count > 1]
            is_top = "nodes" in obj
            is_node = isinstance(obj.get("id"), str) and any(
                key in obj
                for key in (
                    "objective",
                    "depends_on",
                    "assigned_claw",
                    "inputs",
                    "outputs",
                    "acceptance",
                    "criteria",
                )
            )
            # Nesting is detected BEFORE the split below hoists fields
            # out of the inputs dicts: the hoist pops outputs/acceptance/
            # criteria out of the same dict objects, so a check after it
            # would see nothing nested (retry #15 attempt 2 lost the
            # nesting error this way).
            inputs = obj.get("inputs")
            if isinstance(inputs, dict):
                # Cycle 9: a nesting the deterministic hoist can repair
                # (right shape, no top-level twin — see
                # _nested_field_hoistable) is not an error: the parse
                # seam hoists it before validation. Only a nesting the
                # hoist must leave alone is named here — and an object
                # with duplicate keys is always left alone: it is not
                # one node but several collapsed into one (retry #15),
                # the parse raises on the collapse regardless, and its
                # nesting is part of that wreckage, not a hoistable
                # single-node defect.
                nested_fields.update(
                    field
                    for field in ("outputs", "acceptance", "criteria")
                    if field in inputs
                    and not (not dups and _nested_field_hoistable(obj, field))
                )
            if dups and (is_top or is_node):
                if is_top:
                    label = "the top-level object"
                else:
                    label = "node object (id " + repr(obj.get("id")) + ")"
                found.append((label, dups, [counts[key] for key in dups]))
                if is_node:
                    # Split the merged object back into the nodes it was
                    # concatenated from: a new node starts whenever a key
                    # repeats (retry #15 attempt 2). The split nodes let
                    # the caller run the per-node validation on what the
                    # model meant to write, instead of only on the
                    # collapsed node.
                    split: list[dict[str, Any]] = []
                    current: dict[str, Any] = {}
                    for key, value in pairs:
                        if key in current:
                            split.append(current)
                            current = {}
                        current[key] = value
                    if current:
                        split.append(current)
                    for node in split:
                        node_inputs = node.get("inputs")
                        if isinstance(node_inputs, dict):
                            for field in ("outputs", "acceptance", "criteria"):
                                if field in node_inputs:
                                    node[field] = node_inputs.pop(field)
                    split_nodes.extend(split)
            return obj

        try:
            parsed = json.loads(attempt, object_pairs_hook=hook)
        except json.JSONDecodeError:
            continue
        if not isinstance(parsed, dict):
            continue
        if not found and not nested_fields:
            return [], []
        errors: list[str] = []
        sep = "},{"
        for label, dups, dup_counts in found:
            keys = ", ".join(
                f"{key!r} ({count} times)"
                for key, count in zip(dups, dup_counts)
            )
            errors.append(
                f"Planner output has duplicate JSON keys in {label}: {keys} — "
                "the JSON parser kept only the last value of each, so "
                "several nodes collapsed into one. The nodes were probably "
                "concatenated into a single object: separate each node with "
                f"{sep!r} (close the node object, comma, open the next one) so "
                "the \"nodes\" array has one object per node, each with its "
                "own id, objective, depends_on, assigned_claw, inputs, "
                "outputs, acceptance and criteria."
            )
        if nested_fields:
            nested = ", ".join(f"{field!r}" for field in sorted(nested_fields))
            errors.append(
                f"Planner output nests {nested} inside \"inputs\" — they belong "
                "beside \"inputs\" at the node level, not inside it. Move them "
                "out of the \"inputs\" object so each node has its own outputs, "
                "acceptance and criteria."
            )
        return errors, split_nodes
    return [], []


def _relabel_nodes_for_errors(
    nodes: list[PlanNode], id_labels: dict[str, str]
) -> list[PlanNode]:
    """Copies of ``nodes`` with ids relabeled to the model's original ids.

    Retry #17: normalize renames the model's ids to deterministic
    node-1, node-2, ... — but a rejection naming 'node-1' when the model
    wrote 'step-1' points at a node the model cannot find in its own
    output. Error messages name the original ids; depends_on is
    remapped the same way so the copies stay a consistent DAG. The
    returned nodes are unaffected (they keep normalized ids).
    """
    if not id_labels:
        return nodes
    return [
        node.model_copy(
            update={
                "id": id_labels.get(node.id, node.id),
                "depends_on": [id_labels.get(dep, dep) for dep in node.depends_on],
            }
        )
        for node in nodes
    ]


def _clauses_require_method_surface(
    clauses: Collection[dict[str, Any]] | None,
) -> bool:
    """True when any supplied clause is method_surface-flagged.

    The flag is the contract's own (contract_clauses.py: a clause
    whose text pins the 405 behavior carries it), so the gates
    this build adds apply exactly where the contract demands the
    closed method surface — pairing and jobqueue alike, never a
    family special case.
    """
    return any(
        isinstance(clause, dict) and clause.get("method_surface")
        for clause in clauses or []
    )


def _method_surface_records(
    nodes: list[PlanNode],
    clauses: list[dict[str, Any]] | None,
) -> list[PlanError]:
    """Decline pre-filled handler content missing the closed set.

    Campaign build #26: build #25 put the method surface in the
    prompt as guidance and held-out A still split on it — the
    passing runs' plans carried the full set, the failing run
    shipped do_GET/do_POST only and DELETE fell through to the
    stdlib 501. This is the parse-level half of the deterministic
    gate (the fill-level half is _fill_method_surface_errors): a
    content-carrying node whose handler class leaves part of the
    closed extra-method set undefined is rejected here, where the
    repair round can fix it, instead of at execution.
    """
    records: list[PlanError] = []
    # BACKLOG #124A: the generated-test safety probe runs at this
    # parse seam for test-shaped content even when no clause is
    # method-surface flagged -- the deadlock pattern is a property
    # of the test file, not of any one clause.
    for node in nodes:
        content = (node.inputs or {}).get("content")
        if not isinstance(content, str) or not content.strip():
            continue
        target = _node_write_target(node) or ""
        if "test" not in Path(target).name and "TestCase" not in content:
            continue
        for problem in generated_test_safety_gaps(content):
            records.append(PlanError(code="generated_test_safety", message=f"Planner node '{node.id}': generated test safety defect in {target}: {problem}", node_id=node.id))
    if not _clauses_require_method_surface(clauses):
        return records
    for node in nodes:
        content = (node.inputs or {}).get("content")
        if not isinstance(content, str) or not content.strip():
            continue
        for class_name, missing in handler_surface_gaps(content):
            records.append(
                PlanError(
                    code="method_surface",
                    message=(
                        f"Planner node '{node.id}': handler class "
                        f"{class_name} leaves the method surface "
                        f"incomplete — it does not define "
                        f"{', '.join(missing)}, which the "
                        "contract's 405 clause requires (an "
                        "unsupported method must be answered 405, "
                        "not the standard library's default 501). "
                        "Define the missing handlers or dispatch "
                        "every method explicitly "
                        "(handle_one_request / __getattr__)."
                    ),
                    node_id=node.id,
                )
            )
        # BACKLOG #116: the handler-construction probe at the
        # same gate — a pre-filled handler whose store binding
        # follows a broken pattern (kwargs.pop("store"), a
        # pre-super() self.server read, an unbound _store) is
        # declined here instead of breaking every request at
        # execution (Task C at 57c7643, #115 diagnosis §1/§2).
        # BACKLOG #135: the #116 cross-method dispatch probe,
        # wired at last — it shipped with NO production caller, so
        # the 405-vs-404 hole it detects was never enforced (Task C
        # 0/4 at 99411ee). Same gate as handler construction.
        for class_name, method_name, missing in cross_method_dispatch_gaps(content):
            records.append(
                PlanError(
                    code="cross_method_dispatch",
                    message=(
                        f"Planner node '{node.id}': handler class "
                        f"{class_name} dispatch {method_name} does "
                        f"not answer 405 for known paths served by "
                        f"other methods ({', '.join(missing)}) — a "
                        "known path with the wrong method must be "
                        "answered 405, not 404, and an unknown route "
                        "must be answered 404, not 405. Add explicit "
                        "path-discriminating 405 branches."
                    ),
                    node_id=node.id,
                )
            )
        for class_name, method_name, known in blanket_405_dispatch_gaps(content):
            records.append(
                PlanError(
                    code="blanket_405_dispatch",
                    message=(
                        f"Planner node '{node.id}': handler class "
                        f"{class_name} dispatch {method_name} answers "
                        "405 for every route, including unknown ones "
                        f"— 405 belongs only to known paths "
                        f"({', '.join(known)}); unknown routes must "
                        "be answered 404. Discriminate on the path."
                    ),
                    node_id=node.id,
                )
            )
        for class_name, problems in handler_construction_gaps(content):
            records.append(
                PlanError(
                    code="handler_construction",
                    message=(
                        f"Planner node '{node.id}': handler class "
                        f"{class_name} binds its store through a "
                        f"broken construction pattern — "
                        f"{'; '.join(problems)}. Use the canonical "
                        "pattern: no custom __init__, handler "
                        "methods read self.server.store, and "
                        "make_server assigns server.store = store."
                    ),
                    node_id=node.id,
                )
            )
    return records


def parse_planner_response(
    raw_text: str,
    *,
    repo_root: str | Path | None = None,
    goal_text: str | None = None,
    workspace: str | None = None,
    pinned_contract: list[dict[str, Any]] | None = None,
    clauses: list[dict[str, Any]] | None = None,
    skeleton: bool = False,
    irreversible_actions: Collection[str] | None = None,
    clause_mode: str = "full",
    clause_required: Collection[str] | None = None,
    clause_probe_failures: Collection[dict[str, Any]] | None = None,
    clause_verify_only: Collection[str] | None = None,
    replan_skeleton: bool = False,
    extra_written: Collection[str] | None = None,
    test_suspect_files: dict[str, str] | None = None,
    clause_facts: Any = None,
    suite_relocation: bool = False,
    prior_suite_relocations: Collection[dict[str, Any]] | None = None,
    path_redirect: bool = False,
) -> tuple[list[PlanNode], dict[str, Any]]:
    """Validate raw planner output into normalized PlanNodes plus metadata.

    ``clause_mode`` (campaign build #7) selects the clause rule
    the collector applies when ``clauses`` is supplied: "full"
    (the initial planner's rule — every clause implemented and
    verified across the plan) or "delta" (the re-plan rule —
    every node declares a mapping, and the clauses named in
    ``clause_required``, the brief's open set, are implemented
    and verified within the delta). The default is "full", so
    every existing caller is judged exactly as before.

    ``repo_root`` overrides the repo the grounding check reads; by default
    it is the checkout holding this package. ``goal_text`` is the goal the
    plan serves; when it names an existing API route, the plan must engage
    that route (anti-fake rule). ``workspace`` is the run-outputs
    directory; when known, a repo-tree path named under it is rejected
    as a wrong-location hit. ``pinned_contract`` is the module
    contract pinned by an earlier accepted plan version (the re-plan
    path): when given, it governs — the payload's contents are
    validated against it, a payload contract that differs from it is
    rejected (contract_changed), and the returned metadata carries
    the pin. Without it, the payload's own top-level "contract" (if
    any) is validated and written into the metadata under
    "module_contract"; that key is system-owned either way — a
    model-supplied metadata value under it never survives.
    When no pin governs and the payload declares no contract
    (or omits an entry), the missing entries are derived from
    the plan's own coupling (_derive_contract_entries) and
    pinned the same way. ``clauses`` (campaign build #3) is the
    frozen contract-clause list the callers extracted from the
    goal-named spec: when supplied, the clause-coverage rule
    judges the plan's per-node inputs.clauses declarations
    against it; when omitted, that rule does not run at all.

    ``extra_written`` (QUEUE W W3-S2, 2026-12-29) carries the
    run's accumulated writes -- the files earlier plan versions /
    re-plan fragments in this run wrote -- into the plan-error
    collector, whose unittest-module validator judges and steers
    against declared writes plus this set. A re-plan fragment does
    not re-declare an earlier fragment's test files, so without
    this set those modules counted as invented and the rejection's
    steering could never name them (h3-t1 draw 1: 0 of 27
    unittest_module records carried the specific steering). The
    delta caller already passed the same set to the deterministic
    completion; the parse that judges the fragment now sees it
    too. Callers that supply no set keep byte-unchanged behaviour.

    ``suite_relocation`` (2026-12-15) opts this parse into the
    deterministic full-suite relocation: a bash node whose own
    command runs the full test suite mid-plan has that run moved
    onto a tests_pass criterion before validation judges the
    attempt (see _relocate_full_suite_commands). Only the
    full-plan path in _call_llm_with_repair opts in — the same
    gate that installs the strict envelope and two-pass
    emission — so every other caller's plans are byte-unchanged.
    ``prior_suite_relocations`` carries the relocation records
    an earlier phase's parse stamped into its metadata: the
    assembly parse in plan_task_intent supplies them so the
    relocated nodes it re-judges regain their system stamp (see
    _restamp_suite_relocations); the records are system-computed,
    never model text — any "_suite_relocated" a model emitted
    was stripped from the raw nodes above.

    ``path_redirect`` (2026-12-16, QUEUE #177) opts this parse
    into the deterministic missing-directory redirect: a write
    node targeting the nonexistent freetalon/tests/ directory
    has that target rewritten onto the repo's real tests/
    directory before validation judges the attempt (see
    _redirect_missing_directory_paths). Only the full-plan path
    in _call_llm_with_repair opts in -- the same gate that
    installs the strict envelope, two-pass emission, and suite
    relocation -- so every other caller's plans are
    byte-unchanged.
    """
    raw_text = sanitize_llm_output(raw_text)
    print(f"\n--- RAW PLANNER OUTPUT ---\n{raw_text}\n--------------------------\n")
    
    dup_errors, split_nodes = _duplicate_key_errors(raw_text)
    if dup_errors:
        # Retry #15 attempt 2: the duplicate-key rejection named only the
        # structural defect (the collapse), so the repair round never saw
        # the Flask heredoc to /tmp — the framework and /tmp signals were
        # lost, the same way they were lost on the unknown-dependency raise
        # before b66c5ac. Run the per-node validation on the split nodes
        # (what the model meant to write) and carry those errors in the
        # same rejection, so the repair round sees the real defects.
        repo_index = build_repo_index(repo_root) if goal_text else None
        views = [
            view
            for view in (
                _lenient_node_view(raw, position)
                for position, raw in enumerate(split_nodes, start=1)
            )
            if view is not None
        ]
        extra_records, _cheap = _collect_plan_error_records(
            views,
            repo_root,
            goal_text,
            workspace,
            index=repo_index,
            plan_context="enrichment",
        )
        all_records = _error_records(
            "duplicate_keys", dup_errors, stage=STAGE_SCHEMA
        ) + extra_records
        raise _numbered_rejection(
            all_records, suffix=f"\n{_NODE_SHAPE_EXAMPLE}"
        )
    try:
        payload = parse_json_object(raw_text)
    except LLMResponseError:
        # Campaign build #31: a reply cut off at the generation /
        # context limit is a LENGTH failure, not a shape failure,
        # and the repair loop steers off the distinction — so when
        # the truncation diagnosis holds, the bare parse error is
        # replaced by a structured rejection naming the cause.
        # Any other parse failure keeps the bare error exactly as
        # before (its consumers, the contract re-ask among them,
        # record it as parse's own behavior).
        # Skeleton budget fix (2026-12-12): a reply that LOOPED
        # into the limit is diagnosed first — repetition is the
        # cause, truncation only its symptom — and named
        # response_repetitive so the loop steers on the cause.
        repetition = _response_repetition_detail(raw_text)
        if repetition is not None:
            raise _single_error_rejection(
                "response_repetitive",
                "Planner response was not valid JSON — the output "
                f"degenerated into repetition: {repetition}, at "
                f"{len(raw_text)} characters. The generation looped "
                "instead of stating the plan (and the loop ran the "
                "reply into the output/context limit), so this is "
                "a degeneration failure, not a shape failure.",
                STAGE_SCHEMA,
            )
        truncation = json_truncation_diagnosis(raw_text)
        if truncation is None:
            raise
        raise _single_error_rejection(
            "response_truncated",
            "Planner response was not valid JSON — the output was "
            f"truncated: {truncation}, at {len(raw_text)} characters. "
            "The generation stopped before the JSON object completed "
            "(the reply hit the output/context limit), so this is a "
            "length failure, not a shape failure.",
            STAGE_SCHEMA,
        )
    if not isinstance(payload, dict):
        raise _single_error_rejection(
            "not_json_object",
            "Planner response must be a JSON object.",
            STAGE_SCHEMA,
        )

    nodes_raw = payload.get("nodes")
    if not isinstance(nodes_raw, list):
        # Brief-echo shape (retry #4 replan 1): the model re-serialized the
        # re-plan brief as {"instruction": ..., "delta_plan": {"steps": [...]}}.
        # Name the echo explicitly — the repair prompt carries the rejection
        # verbatim, so the model learns the brief is input, not output.
        brief_keys = {"instruction", "delta_plan", "steps", "failed_nodes", "remaining_budget"}
        if brief_keys & set(payload):
            raise _single_error_rejection(
                "brief_echo",
                "Planner output copied the re-plan brief instead of a plan DAG — "
                "it has an 'instruction'/'delta_plan'/'steps' object and no 'nodes' "
                "array. Output ONLY a JSON object with a NEW 'nodes' array of "
                "PlanNodes (id, objective, depends_on, assigned_claw, inputs, "
                "outputs, acceptance, criteria, error) — never re-serialize the "
                "brief, its instruction, or its failed steps.",
                STAGE_SCHEMA,
            )
        if _looks_like_prose_reserialization(payload):
            raise _single_error_rejection(
                "prose_reserialization",
                "Planner output re-serialized the prompt's instructions as JSON "
                "instead of a plan DAG — it turned guidance prose (for example "
                "the ROUTE GOAL shape) into a JSON object whose keys are words "
                "from the prompt and which has no 'nodes' array. The prompt's "
                "instructions are input, not output: return ONLY a JSON object "
                "with a NEW 'nodes' array of PlanNodes (id, objective, "
                "depends_on, assigned_claw, inputs, outputs, acceptance, "
                "criteria, error) — never turn any sentence from the prompt "
                "into JSON keys or values.",
                STAGE_SCHEMA,
            )
        raise _single_error_rejection(
            "missing_nodes_array",
            "Planner output must contain a 'nodes' array.",
            STAGE_SCHEMA,
        )

    # Deterministic nesting hoist (cycle 9): a reserved node field
    # (outputs/acceptance/criteria) nested inside "inputs" in the
    # field's own shape, with no top-level twin, is moved to the node
    # level here — before the coercions below and every later stage —
    # so validation judges the node the model meant to write.
    # _duplicate_key_errors applied the same gate above, so a hoisted
    # field was never named as a nesting error either.
    _hoist_nested_node_fields(nodes_raw)

    # Defensive normalization: coerce plain strings into single-element
    # lists, and a bare-dict "criteria" into a one-element list (retry #6).
    for node in nodes_raw:
        if isinstance(node, dict):
            if isinstance(node.get("acceptance"), str):
                node["acceptance"] = [node["acceptance"]]
            elif node.get("acceptance") is None:
                node["acceptance"] = []

            if isinstance(node.get("outputs"), str):
                node["outputs"] = [node["outputs"]]
            elif node.get("outputs") is None:
                node["outputs"] = []

            if isinstance(node.get("depends_on"), str):
                node["depends_on"] = [node["depends_on"]]
            elif node.get("depends_on") is None:
                node["depends_on"] = []

            if isinstance(node.get("criteria"), dict):
                # Bare-dict criteria (retry #6: {"tests_pass": true}).
                # Coerce to a one-element list so the shape guess becomes
                # a validation error the repair loop can fix, instead of
                # a structural PlanNode schema error that burns the whole
                # repair budget. The coerced object still has no "type",
                # so _usable_criterion_error rejects it by name below.
                node["criteria"] = [node["criteria"]]

    # System-owned delta fields (planner schema redesign,
    # 2026-11-19): "responds_to" / "differs_by" are dropped from the
    # raw nodes here, at the same raw-dict seam as the
    # normalizations above. They are the repair path's own
    # bookkeeping — it writes them onto materialized PlanNodes when
    # it splices a repair — and the two repeat checks
    # (judge.validate_delta_plan, loop's _find_repeated_approach)
    # read them as the system's note. Letting model text land in
    # them made both checks pass on any prose the model cared to
    # write, and the fields were the pairing run's degeneration
    # site (one value: 29,358 chars of negation loop, zero complete
    # nodes). The envelope schema no longer declares them; a model
    # that emits them anyway has them stripped, not judged.
    for node in nodes_raw:
        if isinstance(node, dict):
            node.pop("responds_to", None)
            node.pop("differs_by", None)
            # "_materialized_from" is the same class of system-owned
            # bookkeeping, one level down: materialization stamps it
            # on a write node's inputs when the node's content was
            # DERIVED from an edit form (anchored / scoped edits), and
            # the modify-path rule (campaign build #2) exempts
            # edit-derived content. A model that emits the key itself
            # could exempt its own whole-file rewrite, so the raw
            # value is stripped here — only materialization may set
            # it, later in this same function.
            raw_inputs = node.get("inputs")
            if isinstance(raw_inputs, dict):
                raw_inputs.pop("_materialized_from", None)
                # "_suite_relocated" is the same class: the
                # full-suite relocation stamps it on a bash
                # node's inputs when parse moves the node's
                # suite run onto a tests_pass criterion, and
                # the criterion crediting rule honors the
                # stamped suite. A model that emits the key
                # itself could credit a suite its command never
                # named, so the raw value is stripped here —
                # only the relocation (or the re-stamp from the
                # system's own relocation records) may set it,
                # later in this same function.
                raw_inputs.pop(SUITE_RELOCATED_INPUT_KEY, None)

    # Deterministic interpreter normalization (retry #27): rewrite
    # the model-spelled interpreter tokens in the plan's bash
    # commands to the grounded ./.venv/bin/python before validation
    # -- the model will not copy the string verbatim, and the repair
    # loop cannot steer it. The validator remains as the backstop
    # for every shape this does not cover.
    _normalize_plan_interpreters(nodes_raw)

    # Anchored-edit materialization (retry #30): a scaffold node for
    # an existing module may carry an "anchor" + "position" + only
    # the new code instead of the whole file; splice each edit into
    # the current module here, on the raw dicts, so the schema check,
    # every content check, and the executor see the full-content
    # nodes they see today.
    identity_edit_declarations: list[dict[str, Any]] = []
    _materialize_plan_edits(
        nodes_raw,
        repo_root,
        identity_amnesty=replan_skeleton,
        declarations=identity_edit_declarations,
    )

    # Payload channel (cycle 2): a sole heredoc .py write whose
    # payload fails to parse but is deterministically repairable is
    # rerouted to the scaffold form here, at the same raw-dict seam,
    # so validation judges the repaired content as a file write
    # instead of rejecting the plan on heredoc fidelity (CP2).
    _materialize_heredoc_writes(nodes_raw)

    # Normalize: topologically order the DAG and assign deterministic
    # node-1, node-2, ... ids, remapping depends_on. Without this the raw
    # LLM ids/order leak through and downstream code cannot rely on
    # dependency order. The repo index is built once here and shared by
    # the schema check (which needs it to name a stand-in fake on raw
    # nodes, retry #13) and the collected validation errors below, so a
    # fake with wrong-typed ids is named as a fake instead of only as a
    # schema error — and the rejection is cheap, not repair-consuming.
    index = build_repo_index(repo_root) if goal_text else None
    id_labels: dict[str, str] = {}
    nodes = normalize_plan_nodes(
        nodes_raw,
        repo_index=index,
        goal_text=goal_text,
        repo_root=repo_root,
        workspace=workspace,
        id_labels=id_labels,
    )

    # BACKLOG #141 (from the #140 diagnosis): the planner LLM's
    # free-emitted ``reversible`` flag is not trusted. A node is
    # irreversible only when its action -- the same action string
    # the gate callback computes (inputs.action, else the claw,
    # else the node id) -- is named in the goal contract's
    # ``irreversible_actions``. Every other node is forced
    # reversible, so a read-only test-run node the model happens
    # to mark ``reversible: false`` can never pause a run at the
    # approval gate. Hand-built plans bypass this function, so a
    # system/human-built plan may still declare a node
    # irreversible directly on the PlanNode.
    _irreversible = {str(a) for a in irreversible_actions or ()}
    for _node in nodes:
        _action = str(
            _node.inputs.get("action") or _node.assigned_claw or _node.id
        )
        _node.reversible = _action not in _irreversible

    # Planner hardening: an invented claw name or an unmeasurable node is a
    # plan error here, where the repair retry can fix it — not at execution
    # time. Hand-built plans bypass this function (they use
    # build_execution_plan directly), so existing callers are unaffected.
    # All per-node errors are collected and reported in ONE rejection, so a
    # plan with several independent errors can be fixed in a single repair
    # round instead of burning the repair budget one error at a time.
    # The rejection must name the model's own ids ('step-1'), not the
    # normalized node-1/node-2 ids normalize assigned (retry #17: the
    # placeholder error named 'node-1' while the plan's id was
    # 'step-1'). Error collection runs on relabeled copies; the
    # returned nodes keep their normalized ids.
    contract_records, effective_contract = _contract_parse_stage(
        payload, pinned_contract
    )
    if pinned_contract is None and not contract_records:
        # Contract derivation (2026-11-23): no pin governs and
        # the payload's declaration (if any) was shape-clean —
        # fill the entries it omitted from the plan's own
        # coupling before validation, so the coherence checks
        # judge a contract on every coupled plan instead of
        # planning dying on a declaration the models
        # measurably do not emit.
        effective_contract = _derive_contract_entries(
            nodes, effective_contract, repo_root
        )
    # Contract ground-truth augmentation (2026-12-13): union the
    # effective contract's defines with each contracted module's
    # own top-level public names, on the pinned path too — a pin
    # formed before a module grew a name (or from clause metadata
    # alone) must not reject a later import of a name the module
    # on disk truly defines. See
    # _augment_contract_defines_from_modules.
    effective_contract = _augment_contract_defines_from_modules(
        nodes, effective_contract, repo_root
    )
    module_cache = _ModuleSourceCache()
    intent_corrections: list[dict[str, Any]] = []
    if skeleton:
        # Campaign build #11: deterministic skeleton-intent
        # correction — a declared content intent that contradicts
        # the tree on disk is corrected mechanically HERE, before
        # the remaining validation judges the attempt, so the
        # model never spends a repair round re-deriving a fact
        # the system already knows (arm #20: four of five
        # skeleton attempts died on "create" declared for files
        # the standing tree already held). The corrections are
        # recorded, never silent: they ride the returned metadata
        # on acceptance and the rejection itself (the
        # _attach_intent_corrections channel) otherwise. The one
        # module cache serves both the correction and the
        # validators, so each module file is still read at most
        # once per parse.
        intent_corrections = _correct_skeleton_intents(
            nodes, repo_root, index=index, modules=module_cache
        )
    # Campaign build #26: deterministic impact-check synthesis —
    # a justified whole-file override whose only defect is the
    # missing companion gains it here, mechanically, before the
    # remaining validation judges the attempt (arm #34: the model
    # stated the justification on every attempt and never landed
    # the companion; the repair loop oscillated to exhaustion).
    # Runs for skeleton and full parses alike: the modify-path
    # rule judges pre-filled nodes by the same pair.
    impact_synthesis = _synthesize_impact_checks(
        nodes,
        repo_root,
        skeleton=skeleton,
        index=index,
        modules=module_cache,
    )
    # Campaign build #28: deterministic clause-id normalization —
    # a declared clause id that is not frozen but unambiguously
    # truncates exactly one frozen id is rewritten to that id
    # here, before the clause rules judge the attempt (arm #36:
    # the re-plan's best attempt lost its repair round to two
    # truncations judged as inventions). The repairs are
    # recorded, never silent: they ride the returned metadata on
    # acceptance and the rejection itself (the
    # _attach_clause_id_normalizations channel) otherwise. Only
    # runs when the caller supplied the frozen list; a
    # clauses-free parse is byte-unchanged.
    clause_id_normalizations: list[dict[str, Any]] = []
    if clauses is not None:
        clause_id_normalizations = normalize_clause_id_declarations(
            nodes, clauses
        )
    # Deterministic full-suite relocation (2026-12-15): on the
    # full-plan path (the caller opts in — the gate that installs
    # the strict envelope and two-pass emission in
    # _call_llm_with_repair), a bash node whose own command runs
    # the full test suite mid-plan has that run relocated onto a
    # tests_pass criterion HERE, before the validators judge the
    # attempt. The suite placement rule can only reject the
    # shape, and at temperature 0 the repair loop re-emits it
    # verbatim — product test 4 (2026-12-15) lost all six runs
    # to exactly this one class. The relocation is the rule's
    # inverse as a code-owned transform (see
    # _relocate_full_suite_commands): the suite segment leaves
    # the command, the model's remaining segments stay verbatim,
    # and the suite intent rides a tests_pass criterion — the
    # canonical cycle-9 shape the placement rule exempts. The
    # assembly parse in plan_task_intent instead supplies the
    # skeleton parse's records as prior_suite_relocations and
    # re-stamps the nodes it re-judges. The relocations are
    # recorded, never silent: they ride the returned metadata on
    # acceptance and the rejection itself (the
    # _attach_suite_relocations channel) otherwise. A parse the
    # caller did not opt into is byte-unchanged.
    suite_relocations: list[dict[str, Any]] = []
    if prior_suite_relocations:
        suite_relocations = _restamp_suite_relocations(
            nodes, prior_suite_relocations
        )
    if suite_relocation:
        suite_relocations = suite_relocations + (
            _relocate_full_suite_commands(nodes)
        )
    if replan_skeleton:
        # Deterministic suite relocation at replan emission time
        # (2026-12-20, combined-smoke diagnosis runs 46/47): the
        # replan path never opts into the full-plan relocation
        # above (its clause_mode is "delta"), and its skeleton
        # carries no depends_on, so a pure full-suite node was
        # emitted only to be rejected by suite_placement in 25/27
        # rejected attempts. The replan transform converts the
        # shape here, before validation (see
        # _relocate_replan_suite_commands); its records ride the
        # same suite_relocations channel. A parse that is not a
        # replan skeleton is byte-unchanged.
        suite_relocations = suite_relocations + (
            _relocate_replan_suite_commands(nodes)
        )
    # Deterministic missing-directory redirect (2026-12-16,
    # QUEUE #177, planner observation loop first slice): on the
    # full-plan path (the caller opts in -- the same gate as the
    # suite relocation above), a write node whose target the
    # missing_directory validator would reject for the one
    # shape with a unique ground-truth correction --
    # freetalon/tests/<name>, whose directory does not exist
    # while the repo's tests/ directory does -- has that target
    # rewritten onto tests/<name> HERE, before the validators
    # judge the attempt. The 9834dfc incumbent batch lost 15 of
    # 21 assembled-plan cycles partly to exactly this shape
    # (step_3 writing freetalon/tests/test_tags.py, a path a
    # pass-2 fill supplied after the skeleton was judged), and
    # the validator's own hint already names the correction --
    # the repair loop was being spent re-asking for a mechanical
    # move code can make. Every other missing-directory shape
    # has no unique correction and keeps today's rejection,
    # byte-unchanged. The redirects are recorded, never silent:
    # they ride the returned metadata on acceptance and the
    # rejection itself (the _attach_path_redirects channel)
    # otherwise. A parse the caller did not opt into is
    # byte-unchanged.
    path_redirects: list[dict[str, Any]] = []
    if path_redirect:
        path_redirects = _redirect_missing_directory_paths(
            nodes, repo_root, index=index
        )
    # BACKLOG #156: deterministic test-suspect repair-note stamp --
    # when the caller supplies the system's recorded test-suspect
    # determinations for this brief (re-plan deltas only), a delta
    # node whose writes are confined to a judged-defective test
    # file gains the system repair note (differs_by) HERE, before
    # the delta validators judge the attempt, so the #155 waiver
    # can bind to it. The determinations are system-computed (the
    # suspect map), never model text: any differs_by the model
    # emitted was stripped from the raw nodes above. Recorded,
    # never silent: the stamps ride the returned metadata on
    # acceptance and the rejection itself otherwise. A parse the
    # caller did not supply determinations to is byte-unchanged.
    test_suspect_repair_notes: list[dict[str, Any]] = []
    if clause_mode == "delta" and test_suspect_files:
        test_suspect_repair_notes = _stamp_test_suspect_repair_notes(
            nodes, test_suspect_files
        )
    # BACKLOG #164 (A-4): this parse's declaration self-repairs,
    # stamped into the metadata on acceptance and attached to
    # the rejection otherwise (the system-correction channel the
    # stamps above established).
    declaration_self_repairs: list[dict[str, Any]] = []
    relabeled_nodes = _relabel_nodes_for_errors(nodes, id_labels)
    records, cheap = _collect_plan_error_records(
        relabeled_nodes,
        repo_root,
        goal_text,
        workspace,
        index=index,
        modules=module_cache,
        contract=effective_contract,
        clauses=clauses if clauses is not None else _CLAUSES_UNSUPPLIED,
        skeleton=skeleton,
        clause_mode=clause_mode,
        clause_required=clause_required,
        clause_probe_failures=clause_probe_failures,
        clause_verify_only=clause_verify_only,
        clause_facts=clause_facts,
        test_suspect_files=test_suspect_files,
        extra_written=extra_written,
    )
    records = contract_records + records
    if skeleton:
        # Campaign build #5: a content-less write node must declare
        # how its content will be filled (the skeleton's content
        # intent). A write node that already carries content or an
        # edit form is pre-filled and needs no intent.
        records = records + _skeleton_intent_basic_records(relabeled_nodes)
    records = records + _method_surface_records(relabeled_nodes, clauses)
    if records and all(
        record.code == "test_write_in_delta" for record in records
    ):
        # BACKLOG #164 (A-4): the rejection is SOLELY a missing
        # "implements" declaration (the test_write_in_delta
        # class) -- verification #7 run 23 died terminally on ONE
        # such omission. When every offending node's declaration
        # is mechanically derivable from its own writes (its
        # "verifies" declaration), the system annotates it and
        # re-validates ONCE, here, before the rejection counts:
        # a clean re-validation accepts, with the annotations
        # recorded in the plan metadata below; anything else
        # raises the ORIGINAL rejection with the attempt
        # attached. A non-derivable omission never reaches the
        # annotation -- the rejection stands exactly as today.
        annotations = _derivable_implements_annotations(
            relabeled_nodes, repo_root, clauses, clause_required
        )
        if annotations is not None:
            declaration_self_repairs = _apply_implements_annotations(
                nodes, id_labels, annotations
            )
            retry_nodes = _relabel_nodes_for_errors(nodes, id_labels)
            retry_records, retry_cheap = _collect_plan_error_records(
                retry_nodes,
                repo_root,
                goal_text,
                workspace,
                index=index,
                modules=module_cache,
                contract=effective_contract,
                clauses=(
                    clauses if clauses is not None else _CLAUSES_UNSUPPLIED
                ),
                skeleton=skeleton,
                clause_mode=clause_mode,
                clause_required=clause_required,
                clause_probe_failures=clause_probe_failures,
                clause_verify_only=clause_verify_only,
                clause_facts=clause_facts,
                test_suspect_files=test_suspect_files,
                extra_written=extra_written,
            )
            retry_records = contract_records + retry_records
            if skeleton:
                retry_records = retry_records + _skeleton_intent_basic_records(
                    retry_nodes
                )
            retry_records = retry_records + _method_surface_records(
                retry_nodes, clauses
            )
            if not retry_records:
                records, cheap = retry_records, retry_cheap
    if records:
        rejection = _numbered_rejection(records, cheap=cheap)
        if intent_corrections:
            _attach_intent_corrections(rejection, intent_corrections)
        if impact_synthesis:
            _attach_impact_synthesis(rejection, impact_synthesis)
        if clause_id_normalizations:
            _attach_clause_id_normalizations(
                rejection, clause_id_normalizations
            )
        if test_suspect_repair_notes:
            _attach_test_suspect_repair_notes(
                rejection, test_suspect_repair_notes
            )
        if declaration_self_repairs:
            _attach_declaration_self_repairs(
                rejection, declaration_self_repairs
            )
        if suite_relocations:
            _attach_suite_relocations(rejection, suite_relocations)
        if path_redirects:
            _attach_path_redirects(rejection, path_redirects)
        raise rejection

    metadata = payload.get("metadata")
    if not isinstance(metadata, dict):
        metadata = {"estimated_steps": len(nodes)}
    # The module contract key is system-owned (the status /
    # differs_by rule): the validated contract — or the pin — is
    # the only value that may sit under it; a model-supplied one is
    # discarded, never trusted as a pin.
    if effective_contract:
        metadata[CONTRACT_METADATA_KEY] = effective_contract
    else:
        metadata.pop(CONTRACT_METADATA_KEY, None)
    # The intent-corrections key is system-owned like the module
    # contract key (campaign build #11): stamped from this parse's
    # own corrections — a model-supplied value under it never
    # survives, and a parse that corrected nothing carries none.
    metadata.pop(INTENT_CORRECTIONS_METADATA_KEY, None)
    if intent_corrections:
        metadata[INTENT_CORRECTIONS_METADATA_KEY] = intent_corrections
    # The impact-check synthesis key is system-owned the same way
    # (campaign build #26): stamped from this parse's own
    # synthesis — a model-supplied value under it never survives,
    # and a parse that synthesized nothing carries none.
    metadata.pop(IMPACT_CHECK_SYNTHESIS_METADATA_KEY, None)
    if impact_synthesis:
        metadata[IMPACT_CHECK_SYNTHESIS_METADATA_KEY] = impact_synthesis
    # The clause-id normalizations key is system-owned the same
    # way (campaign build #28): stamped from this parse's own
    # repairs — a model-supplied value under it never survives,
    # and a parse that repaired nothing carries none.
    metadata.pop(CLAUSE_ID_NORMALIZATIONS_METADATA_KEY, None)
    if clause_id_normalizations:
        metadata[CLAUSE_ID_NORMALIZATIONS_METADATA_KEY] = (
            clause_id_normalizations
        )
    # The identity-edit declarations key is system-owned the same
    # way (bundle #143): stamped from this parse's own re-plan
    # skeleton amnesty — a model-supplied value under it never
    # survives, and a parse that declared nothing carries none.
    metadata.pop(IDENTITY_EDIT_DECLARATIONS_METADATA_KEY, None)
    if identity_edit_declarations:
        metadata[IDENTITY_EDIT_DECLARATIONS_METADATA_KEY] = (
            identity_edit_declarations
        )
    # The test-suspect repair-notes key is system-owned the same
    # way (BACKLOG #156): stamped from this parse's own stamps --
    # a model-supplied value under it never survives, and a parse
    # that stamped nothing carries none.
    metadata.pop(TEST_SUSPECT_REPAIR_NOTES_METADATA_KEY, None)
    if test_suspect_repair_notes:
        metadata[TEST_SUSPECT_REPAIR_NOTES_METADATA_KEY] = (
            test_suspect_repair_notes
        )
    # The declaration self-repairs key is system-owned the
    # same way (BACKLOG #164, A-4): stamped from this parse's
    # own annotations -- a model-supplied value under it never
    # survives, and a parse that repaired nothing carries none.
    metadata.pop(DECLARATION_SELF_REPAIRS_METADATA_KEY, None)
    if declaration_self_repairs:
        metadata[DECLARATION_SELF_REPAIRS_METADATA_KEY] = (
            declaration_self_repairs
        )
    # The suite relocations key is system-owned the same way
    # (2026-12-15): stamped from this parse's own relocations
    # (or the re-stamps of an earlier phase's records) — a
    # model-supplied value under it never survives, and a parse
    # that relocated nothing carries none.
    metadata.pop(SUITE_RELOCATIONS_METADATA_KEY, None)
    if suite_relocations:
        metadata[SUITE_RELOCATIONS_METADATA_KEY] = suite_relocations
    # The path redirects key is system-owned the same way
    # (2026-12-16): stamped from this parse's own redirects -- a
    # model-supplied value under it never survives, and a parse
    # that redirected nothing carries none.
    metadata.pop(PATH_REDIRECTS_METADATA_KEY, None)
    if path_redirects:
        metadata[PATH_REDIRECTS_METADATA_KEY] = path_redirects

    return nodes, metadata


_CRITERION_TYPES = frozenset(
    {
        CRITERION_EXIT_CODE,
        CRITERION_FILE_EXISTS,
        CRITERION_FILE_MATCHES,
        CRITERION_METRIC,
        CRITERION_TESTS_PASS,
        CRITERION_CUSTOM_CHECK,
    }
)


_COMPARISON_OPS = frozenset({"<", "<=", "==", ">=", ">"})


_CRITERION_SHAPE_EXAMPLE = (
    'criteria MUST be a JSON array (a LIST) of criterion objects, e.g. '
    '[{"type": "exit_code", "equals": 0}]. A node that writes a file uses '
    '[{"type": "file_exists", "path": "<the file the node writes>"}]. '
    'Never a single object like {"tests_pass": true}'
)


def _node_path_strings(node: PlanNode) -> list[str]:
    """All path-like strings a node declares: its inputs and outputs."""
    found: list[str] = []

    def _collect(value: Any) -> None:
        if isinstance(value, str):
            found.append(value)
        elif isinstance(value, dict):
            for item in value.values():
                _collect(item)
        elif isinstance(value, (list, tuple)):
            for item in value:
                _collect(item)

    _collect(node.inputs)
    found.extend(str(item) for item in node.outputs)
    return found


def _criterion_path_is_node_path(criterion_path: str, node: PlanNode) -> bool:
    """True if the criterion path is a file this node itself writes or runs.

    Accepts an exact match, a path appearing inside a declared string
    (e.g. a bash command), or a relative path matching the tail of an
    absolute declared path.
    """
    if not criterion_path:
        return False
    for candidate in _node_path_strings(node):
        if not candidate:
            continue
        if criterion_path == candidate:
            return True
        if criterion_path in candidate:
            return True
        if candidate.endswith("/" + criterion_path):
            return True
    return False


def _criterion_path_is_credited(
    criterion_path: str,
    node: PlanNode,
    plan_written: set[str] | None = None,
) -> bool:
    """True if a file criterion path is credited to this node or plan.

    The crediting rule (cycle 10): the path is one of the node's own
    declared strings (the historical per-node rule), OR it names —
    under _same_path's spelling-insensitive comparison — a file the
    node itself demonstrably writes (_node_written_paths: a relative
    redirect/download target in its command credits the absolute
    criterion path naming the same file), OR, when the caller threads
    the plan's written set in, a file ANY node in the plan
    demonstrably writes. Declared outputs alone are not a write and
    earn nothing here beyond the historical substring rule: a bare
    stdout command (curl with no redirect and no -o) writes no file,
    however the outputs list describes it.
    """
    if _criterion_path_is_node_path(criterion_path, node):
        return True
    for target in _node_written_paths(node):
        if _same_path(criterion_path, target):
            return True
    if plan_written:
        for target in plan_written:
            if _same_path(criterion_path, target):
                return True
    return False


def _custom_checker_registry_text() -> str:
    """The registered custom checkers, as error text (cycle 9).

    Derived from the live registry at call time: the names verbatim
    when any are registered; an explicit unavailability statement when
    none are — which is every production run today (register_checker
    has no production caller, and the planner prompt already bans the
    type without saying why or what to use instead — qwen2.5-coder
    reached for it in 4 nodes across 2 outputs, twice with a "command"
    it expected to be run). When the registry is empty the text names
    the alternatives, including exit_code with its own "command" —
    the capability the model was actually reaching for.
    """
    names = sorted(custom_checkers())
    if names:
        return "registered checkers: " + ", ".join(repr(n) for n in names)
    return (
        "no custom checkers are registered, so custom_check is "
        "unavailable — use exit_code (a criterion may carry its own "
        "'command'), file_exists, file_matches, metric, or tests_pass "
        "instead"
    )


_FILE_CRITERION_GUIDANCE = (
    "name a file some node in the plan demonstrably writes (a "
    "scaffold/file_writer target, a heredoc target, a bash redirect, "
    "a download target such as curl -o or wget -O, a tee target, a "
    "dd of= target, a cp/mv destination, or a touch target), a file a "
    "node runs or reads in its command, or a file that already "
    "exists — to verify a live endpoint response, use an exit_code "
    "criterion on the node whose command curls the endpoint instead: "
    "stdout is the response and a bare curl writes no file"
)


def _usable_criterion_error(
    criterion: Any,
    node: PlanNode,
    repo_root: str | Path | None = None,
    plan_written: set[str] | None = None,
) -> str | None:
    """Return an error string if the criterion is unusable, else None.

    ``plan_written`` (cycle 10) is the plan's demonstrable written set
    (the union of _node_written_paths over every node), threaded in by
    _collect_plan_error_records: a file_exists/file_matches path is
    also usable when some node in the plan demonstrably writes that
    file (an earlier node's redirect, download target, tee target, or
    heredoc target), even when the checking node never names it. None
    (direct calls) keeps the per-node rule exactly as before.
    """
    if not isinstance(criterion, dict):
        return f"criterion is not an object: {criterion!r}"
    ctype = criterion.get("type")
    if ctype not in _CRITERION_TYPES:
        if ctype is None:
            # A criterion object with no "type" at all — the usual shape
            # of a coerced bare-dict guess (retry #6). Name the shape
            # instead of just the missing key, so the repair round can
            # fix it in one go.
            return f"criterion has no 'type': {_CRITERION_SHAPE_EXAMPLE}"
        return (
            f"unknown criterion type: {ctype!r} — the criterion types "
            f"are: {', '.join(sorted(_CRITERION_TYPES))}"
        )
    if ctype == CRITERION_EXIT_CODE:
        # Retry #23: an exit_code criterion with a `command` measures
        # that command (see measure._eval_exit_code) — the command is
        # a bash command too, so its interpreter must exist. A bare
        # criterion (no command) measures the node command's exit code
        # — that is the explicit default, and it stays valid.
        command = criterion.get("command")
        if command is None:
            return None
        if not isinstance(command, str) or not command.strip():
            return "exit_code criterion 'command' must be a non-empty string"
        interpreter_errors = _bash_interpreter_errors(command, repo_root)
        if interpreter_errors:
            return "; ".join(interpreter_errors)
        return None
    if ctype == CRITERION_FILE_EXISTS:
        path = criterion.get("path")
        if not isinstance(path, str) or not path:
            return "file_exists criterion needs a non-empty 'path'"
        if not _criterion_path_is_credited(path, node, plan_written):
            return (
                f"file_exists path {path!r} is not a file this node "
                f"writes or runs — {_FILE_CRITERION_GUIDANCE}"
            )
        return None
    if ctype == CRITERION_FILE_MATCHES:
        path = criterion.get("path")
        if not isinstance(path, str) or not path:
            return "file_matches criterion needs a non-empty 'path'"
        if (
            "sha256" not in criterion
            and "json_keys" not in criterion
            and "pattern" not in criterion
        ):
            return (
                "file_matches criterion needs 'sha256', 'json_keys' "
                "or 'pattern'"
            )
        if "pattern" in criterion:
            pattern = criterion["pattern"]
            if not isinstance(pattern, str) or not pattern:
                return (
                    "file_matches criterion 'pattern' must be a "
                    "non-empty string"
                )
            try:
                re.compile(pattern)
            except re.error as exc:
                return (
                    "file_matches criterion 'pattern' is not a valid "
                    f"regular expression: {exc}"
                )
        if not _criterion_path_is_credited(path, node, plan_written):
            return (
                f"file_matches path {path!r} is not a file this node "
                f"writes or runs — {_FILE_CRITERION_GUIDANCE}"
            )
        return None
    if ctype == CRITERION_METRIC:
        name = criterion.get("name")
        if not isinstance(name, str) or not name:
            return "metric criterion needs a non-empty 'name'"
        if criterion.get("op") not in _COMPARISON_OPS:
            return f"metric criterion has unknown op: {criterion.get('op')!r}"
        value = criterion.get("value")
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            return f"metric criterion {name!r} needs a numeric 'value'"
        # Fix 3: the metric must be one the node's claw actually reports.
        # A bash node can never report test_count — that is a plan error,
        # not a measurement to record as "not reported" at execution time.
        claw = node.assigned_claw or ""
        reported = metrics_reported_by(claw)
        if name not in reported:
            if reported:
                return (
                    f"metric criterion {name!r} is not reported by claw {claw!r} "
                    f"(it reports: {', '.join(sorted(reported))})"
                )
            return (
                f"metric criterion {name!r} is not reported by claw {claw!r} "
                "(that claw reports no metrics, so a metric criterion can "
                "never be measured on it — use exit_code (for a live "
                "response check, an exit_code criterion on the node whose "
                "command produces the response, or one carrying its own "
                "'command') or file_exists instead)"
            )
        return None
    if ctype == CRITERION_TESTS_PASS:
        suite = criterion.get("suite")
        if not isinstance(suite, str) or not suite:
            return "tests_pass criterion needs a non-empty 'suite'"
        if (node.inputs or {}).get(SUITE_RELOCATED_INPUT_KEY) == suite:
            # Deterministic relocation (2026-12-15): parse moved
            # this node's own full-suite command onto this
            # criterion and stamped the suite it derived from
            # that command (see _relocate_full_suite_commands).
            # The node DID name the suite — in the command the
            # system rewrote — and the stamp is system-owned
            # (stripped from raw model output in parse), so the
            # criterion is credited exactly for the stamped
            # suite. A model-authored tests_pass naming any
            # other suite is judged by the rule below, unchanged.
            return None
        if not _criterion_path_is_node_path(suite, node):
            # Cycle 9: state the rule in the validator's own terms —
            # qwen2.5-coder named the suite as an absolute directory
            # its command never mentions ("... -s tests"), and the old
            # text named no acceptable form, so the repair round had
            # nothing to steer by.
            return (
                f"tests_pass suite {suite!r} is not a file this node writes or runs"
                " — the suite must be named by this node itself: a test "
                "file this node writes (its file_path, a redirect or "
                "heredoc target) or a path that appears in this node's "
                "command (for example the exact directory its unittest "
                "command runs against); a path only another node "
                "touches does not count"
            )
        return None
    # CRITERION_CUSTOM_CHECK: usable only when the checker is registered.
    name = criterion.get("name")
    if not isinstance(name, str) or not name:
        return (
            "custom_check criterion needs a non-empty 'name' naming a "
            f"registered checker — {_custom_checker_registry_text()}"
        )
    if name not in custom_checkers():
        return (
            f"custom_check {name!r} is not a registered checker — "
            f"{_custom_checker_registry_text()}"
        )
    return None


_KNOWN_SERVICE_PORTS: dict[int, str] = {
    8765: "FreeTalon API",
    11434: "Ollama",
}


_API_ROUTE_NAMES = frozenset(
    {"health", "status", "metrics", "tasks", "resources", "gates", "shutdown"}
)


_PORT_RE = re.compile(r"(?:localhost|127\.0\.0\.1):(\d+)(/[^\s\"']*)?")


_FLAG_PATH_RE = re.compile(r"^-[A-Za-z][^ ]*/")


_GLUED_WORD_GUIDANCE = (
    " To write a multi-line file, use a heredoc "
    "(cat > <path> <<'EOF' ... EOF) or the scaffold claw \u2014 do not use "
    "single-line echo for multi-line content"
)


_PROSE_MARKERS = (
    " the ", " a ", " an ", " to ", " of ", " for ", " that ", " which ",
    " and ", " with ", " in ", " on ", " is ", " are ", " returns ",
    " reports ", " verify ", " check ",
)


_CODE_CITATION_RE = re.compile(
    r"^[^:\s]*\.(?:"
    + "|".join(sorted(s.lstrip(".") for s in CODE_FILE_SUFFIXES))
    + r"):"
)


_SEGMENT_SPLIT_RE = re.compile(r"(?:\n|&&|\|\||;|\||>|<| - )")


def _segment_is_prose(segment: str) -> bool:
    """True when one shell segment is a prose description, not a command.

    A segment is prose when it reads as a sentence: at least four words,
    no shell verb, and either a code citation as its first token
    ("freetalon/api.py:Handler," — a file reference, not an executable)
    or a capitalised first word with sentence markers ("Add a /health
    branch to the do_GET method ..."). Real commands start with a
    lowercase command name (curl, python3, nvidia-smi), a path to an
    executable, or a shell keyword — never with a capitalised English
    word. An assignment first token (VAR=1 ...) is not prose.
    """
    words = segment.split()
    if len(words) < 4:
        return False
    first = words[0]
    if _CODE_CITATION_RE.match(first):
        return True
    if not first[0].isupper() or "=" in first:
        return False
    lowered = f" {segment.lower()} "
    return any(marker in lowered for marker in _PROSE_MARKERS)


def _prose_command_error(shell: str) -> str | None:
    """Return an error if a bash command is prose, not shell — else None.

    Two shapes, both general: a command that is only comments (retry #14
    v2 node-2: "# Define a test command to verify the /health
    endpoint." — a comment does nothing), and a command with a prose
    segment (retry #14 v1 node-1: a description of the edit, node-3: a
    real curl with a " - Verify ..." prose tail). The rejection names
    the grounded move — a heredoc or the scaffold claw with real code —
    the way the anti-fake rejection does. Heredoc bodies are already
    stripped from ``shell`` by the caller, so file content is never
    mistaken for prose.
    """
    stripped = shell.strip()
    if not stripped:
        return None
    content_lines = [
        line.strip()
        for line in stripped.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    if not content_lines:
        return (
            "bash command is only a comment — it does nothing. Write the "
            "edit as a heredoc (cat > <path> <<'EOF' ... EOF) or use the "
            "scaffold claw with real code, and run the result."
        )
    for segment in _SEGMENT_SPLIT_RE.split(shell):
        if _segment_is_prose(segment):
            return (
                f"bash command is prose, not a shell command: "
                f"{segment.strip()!r} — describe nothing; write the edit "
                "as a heredoc (cat > <path> <<'EOF' ... EOF) or use the "
                "scaffold claw with real code, and run the result."
            )
    return None


_SHELL_SKIP_TOKENS = frozenset({
    "cd", "echo", "export", "source", ".", "test", "[", "[[", "true",
    "false", "set", "unset", "eval", "exec", "exit", "return", "shift",
    "trap", "umask", "alias", "unalias", "if", "then", "else", "elif",
    "fi", "for", "while", "until", "do", "done", "case", "esac",
    "function", "select", "time", "coproc", "{", "}",
})


_INTERPRETER_SEGMENT_RE = re.compile(r"(?:\n|&&|\|\||;|\|)")


def _split_shell_segments(command: str, *, keep_separators: bool = False) -> list[str]:
    """Split a shell command into segments on UNQUOTED separators.

    BACKLOG #153 (Task C run 3 at f4b8b61): the pre-#153 splitters
    (``_INTERPRETER_SEGMENT_RE`` and the inline ``re.split`` in
    ``_non_worktree_interpreter_word``) split on every ``;`` /
    ``|`` / ``&&`` / ``||`` / newline, including separators inside
    quoted arguments. A ``python3 -c "import x; assert ..."`` probe
    therefore shattered into fragments whose unbalanced quotes made
    ``shlex.split`` fail, and both the interpreter normalizer and
    the delta verify-command validator silently skipped the one
    fragment carrying the interpreter token -- the accepted plan
    kept the bare ``python3`` command and it executed under the
    system interpreter (ModuleNotFoundError: pydantic), spending a
    version's budget on an environment-malformed verify node. This
    splitter tracks single/double quotes and backslash escapes and
    splits only on separators outside quotes. One exception,
    pinned by the retry-#15/#26 fixtures: a newline is a segment
    boundary unless it falls inside DOUBLE quotes -- an
    unterminated heredoc's payload lines are judged as shell
    lines (the mangled Flask heredoc's ``@app.route('/health')``
    line must still surface its path error), while the run-3
    probe form (a double-quoted ``-c`` argument) keeps its
    newlines and semicolons inside the quote. With
    ``keep_separators`` the separators ride as the odd-indexed
    parts, mirroring ``_INTERPRETER_SEGMENT_SPLIT_RE.split`` so a
    command reassembles byte-identically apart from rewritten
    tokens.
    """
    parts: list[str] = []
    buf: list[str] = []
    i = 0
    in_single = False
    in_double = False
    while i < len(command):
        ch = command[i]
        if ch == "\n" and not in_double:
            parts.append("".join(buf))
            buf = []
            if keep_separators:
                parts.append(ch)
            i += 1
            continue
        if in_single:
            buf.append(ch)
            if ch == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            buf.append(ch)
            if ch == "\\" and i + 1 < len(command):
                buf.append(command[i + 1])
                i += 2
                continue
            if ch == '"':
                in_double = False
            i += 1
            continue
        if ch == "\\" and i + 1 < len(command):
            buf.append(ch)
            buf.append(command[i + 1])
            i += 2
            continue
        if ch == "'":
            in_single = True
            buf.append(ch)
            i += 1
            continue
        if ch == '"':
            in_double = True
            buf.append(ch)
            i += 1
            continue
        sep = None
        if command.startswith("&&", i) or command.startswith("||", i):
            sep = command[i : i + 2]
        elif ch in ";|":
            sep = ch
        if sep is not None:
            parts.append("".join(buf))
            buf = []
            if keep_separators:
                parts.append(sep)
            i += len(sep)
            continue
        buf.append(ch)
        i += 1
    parts.append("".join(buf))
    return parts
