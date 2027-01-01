"""Core exceptions, dataclasses, and module constants."""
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


def _plan_id_for_intent(intent: TaskIntent) -> str:
    digest = hashlib.sha256(intent.model_dump_json().encode("utf-8")).hexdigest()
    return f"plan-{digest[:12]}"


def _normalized_node_sort_key(node_id: str) -> int:
    return int(node_id.split("-")[1])


_NODE_SHAPE_EXAMPLE = NODE_SHAPE_EXAMPLE


_DEPENDS_ON_SHAPE = (
    '"depends_on" lists NODE IDS only — the "id" of an earlier node in the '
    'same plan (e.g. "step_1"), never an output name (like '
    '"endpoint_implemented"), never a file path, never a description. '
    'A node that needs another node\'s output depends on that node\'s id. '
    'Root nodes use "depends_on": [].'
)


def _schema_error_text(label: str, err: dict[str, Any]) -> str:
    """One pydantic validation error as a plain sentence naming the field."""
    loc = err.get("loc", ())
    field = ".".join(str(part) for part in loc) if loc else ""
    err_type = err.get("type", "")
    if err_type == "missing":
        return f"Planner node {label} is missing required field '{field}'."
    if err_type == "extra_forbidden":
        return (
            f"Planner node {label} has an unknown field '{field}' — "
            f"PlanNodes have no '{field}' field."
        )
    if field:
        return (
            f"Planner node {label} has an invalid value for '{field}': "
            f"{err.get('msg', '')}."
        )
    return (
        f"Planner node {label} is not a valid node object: "
        f"{err.get('msg', '')}."
    )


class CheapRejectionError(LLMResponseError):
    """A planner rejection cheap enough to re-prompt without spending the repair budget.

    Retry #12: the first two planner attempts were an empty plan
    (``{"nodes": []}``) and an echo fake, and they spent the whole
    repair budget (max 2) before the third attempt's single-error,
    repairable Flask rejection ever arrived — so the model never got a
    repair round for it. A rejection is cheap when the output is
    degenerate (no plan at all) or its only errors are stand-in /
    code-overwrite fakes: re-prompting costs the model nothing to fix,
    so the repair loop re-prompts for free, up to a small cap, instead
    of burning a repair round. Retry #17: the model followed the
    grounded skeleton shape but filled it with placeholder comments,
    and the placeholder rejection spent the last repair round — so a
    rejection whose only errors are placeholder scaffolds is cheap
    too: a comment stub costs the model nothing to replace with real
    code. A subclass of LLMResponseError, so callers that catch
    LLMResponseError are unaffected.
    """


class EmptyPlanError(CheapRejectionError):
    """An empty plan ({"nodes": []}) — a degenerate output, not a plan.

    Retry #16: the re-planner returned empty plans 5 times in a row after
    an informative failure, and the escalation carried no grounded
    guidance. A distinct subclass lets the repair loop tell an empty reply
    from any other cheap rejection, so a run of empties can be answered
    with a concrete grounded skeleton instead of the same rejection again.
    A subclass of CheapRejectionError, so the free re-prompt accounting
    and every caller that catches CheapRejectionError are unaffected.
    """


class StuckRepairError(LLMResponseError):
    """The repair loop stopped: the same rejection kept recurring.

    Cycle 2 (steal #5, OpenHands' StuckDetector): when one planning
    call rejects the model's output with the identical structured
    error signature (same codes on the same nodes) for the third
    time, further repair prompts are not steering — they are the
    loop ping-ponging on a defect it cannot fix by re-asking. The
    repair loop raises this instead of spending the remaining
    attempts, so the failure escalates to the loop's judge / re-plan
    path with the repeated defect named. A subclass of
    LLMResponseError, so every caller that treats a planning failure
    as an escalation is unaffected; the repeated rejection's
    PlanError records ride along on ``plan_errors``.
    """


STAGE_SCHEMA = "schema"


STAGE_MATERIALIZE = "materialize"


STAGE_VALIDATE = "validate"


@dataclass(frozen=True)
class PlanError:
    """One structured planner rejection error."""

    code: str
    message: str
    node_id: str | None = None
    stage: str = STAGE_VALIDATE

    def __str__(self) -> str:
        return self.message


_NODE_ID_PREFIX_RE = re.compile(r"^Planner node '([^']+)'")


def _node_id_from_message(message: str) -> str | None:
    """The node a validator message belongs to, from its own prefix.

    Every per-node validator message opens with "Planner node '<id>'"
    — the convention is ours and total, so the aggregator can attribute
    records without changing any validator's return shape.
    """
    match = _NODE_ID_PREFIX_RE.match(message)
    return match.group(1) if match else None


def _error_records(
    code: str, messages: Collection[str], stage: str = STAGE_VALIDATE
) -> list[PlanError]:
    """Wrap one validator's messages as PlanError records with its code."""
    return [
        PlanError(
            code=code,
            message=message,
            node_id=_node_id_from_message(message),
            stage=stage,
        )
        for message in messages
    ]


def _error_records_with_validator_attribution(
    code: str, messages: Collection[str], stage: str = STAGE_VALIDATE
) -> list[PlanError]:
    """_error_records with validator-carried node attribution.

    Attribution fix (2026-12-18): per-node clause validators open
    their messages ``node '<id>' ...``, a form the historical
    extractor (``Planner node '<id>'`` only) reads as no node.
    This wrapper attributes those records to the node their own
    message names. Callers gate it behind
    FREETALON_LOCALIZED_RECOVERY_ENABLED, so flag-off records are
    byte-identical to _error_records.
    """
    return [
        PlanError(
            code=code,
            message=message,
            node_id=_node_id_from_message(message)
            or validator_node_id_from_message(message),
            stage=stage,
        )
        for message in messages
    ]


def _attach_plan_errors(
    exc: LLMResponseError, records: Collection[PlanError]
) -> LLMResponseError:
    """Attach structured error records to a rejection about to be raised."""
    exc.plan_errors = list(records)  # type: ignore[attr-defined]
    return exc


def _attach_intent_corrections(
    exc: LLMResponseError, corrections: Collection[dict[str, Any]]
) -> LLMResponseError:
    """Attach this attempt's skeleton-intent corrections to a rejection.

    Campaign build #11: parse corrects a skeleton write node's
    declared content intent deterministically when it contradicts
    the tree (see _correct_skeleton_intents); when the attempt is
    still rejected for other defects, the corrections ride the
    exception — the _attach_plan_errors channel — so the repair
    loop can persist them in the attempt record (build #9) and
    name them in the repair brief's target-facts block instead of
    the correction vanishing with the discarded candidate.
    """
    exc.intent_corrections = list(corrections)  # type: ignore[attr-defined]
    return exc


def _attach_impact_synthesis(
    exc: LLMResponseError, records: Collection[dict[str, Any]]
) -> LLMResponseError:
    """Attach this attempt's impact-check synthesis to a rejection.

    Campaign build #26: parse synthesizes the impact-check
    companion a justified whole-file override is missing (see
    _synthesize_impact_checks); when the attempt is still rejected
    for other defects, the synthesis rides the exception on the
    _attach_intent_corrections channel, so the repair round's
    record shows the companion was already supplied and the model
    is not asked to re-derive it.
    """
    exc.impact_check_synthesis = list(records)  # type: ignore[attr-defined]
    return exc


def _attach_clause_id_normalizations(
    exc: LLMResponseError, records: Collection[dict[str, Any]]
) -> LLMResponseError:
    """Attach this attempt's clause-id normalizations to a rejection.

    Campaign build #28: parse rewrites a declared clause id that
    unambiguously truncates one frozen id (see
    normalize_clause_id_declarations in contract_clauses); when
    the attempt is still rejected for other defects, the repairs
    ride the exception on the _attach_intent_corrections channel,
    so the repair round's record shows the ids were already
    repaired and the model is not asked to re-derive them.
    """
    exc.clause_id_normalizations = list(records)  # type: ignore[attr-defined]
    return exc


def _attach_suite_relocations(
    exc: LLMResponseError, records: Collection[dict[str, Any]]
) -> LLMResponseError:
    """Attach this attempt's full-suite relocations to a rejection.

    Deterministic relocation (2026-12-15): on the full-plan path,
    parse moves a bash node's mid-plan full-suite command onto a
    tests_pass criterion (see _relocate_full_suite_commands); when
    the attempt is still rejected for other defects, the
    relocations ride the exception on the
    _attach_intent_corrections channel, so the repair round's
    record shows the suite run was already relocated and the
    model is not asked to re-derive the move.
    """
    exc.suite_relocations = list(records)  # type: ignore[attr-defined]
    return exc


def _attach_path_redirects(
    exc: LLMResponseError, records: Collection[dict[str, Any]]
) -> LLMResponseError:
    """Attach this attempt's missing-directory redirects to a rejection.

    Deterministic path redirect (2026-12-16, QUEUE #177 first
    slice): on the full-plan path, parse rewrites a write target
    under the nonexistent freetalon/tests/ directory onto the
    repo's real tests/ directory before validation judges the
    attempt (see _redirect_missing_directory_paths); when the
    attempt is still rejected for other defects, the redirects
    ride the exception on the same channel as the suite
    relocations, so the repair round's record shows the path was
    already corrected and the model is not asked to re-derive it.
    """
    exc.path_redirects = list(records)  # type: ignore[attr-defined]
    return exc


def _path_redirect_block(records):
    """Render this attempt's path redirects for the repair prompt.

    Fix for the ebed588 gate collision (2026-12-16): the redirect
    rewrites the bad target before validation, so the
    missing-directory rejection naming the original path never
    fires and a repair prompt built only from the remaining
    errors never names it -- breaking the grounded-repair
    contract (the repair prompt must name the original bad
    path, e.g. freetalon/tests/test_api.py). This note surfaces
    the from-path on the repair prompt: the model is told the
    path was already corrected, what it was, and what to use
    instead, and is not asked to re-derive the move.
    """
    if not records:
        return ""
    lines = [
        "\nPATH REDIRECT ALREADY APPLIED -- the following write "
        "target(s) named a directory that does not exist and "
        "were redirected by the system before validation; do "
        "not re-emit the original path, use the corrected path "
        "instead:"
    ]
    for entry in records:
        lines.append(
            f"  node {entry.get('node', '?')}: "
            f"{entry.get('from_path', '?')} -> {entry.get('to_path', '?')}"
        )
    return "\n".join(lines) + "\n"


def _attach_test_suspect_repair_notes(
    exc: LLMResponseError, records: Collection[dict[str, Any]]
) -> LLMResponseError:
    """Attach this attempt's test-suspect repair notes to a rejection.

    BACKLOG #156: parse stamps a system repair note (differs_by)
    onto a re-plan delta node whose writes are confined to a test
    file the system's own test-suspect determination judged
    defective (see _stamp_test_suspect_repair_notes); when the
    attempt is still rejected for other defects, the notes ride
    the exception on the _attach_intent_corrections channel, so
    the repair round's record shows the waiver was already
    supplied and the model is not asked to re-derive it.
    """
    exc.test_suspect_repair_notes = list(records)  # type: ignore[attr-defined]
    return exc


def _attach_declaration_self_repairs(
    exc: LLMResponseError, records: Collection[dict[str, Any]]
) -> LLMResponseError:
    """Attach this attempt's declaration self-repairs to a rejection.

    BACKLOG #164 (A-4): parse annotates a mechanically derivable
    missing "implements" declaration and re-validates (see
    _derivable_implements_annotations); when the re-validation
    still rejects, the annotations ride the exception on the
    _attach_intent_corrections channel, so the repair round's
    record shows the declarations were already derived and the
    model is not asked to re-derive them.
    """
    exc.declaration_self_repairs = list(records)  # type: ignore[attr-defined]
    return exc


def _single_error_rejection(code: str, message: str, stage: str) -> LLMResponseError:
    """An LLMResponseError carrying exactly one structured record."""
    return _attach_plan_errors(
        LLMResponseError(message),
        [PlanError(code=code, message=message, stage=stage)],
    )


def _numbered_rejection(
    records: Collection[PlanError], *, cheap: bool = False, suffix: str = ""
) -> LLMResponseError:
    """The house numbered rejection, built from structured records.

    The message format is the one the repair loop has always received
    ("rejected with N errors — fix ALL of them:" + numbered lines +
    an optional shape suffix); the records ride along on the exception
    so the repair loop can steer off their codes.
    """
    records = list(records)
    noun = "error" if len(records) == 1 else "errors"
    lines = "\n".join(
        f"{index}. {record.message}"
        for index, record in enumerate(records, start=1)
    )
    message = (
        f"Planner output was rejected with {len(records)} {noun} — "
        f"fix ALL of them:\n{lines}{suffix}"
    )
    exc: LLMResponseError = (
        CheapRejectionError(message) if cheap else LLMResponseError(message)
    )
    return _attach_plan_errors(exc, records)


class _ModuleSourceCache:
    """Per-parse cache of existing-module sources and definition names.

    The validators each used to re-read and re-parse the same module
    files (api.py was parsed by the repo index, the overwrite guard,
    and the code-append check on every parse_planner_response call).
    One cache is created per call and threaded through the aggregator,
    so each module file is read and parsed at most once per parse;
    validators called directly (tests) pass no cache and get a fresh
    one, with identical results.
    """

    def __init__(self) -> None:
        self._sources: dict[Path, str | None] = {}
        self._def_names: dict[Path, list[str]] = {}

    def source(self, path: Path) -> str | None:
        """The file's text, or None when it cannot be read (missing)."""
        if path not in self._sources:
            try:
                self._sources[path] = path.read_text(encoding="utf-8")
            except OSError:
                self._sources[path] = None
        return self._sources[path]

    def def_names(self, path: Path) -> list[str]:
        """The file's qualified definition names ([] when unreadable)."""
        if path not in self._def_names:
            source = self.source(path)
            self._def_names[path] = (
                qualified_def_names(source) if source is not None else []
            )
        return self._def_names[path]


def _lenient_node_view(raw: Any, position: int) -> SimpleNamespace | None:
    """A duck-typed view of a raw node dict for checks that only read
    claw/inputs/criteria/id — usable before PlanNode validation passes.

    Retry #13 attempt 2: the echo fake had integer ids, so
    _validate_raw_nodes raised a schema error before the stand-in check
    in _collect_plan_errors ever ran, and the fake spent a repair round
    instead of a free re-prompt. The view exposes exactly what
    _static_standin_errors reads (assigned_claw, inputs, criteria, id)
    with defensive defaults, so the stand-in check can run on raw nodes
    even when their shape is wrong. Non-dict entries have no view.
    """
    if not isinstance(raw, dict):
        return None
    raw_id = raw.get("id")
    if isinstance(raw_id, str):
        label = raw_id
    elif raw_id is not None:
        label = str(raw_id)
    else:
        label = f"position {position}"
    inputs = raw.get("inputs")
    if not isinstance(inputs, dict):
        inputs = {}
    criteria = raw.get("criteria")
    if isinstance(criteria, dict):
        criteria = [criteria]
    elif not isinstance(criteria, list):
        criteria = []
    outputs = raw.get("outputs")
    if isinstance(outputs, str):
        outputs = [outputs]
    elif not isinstance(outputs, list):
        outputs = []
    return SimpleNamespace(
        id=label,
        assigned_claw=raw.get("assigned_claw") or "",
        inputs=inputs,
        criteria=criteria,
        outputs=outputs,
    )
