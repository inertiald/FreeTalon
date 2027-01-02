"""Stuck/oscillation detection, attempt sink, two-pass completion, and _call_llm_with_repair."""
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

from .parsing import (
    _COMPARISON_OPS,
)
from .scaffolding import (
    _WORKTREE_TEST_RUNNER_CONSTRAINT,
)
from .validators_contract import (
    SKELETON_CONTENT_INTENTS,
)


def _stuck_repair_error(
    exc: LLMResponseError,
    signature: frozenset,
    count: int,
) -> StuckRepairError:
    """The escalation raised when a repair loop is stuck (steal #5)."""
    codes = sorted({code for code, _node_id, _payload in signature})
    stuck = StuckRepairError(
        "Repair loop stuck: the same rejection "
        f"({', '.join(codes)}) has now occurred {count} times in "
        "a row in this planning call — the model is repeating the "
        "same defect instead of fixing it, so repairs stop here "
        "and the failure escalates to re-planning. "
        f"Last rejection: {exc}"
    )
    return _attach_plan_errors(
        stuck, getattr(exc, "plan_errors", None) or []
    )


def _signature_oscillation(
    history: list[frozenset],
) -> tuple[frozenset, frozenset] | None:
    """The period-2 cycle at the tail of a signature history.

    BACKLOG #160 (F4): returns (A, B) when the last four signatures
    are A, B, A, B with A != B, else None. The streak detector
    above cannot see this shape — every alternation resets its
    streak — yet it is the same stuckness one period wider:
    verification run 4 at 5d2ec08 alternated a coverage-complete
    but inapplicable-edit skeleton with an applicable-edit but
    coverage-partial one (scoped_edit / clause_coverage, A/B/A/B/A)
    and burned the whole per-call budget without ever merging the
    two halves.
    """
    if len(history) < 4:
        return None
    first, second, third, fourth = history[-4:]
    if first == third and second == fourth and first != second:
        return first, second
    return None


def _oscillation_repair_error(
    exc: LLMResponseError,
    first: frozenset,
    second: frozenset,
) -> StuckRepairError:
    """The escalation raised when a repair loop oscillates (F4).

    The same escalation class the stuck path raises, with the
    merge instruction the diagnosis named: each half of the cycle
    held a property the other lacked, so the escaping plan is the
    conjunction, stated at the point of escalation where the
    re-plan brief's feedback channels carry it.
    """
    def _codes(signature: frozenset) -> str:
        return ", ".join(
            sorted({code for code, _node_id, _payload in signature})
        )

    stuck = StuckRepairError(
        "Repair loop oscillating: this planning call is cycling "
        f"between two rejections — ({_codes(first)}) and "
        f"({_codes(second)}) have now alternated twice "
        "(A/B/A/B) — each attempt fixes the named rejection and "
        "regresses the property the other attempt held, so the "
        "cycle breaks here and the failure escalates to "
        "re-planning. The escaping plan holds BOTH properties at "
        "once: emit the shape that satisfied the first rejection "
        "AND the shape that satisfied the second, merged in a "
        f"single plan. Last rejection: {exc}"
    )
    return _attach_plan_errors(
        stuck, getattr(exc, "plan_errors", None) or []
    )


def _localized_recovery_blocked_error(
    exc: LLMResponseError,
    decision: Any,
    delta_accounting: Any = None,
) -> LocalizedRecoveryBlockedError:
    """The terminal exit a blocked recovery decision raises.

    Localized recovery (2026-12-18, consultation 2026-12-17):
    a rejection signature that returned after its policy switch
    is not repaired again and not escalated into another
    whole-plan re-emission asked in the same words -- the call
    stops with the signature recorded as blocked, and the
    run-level machinery decides the route change (rollback /
    blocked status) from a named, structured failure.
    """
    codes = ", ".join(decision.joint_codes)
    blocked = LocalizedRecoveryBlockedError(
        "Localized recovery blocked: the rejection "
        f"({codes}) returned after its policy switch "
        f"({decision.reason}) -- the same repair is not asked "
        "again, and this planning call stops instead of "
        "spending its remaining repairs re-emitting the whole "
        f"plan against a closed route. Last rejection: {exc}",
        decision=decision,
    )
    _attach_plan_errors(
        blocked, getattr(exc, "plan_errors", None) or []
    )
    # Attribution fix (2026-12-18): a blocked episode returns no
    # plan, so the delta accounting persists on the terminal
    # exception itself (pure metadata; see attach_delta_accounting).
    attach_delta_accounting(blocked, delta_accounting)
    return blocked


def _rejection_error_dicts(exc: BaseException) -> list[dict[str, Any]]:
    """A rejection exception as plain record dicts for the trail.

    Structured PlanError records keep their code / node / stage /
    message; an exception carrying no records (a backend failure,
    a formatter crash) becomes one record naming its type, so the
    recorded reason always says something concrete.
    """
    records = getattr(exc, "plan_errors", None) or []
    if records:
        return [
            {
                "code": record.code,
                "node_id": record.node_id,
                "stage": record.stage,
                "message": record.message,
            }
            for record in records
        ]
    return [
        {
            "code": type(exc).__name__,
            "node_id": None,
            "stage": None,
            "message": str(exc),
        }
    ]


def _contract_constrained_reask(
    system_prompt: str,
    user_prompt: str,
    settings: LLMSettings,
    *,
    omitted: list[str],
    goal_text: str | None,
    workspace: str | None,
    repo_root: str | Path | None,
    formatter: FormatterSettings | None,
    baseline_paths: set[str] | None,
    baseline_installs: bool,
    endorsed_paths: set[str],
    clauses: list[dict[str, Any]] | None = None,
    clause_mode: str = "full",
    clause_required: Collection[str] | None = None,
    clause_probe_failures: Collection[dict[str, Any]] | None = None,
) -> tuple[tuple[list[PlanNode], dict[str, Any]] | None, dict[str, Any]]:
    """One contract-required re-ask (L1, 2026-11-23).

    The cross-model consultation's top mechanism, in the shape
    this stack can enforce: the same planning prompt plus a
    declaration demand, under the envelope schema variant that
    makes "contract" a required key (minItems 1), so Ollama's
    constrained decoding cannot produce the envelope without
    the array. The prompt names the modules the accepted plan
    coupled without declaring — system-computed facts about the
    plan's own coupling, not the model's rejected text (the
    repair loop's no-echo rule stands: the failed output itself
    is never re-shown).

    The re-asked plan is adopted ONLY when it parses clean,
    declares every coupled module itself (no derivation fill),
    and passes the same scope lock the accepted plan passed.
    Anything else returns None and the accepted plan — its
    contract completed by derivation — stands. Constraint
    guarantees presence, not quality: the declaration is judged
    by the same validators as any other, and a hollow or
    incoherent one fails parse like any other plan.

    Returns (adopted, record): ``adopted`` is the (nodes,
    metadata) pair when the re-asked plan qualifies, else None.
    ``record`` is the outcome either way — {"outcome":
    "adopted"} or {"outcome": "rejected", "gate": <the gate
    that stopped it>, ...} carrying the concrete failing detail
    (the parse rejection's structured errors, the still-omitted
    module list, or the scope lock's records). The caller writes
    the record into the accepted plan's metadata under
    CONTRACT_REASK_METADATA_KEY, which the plan state store
    persists. Before the record existed, every rejection path
    below returned a bare None and exam re-arm #3's non-adoption
    was recoverable only by replaying the raw output against a
    reconstructed tree.
    """
    module_list = ", ".join(omitted)
    reask_prompt = (
        f"{user_prompt}\n\n"
        "CONTRACT DECLARATION REQUIRED: a previous attempt at "
        "this plan coupled NEW Python modules without declaring "
        f"them ({module_list}). Your plan object MUST include a "
        "top-level \"contract\" array, placed BEFORE \"nodes\": "
        "one entry per NEW module another file in the plan "
        "imports from, each with \"module\", \"defines\" (every "
        "public name other files rely on, as BARE names only: a "
        "method another file calls is listed by its bare method "
        "name — \"register\", never \"PairingStore.register\") "
        "and \"statuses\" (the exact status strings the modules "
        "use). Declare the contract for the modules "
        "YOUR plan couples, then make every file match it "
        "exactly.\n\n"
        "JSON Output:"
    )
    try:
        reask_settings = dataclass_replace(
            settings,
            format_schema=plan_envelope_schema(require_contract=True),
            format_mode="schema",
        )
        reask_text = call_llm(
            system_prompt, reask_prompt, settings=reask_settings
        )
        if formatter is not None:
            reask_text = reformat_plan_output(
                reask_text, settings, formatter
            )
    except Exception as exc:
        return None, {
            "outcome": "rejected",
            "gate": "call",
            "errors": _rejection_error_dicts(exc),
        }
    try:
        new_nodes, new_metadata = parse_planner_response(
            reask_text,
            goal_text=goal_text,
            workspace=workspace,
            repo_root=repo_root,
            pinned_contract=None,
            clauses=clauses,
            clause_mode=clause_mode,
            clause_required=clause_required,
            clause_probe_failures=clause_probe_failures,
        )
    except Exception as exc:
        return None, {
            "outcome": "rejected",
            "gate": "parse",
            "errors": _rejection_error_dicts(exc),
        }
    still_omitted = _contract_omitted_modules(
        new_nodes, reask_text, repo_root
    )
    if still_omitted:
        return None, {
            "outcome": "rejected",
            "gate": "omitted_modules",
            "modules": still_omitted,
        }
    if baseline_paths is not None:
        scope_error = _scope_widening_error(
            new_nodes,
            baseline_paths,
            baseline_installs,
            endorsed_paths,
            repo_root,
            workspace=workspace,
        )
        if scope_error is not None:
            return None, {
                "outcome": "rejected",
                "gate": "scope_lock",
                "errors": _rejection_error_dicts(scope_error),
            }
    return (new_nodes, new_metadata), {"outcome": "adopted"}


ATTEMPT_ANCHORING_METADATA_KEY = "attempt_anchoring"


_ANCHOR_FACT_FILE_CAP = 4


def _fact_file_list(paths: list[str]) -> str:
    """A bounded rendering of a fact's file list ("a, b, +2 more")."""
    if not paths:
        return "none"
    shown = ", ".join(paths[:_ANCHOR_FACT_FILE_CAP])
    if len(paths) > _ANCHOR_FACT_FILE_CAP:
        shown += f", +{len(paths) - _ANCHOR_FACT_FILE_CAP} more"
    return shown


def _plan_attempt_facts(
    response_text: str,
    error_records: Collection[PlanError],
    repo_root: str | Path | None,
    clauses: list[dict[str, Any]] | None,
    clause_required: Collection[str] | None = None,
) -> dict[str, Any]:
    """Deterministic shape facts about one rejected plan attempt.

    Read leniently from the raw output (the _response_write_scope
    pattern — the output may be too malformed for PlanNode
    validation; that is why it was rejected): the error codes come
    from the rejection's structured records; the clause counts from
    the nodes' own inputs.clauses declarations, counting only IDs
    in the frozen list (an invented ID is not coverage); the write
    split from _node_written_paths, classified by _is_test_file_path
    and by existence on disk; a full-content scaffold is a scaffold /
    file_writer node carrying "content" with neither "anchor" nor
    "edits" (the two edit forms are modifications, not scaffolds).
    Never raises: any extraction failure returns the error codes
    alone, so the repair loop's bookkeeping cannot mask the
    rejection it describes.

    Campaign build #7: when the call is a re-plan (``clause_required``
    given — the brief's open-clause set), the facts also carry the
    delta measures the delta rule judges: how many of the required
    clauses the attempt implemented / verified, and how many of its
    nodes declared a clause mapping at all (nodes_declared of
    nodes_total). Without them the anchoring could only speak in
    full-coverage terms a delta is not required to meet.
    """
    facts: dict[str, Any] = {
        "errors": sorted({record.code for record in error_records}),
        "clauses_implemented": None,
        "clauses_verified": None,
        "clauses_total": 0,
        "implementation_writes": [],
        "test_writes_new": [],
        "test_writes_existing": [],
        "scaffolded_existing": [],
    }
    try:
        payload = parse_json_object(sanitize_llm_output(response_text))
    except Exception:
        return facts
    nodes_raw = payload.get("nodes") if isinstance(payload, dict) else None
    if not isinstance(nodes_raw, list):
        return facts
    root = resolve_repo_root(repo_root)
    known_clauses: set[str] | None = None
    implemented: set[str] = set()
    verified: set[str] = set()
    if clauses:
        known_clauses = {str(clause.get("id")) for clause in clauses}
        facts["clauses_total"] = len(known_clauses)
    # Campaign build #7: delta-attempt tracking (re-plan calls).
    required_ids: set[str] = set()
    if clause_required:
        required_ids = {str(clause_id) for clause_id in clause_required}
    nodes_total = 0
    nodes_declared = 0
    required_implemented: set[str] = set()
    required_verified: set[str] = set()
    implementation_writes: set[str] = set()
    test_new: set[str] = set()
    test_existing: set[str] = set()
    scaffolded_existing: set[str] = set()
    for position, raw in enumerate(nodes_raw, start=1):
        view = _lenient_node_view(raw, position)
        if view is None:
            continue
        nodes_total += 1
        if clause_required is not None and (
            view.inputs or {}
        ).get("clauses") is not None:
            nodes_declared += 1
        if known_clauses is not None:
            declares_impl, declares_verify, decl_error = (
                node_clause_declaration(view)
            )
            if decl_error is None:
                implemented.update(
                    clause_id
                    for clause_id in declares_impl
                    if clause_id in known_clauses
                )
                verified.update(
                    clause_id
                    for clause_id in declares_verify
                    if clause_id in known_clauses
                )
                required_implemented.update(
                    clause_id
                    for clause_id in declares_impl
                    if clause_id in required_ids
                )
                required_verified.update(
                    clause_id
                    for clause_id in declares_verify
                    if clause_id in required_ids
                )
        for path in _node_written_paths(view):
            if _is_test_file_path(path):
                if _path_exists_on_disk(path, repo_root):
                    test_existing.add(path)
                else:
                    test_new.add(path)
            else:
                implementation_writes.add(path)
        if (view.assigned_claw or "") in ("scaffold", "file_writer"):
            inputs = view.inputs or {}
            if (
                isinstance(inputs.get("content"), str)
                and "anchor" not in inputs
                and "edits" not in inputs
            ):
                target = (
                    inputs.get("file_path")
                    or inputs.get("path")
                    or (view.outputs[0] if view.outputs else "")
                )
                if (
                    isinstance(target, str)
                    and target
                    and _resolve_plan_target(target, root).is_file()
                ):
                    scaffolded_existing.add(target)
    if known_clauses is not None:
        facts["clauses_implemented"] = len(implemented)
        facts["clauses_verified"] = len(verified)
    if clause_required is not None:
        facts["required_total"] = (
            len(required_ids & known_clauses)
            if known_clauses is not None
            else 0
        )
        facts["required_implemented"] = len(required_implemented)
        facts["required_verified"] = len(required_verified)
        facts["nodes_total"] = nodes_total
        facts["nodes_declared"] = nodes_declared
    facts["implementation_writes"] = sorted(implementation_writes)
    facts["test_writes_new"] = sorted(test_new)
    facts["test_writes_existing"] = sorted(test_existing)
    facts["scaffolded_existing"] = sorted(scaffolded_existing)
    return facts


def _attempt_anchoring_constraints(
    attempts: list[dict[str, Any]],
) -> list[str]:
    """DO-NOT-REGRESS constraints: properties an earlier attempt
    satisfied and the latest attempt lost.

    Comparative by construction — each constraint names the attempt
    that established the property, the latest attempt's regression,
    and the move that restores it. A monotonically improving history
    yields no constraints: the anchoring never invents a regression
    to warn about. Error-code novelty is a constraint too: a code
    the latest attempt produced that NO earlier attempt produced is
    the signature of fixing one rejection by creating another.
    """
    if len(attempts) < 2:
        return []
    earlier, latest = attempts[:-1], attempts[-1]
    constraints: list[str] = []
    total = latest.get("clauses_total") or 0
    for key, label in (
        ("clauses_implemented", "implementation"),
        ("clauses_verified", "verification"),
    ):
        best = max(
            (attempt.get(key) for attempt in earlier),
            key=lambda value: -1 if value is None else value,
        )
        current = latest.get(key)
        if best is None or current is None or current >= best:
            continue
        peak = next(
            index + 1
            for index, attempt in enumerate(earlier)
            if attempt.get(key) == best
        )
        constraints.append(
            f"Clause {label} coverage peaked at {best}/{total} in "
            f"attempt {peak}; the latest attempt declared "
            f"{current}/{total}. Keep every clause declaration the "
            f"earlier attempts had and add the missing ones — the "
            f"next plan must declare at least {best}/{total} "
            f"{label} coverage."
        )
    # Campaign build #7: the delta measures, for re-plan calls
    # whose attempts carry them. The full-coverage constraints
    # above judge a delta by a rule it is not under; these judge
    # it by its own: coverage of the brief's open clauses, and
    # every node declaring a mapping at all.
    if latest.get("required_total") is not None:
        required_total = latest.get("required_total") or 0
        for key, label in (
            ("required_implemented", "implementation"),
            ("required_verified", "verification"),
        ):
            best = max(
                (attempt.get(key) for attempt in earlier),
                key=lambda value: -1 if value is None else value,
            )
            current = latest.get(key)
            if best is None or current is None or current >= best:
                continue
            peak = next(
                index + 1
                for index, attempt in enumerate(earlier)
                if attempt.get(key) == best
            )
            constraints.append(
                f"Open-clause {label} coverage peaked at "
                f"{best}/{required_total} in attempt {peak}; the "
                f"latest attempt declared {current}/"
                f"{required_total}. The clauses the brief names "
                f"as open are this re-plan's assignment — the next "
                f"plan must declare at least {best}/"
                f"{required_total} {label} coverage of them."
            )
        full_declaration_seen = any(
            attempt.get("nodes_total")
            and attempt.get("nodes_declared") == attempt.get("nodes_total")
            for attempt in earlier
        )
        latest_declared = latest.get("nodes_declared")
        latest_nodes = latest.get("nodes_total") or 0
        if (
            full_declaration_seen
            and latest_nodes > 0
            and (latest_declared or 0) < latest_nodes
        ):
            constraints.append(
                "An earlier attempt in this call declared a "
                "clause mapping on every node it emitted; the "
                f"latest attempt declared mappings on "
                f"{latest_declared} of its {latest_nodes} nodes. "
                "Every node in a re-plan must carry inputs.clauses "
                "— restore a declaration on every node."
            )
    if not latest.get("implementation_writes"):
        richest = max(
            earlier, key=lambda attempt: len(attempt["implementation_writes"])
        )
        if richest["implementation_writes"]:
            peak = earlier.index(richest) + 1
            constraints.append(
                f"Attempt {peak} included implementation writes "
                f"({_fact_file_list(richest['implementation_writes'])}); "
                "the latest attempt wrote no implementation files at "
                "all. A plan of tests and reads alone implements "
                "nothing — the next plan must include the "
                "implementation writes."
            )
    if latest.get("test_writes_existing") and not latest.get(
        "test_writes_new"
    ):
        for index, attempt in enumerate(earlier):
            if attempt.get("test_writes_new") and not attempt.get(
                "test_writes_existing"
            ):
                constraints.append(
                    f"Attempt {index + 1} put its tests in NEW "
                    f"file(s) ({_fact_file_list(attempt['test_writes_new'])}); "
                    "the latest attempt wrote to existing test "
                    f"file(s) ({_fact_file_list(latest['test_writes_existing'])}). "
                    "Do not scaffold or rewrite an existing test "
                    "file — put new tests in a new file, or extend "
                    "the existing module with an anchored insert."
                )
                break
    prior_codes: set[str] = set()
    for attempt in earlier:
        prior_codes.update(attempt.get("errors") or [])
    new_codes = sorted(set(latest.get("errors") or []) - prior_codes)
    if new_codes:
        constraints.append(
            "The latest attempt introduced rejection(s) no earlier "
            f"attempt in this call had: {', '.join(new_codes)}. "
            "Fixing one rejection must not create another — the "
            "next plan must avoid these as well as the rejection "
            "above."
        )
    return constraints


def _attempt_anchoring_block(attempts: list[dict[str, Any]]) -> str:
    """The PLAN-ATTEMPT ANCHORING block for a repair prompt.

    "" until a second attempt exists (one attempt has nothing to
    regress against — the rejection itself is the whole signal).
    With two or more: one measured line per prior attempt, the
    DO-NOT-REGRESS constraints (when any fired), and the standing
    instruction that the next plan must satisfy all validators at
    once. Attempts older than the newest two are compacted (errors
    and clause counts only, no writes lists) so the block's growth
    per repair stays bounded — the constraints still derive from
    the full history.
    """
    if len(attempts) < 2:
        return ""
    lines = [
        "\nPLAN-ATTEMPT ANCHORING (system — what your earlier "
        "attempts in this planning call got right, measured from "
        "their outputs and the tree on disk, not from memory):"
    ]
    for index, attempt in enumerate(attempts, start=1):
        errors = ", ".join(attempt.get("errors") or []) or "unstructured"
        line = f"- Attempt {index}: rejected with {errors}."
        if attempt.get("clauses_total"):
            line += (
                f" Clause declarations: implements "
                f"{attempt.get('clauses_implemented')}/"
                f"{attempt['clauses_total']}, verifies "
                f"{attempt.get('clauses_verified')}/"
                f"{attempt['clauses_total']}."
            )
        if attempt.get("required_total") is not None:
            # Campaign build #7: the delta measures, for re-plan
            # attempts — coverage of the brief's open clauses and
            # the declared-node count the delta rule judges.
            line += (
                f" Open-clause declarations: implements "
                f"{attempt.get('required_implemented')}/"
                f"{attempt['required_total']}, verifies "
                f"{attempt.get('required_verified')}/"
                f"{attempt['required_total']}; nodes declaring a "
                f"clause mapping: {attempt.get('nodes_declared')}/"
                f"{attempt.get('nodes_total')}."
            )
        if index >= len(attempts) - 1:
            # Skeleton budget fix (2026-12-12): only the two
            # newest attempts carry the full writes lists. Older
            # attempts keep their errors and clause counts above —
            # the DO-NOT-REGRESS constraints below are computed
            # from the WHOLE history regardless — but their fact
            # lines stop re-listing every file, so the block grows
            # by a short line per attempt instead of a full one
            # (r2-02 at e231ec8: the repair apparatus grew ~11K
            # chars across six attempts while the window stayed
            # fixed).
            line += (
                f" Implementation writes: "
                f"{_fact_file_list(attempt.get('implementation_writes') or [])}."
                f" Test writes: new "
                f"{_fact_file_list(attempt.get('test_writes_new') or [])}, "
                f"existing "
                f"{_fact_file_list(attempt.get('test_writes_existing') or [])}."
                f" Existing files scaffolded whole: "
                f"{_fact_file_list(attempt.get('scaffolded_existing') or [])}."
            )
        lines.append(line)
    constraints = _attempt_anchoring_constraints(attempts)
    if constraints:
        lines.append("DO NOT REGRESS:")
        lines.extend(f"- {constraint}" for constraint in constraints)
    lines.append(
        "The next plan must satisfy ALL the validators at once: "
        "fix the rejection above AND keep every property listed "
        "here. Trading one rejection for another spends the "
        "remaining budget without progress."
    )
    return "\n" + "\n".join(lines) + "\n"


_EXISTING_FILES_SECTION_CHAR_BUDGET = 6_000


def _compact_existing_files_block(
    entries: list[tuple[str, int]], focus_dirs: list[str]
) -> str:
    """The EXISTING FILES block with non-focus scopes name-grouped.

    Focus directories (the goal-named specs' packages) and the
    package root's own modules keep the full per-file lines with
    definition counts — those are the scopes a plan plausibly
    writes into. Every other scope (in practice the tests/ tree)
    renders one line per directory naming every file it holds:
    the file's existence — the fact the scaffold-preservation
    rule needs stated in the prompt — survives; only the counts
    drop.
    """

    def _full_line(entry: tuple[str, int]) -> bool:
        rel = entry[0]
        if any(rel.startswith(f"{focus}/") for focus in focus_dirs):
            return True
        parts = rel.split("/")
        return len(parts) == 2 and parts[0] == "freetalon"

    full = [entry for entry in entries if _full_line(entry)]
    rest = [entry for entry in entries if not _full_line(entry)]
    lines = [
        "EXISTING FILES — the files below already exist in the tree. "
        "NEVER scaffold an existing file: a scaffold replaces the "
        "whole file, so every definition the new content does not "
        "repeat is deleted. Modify an existing file with an anchored "
        "or scoped edit, or leave it untouched; brand-new files are "
        "fine. (Files in the task's own scopes carry their definition "
        "counts; other scopes are named by directory to keep this "
        "section inside its budget.)"
    ]
    lines.extend(f"- {rel} ({count} definitions)" for rel, count in full)
    if rest:
        by_dir: dict[str, list[str]] = {}
        for rel, _count in rest:
            directory, _, name = rel.rpartition("/")
            by_dir.setdefault(directory, []).append(name)
        for directory in sorted(by_dir):
            names = ", ".join(sorted(by_dir[directory]))
            lines.append(
                f"- {directory}/ (existing files, named without "
                f"definition counts to keep this section inside its "
                f"budget — every one exists and is never a scaffold "
                f"target): {names}"
            )
    return "\n".join(lines)


_RUNNABLE_TEST_MODULES_LINE_CHAR_BUDGET = 1_500


def _is_runnable_test_module(rel: str) -> bool:
    """True when an inventory path is a runnable unittest module.

    The naming follows unittest discovery's test-file convention as
    the tree actually uses it: a ``test_<name>`` / ``tests`` module
    anywhere, or a ``<name>_tests`` module (the one grounded example
    the H3 prompts carried, ``freetalon.parcellocker.baseline_tests``).
    Everything else in the inventory — package modules, helpers,
    ``__init__`` files, non-Python entries — is not a test module
    and stays out of the line; it keeps the section's ordinary
    per-file semantics.
    """
    if not rel.endswith(".py"):
        return False
    stem = rel.rsplit("/", 1)[-1][: -len(".py")]
    return (
        stem.startswith("test_")
        or stem in ("test", "tests")
        or stem.endswith("_tests")
    )


def _runnable_test_module_names(
    entries: list[tuple[str, int]],
) -> list[str]:
    """The tree's existing runnable test modules, in dotted form.

    Computed from the same inventory the EXISTING FILES section
    lists, converted with ``_dotted_module_for_path`` — never
    hand-written, so the names the planner sees are exactly the
    modules ``_module_resolves`` will accept for the tree.
    """
    names = {
        dotted
        for rel, _count in entries
        if _is_runnable_test_module(rel)
        for dotted in [_dotted_module_for_path(rel)]
        if dotted
    }
    return sorted(names)


def _runnable_test_modules_line(entries: list[tuple[str, int]]) -> str:
    """One computed line naming the tree's runnable test modules.

    QUEUE W slice W3-S3 (diagnosis 2026-12-29): the EXISTING FILES
    section listed files by directory but never stated a single
    runnable test-module name in dotted form, so skeleton emission
    guessed the convention and invented colocated
    ``<package>.test_<module>`` names (34 of 36 unittest_module
    rejection records were invented modules). This line attacks the
    guess at the source: the real dotted names, before first
    emission, plus the rule for a plan's own test files. Bounded by
    ``_RUNNABLE_TEST_MODULES_LINE_CHAR_BUDGET``: when the names do
    not all fit, the line states how many more exist and the
    conversion rule that derives any of them from the EXISTING
    FILES listing (drop ``.py``, replace ``/`` with ``.``).
    """
    names = _runnable_test_module_names(entries)
    if not names:
        return ""
    prefix = (
        "RUNNABLE TEST MODULES — the tree's existing test modules, "
        "in the dotted form `python -m unittest <module>` takes: "
    )
    suffix = (
        ". A test file this plan writes under tests/ runs as "
        "tests.test_<name>. Name only a module listed here or one "
        "this plan writes; do not invent a colocated "
        "<package>.test_<module> name."
    )
    budget = _RUNNABLE_TEST_MODULES_LINE_CHAR_BUDGET
    if len(prefix) + len(", ".join(names)) + len(suffix) <= budget:
        return prefix + ", ".join(names) + suffix
    omitted_upper = len(names)
    note_reserve = len(
        f", \u2026 and {omitted_upper} more runnable test modules in "
        "the tree (the EXISTING FILES listing above names every "
        "test file; convert a path the same way: drop .py, "
        "replace / with .)"
    )
    shown: list[str] = []
    used = len(prefix) + len(suffix)
    for name in names:
        extra = len(name) + (2 if shown else 0)
        # Reserve room for the truncation note itself.
        if used + extra + note_reserve > budget:
            break
        shown.append(name)
        used += extra
    omitted = len(names) - len(shown)
    note = (
        f", … and {omitted} more runnable test modules in the tree "
        "(the EXISTING FILES listing above names every test file; "
        "convert a path the same way: drop .py, replace / with .)"
    )
    return prefix + ", ".join(shown) + note + suffix


def _existing_files_section(
    specs: list[Any], repo_root: str | Path | None
) -> str:
    """The EXISTING FILES prompt section for a planning call.

    Campaign build #4: the deterministic inventory of the tree the
    plan will write into — the goal-named specs' directories (the
    package the goal is about), the package root's modules, and the
    tests tree — each file with its definition count, under the
    standing rule that existing files are never scaffolded. The
    repair prompts embed the original prompt, so the section rides
    into every repair round without a second channel. "" when the
    tree holds none of the inventoried scopes.
    """
    root = resolve_repo_root(repo_root)
    focus_dirs = sorted(
        {
            Path(spec.path).parent.as_posix()
            for spec in specs
            if getattr(spec, "path", None)
            and Path(spec.path).parent.as_posix() not in ("", ".")
        }
    )
    entries = existing_file_inventory(root, focus_dirs)
    block = format_existing_file_inventory(entries)
    if len(block) > _EXISTING_FILES_SECTION_CHAR_BUDGET:
        block = _compact_existing_files_block(entries, focus_dirs)
    runnable_line = _runnable_test_modules_line(entries)
    if runnable_line:
        block = f"{block}\n{runnable_line}" if block else runnable_line
    return f"\n\n{block}" if block else ""


_ATTEMPT_ERROR_CAP = 4000


_ATTEMPT_SINK: Callable[[dict[str, Any]], None] | None = None


_INITIAL_PLANNING_PHASES = frozenset({"plan_skeleton", "content_fill"})


_PENDING_ATTEMPTS: list[dict[str, Any]] = []


_PENDING_ATTEMPT_LIMIT = 128


@contextmanager
def planner_attempt_sink(
    sink: Callable[[dict[str, Any]], None] | None,
):
    """Install ``sink`` as the planner attempt sink for a block.

    Records go to the innermost installed sink; nesting restores
    the outer sink on exit. Passing None installs a blackout (the
    stdout record still prints). LoopRunner.run_plan is the
    production installer; tests and drivers may install their own.
    """
    global _ATTEMPT_SINK
    previous = _ATTEMPT_SINK
    _ATTEMPT_SINK = sink
    _pmod = sys.modules.get("freetalon.orchestrator.planner")
    if _pmod is not None:
        setattr(_pmod, "_ATTEMPT_SINK", sink)
    try:
        yield
    finally:
        _ATTEMPT_SINK = previous
        if _pmod is not None:
            setattr(_pmod, "_ATTEMPT_SINK", previous)


def drain_pending_planner_attempts(
    sink: Callable[[dict[str, Any]], None],
) -> int:
    """Hand the buffered initial-planning records to ``sink``.

    Campaign build #10: LoopRunner.run_plan calls this with its
    run sink on entry — the initial planning that produced the
    run's plan happened before that sink existed (the driver
    flow plans first, then runs), and its records waited in the
    pending buffer (see the section above). Returns the number
    of records delivered. The buffer is cleared either way: the
    records were offered to the run that claimed them, and a
    later run must not inherit them. A sink failure on one
    record is noted on stdout and the drain continues —
    persistence is observability, never a gate.
    """
    global _PENDING_ATTEMPTS
    pending = _PENDING_ATTEMPTS
    _PENDING_ATTEMPTS = []
    _pmod = sys.modules.get("freetalon.orchestrator.planner")
    if _pmod is not None:
        setattr(_pmod, "_PENDING_ATTEMPTS", _PENDING_ATTEMPTS)
    delivered = 0
    for record in pending:
        try:
            sink(record)
            delivered += 1
        except Exception as exc:  # noqa: BLE001 — observability, not a gate
            print(
                "planner attempt drain failed "
                f"({type(exc).__name__}: {exc}); the attempt record "
                "stands in the log only."
            )
    return delivered


def _record_planner_attempt(
    *,
    phase: str,
    attempt: int,
    outcome: str,
    response_text: str,
    error_codes: Collection[str] = (),
    errors: Collection[str] = (),
    node_id: str | None = None,
    target: str | None = None,
    intent: str | None = None,
    intent_corrections: Collection[dict[str, Any]] = (),
    suite_relocations: Collection[dict[str, Any]] = (),
    fill_notes: Collection[str] = (),
    transport: dict[str, Any] | None = None,
    prompt_text: str | None = None,
) -> None:
    """Persist one planner attempt (see the section above).

    ``outcome`` is "accepted" or "rejected". The record's error
    text is the rejection's own rendering, capped at
    _ATTEMPT_ERROR_CAP characters — the raw response is NOT
    capped: it is the artifact the record exists to preserve.

    Campaign build #11: ``intent_corrections`` carries the
    skeleton-intent corrections parse applied to this attempt
    (accepted or rejected alike); the key is present only when
    a correction actually happened, so a record from an
    uncorrected attempt is byte-identical to the pre-build-#11
    shape.

    Campaign build #17: ``fill_notes`` carries the fill path's
    no-change accounting for this attempt — one note per identity
    edit the fill converted to a no-change declaration (see
    _split_identity_edits); the key is present only when a
    conversion actually happened, so a record from an attempt
    without one is byte-identical to the pre-build-#17 shape.
    """
    error_text = "\n".join(str(error) for error in errors)
    if len(error_text) > _ATTEMPT_ERROR_CAP:
        error_text = (
            error_text[:_ATTEMPT_ERROR_CAP]
            + "\n... [error text capped]"
        )
    record: dict[str, Any] = {
        "phase": phase,
        "attempt": attempt,
        "outcome": outcome,
        "error_codes": sorted(str(code) for code in error_codes),
        "errors": error_text,
        "node_id": node_id,
        "target": target,
        "intent": intent,
        "response_text": response_text,
    }
    if intent_corrections:
        record["intent_corrections"] = [
            dict(entry) for entry in intent_corrections
        ]
    if suite_relocations:
        record["suite_relocations"] = [
            dict(entry) for entry in suite_relocations
        ]
    if fill_notes:
        record["fill_notes"] = [str(note) for note in fill_notes]
    # BACKLOG #146 (Bundle 3): transport metadata (Ollama
    # done_reason / eval_count / prompt_eval_count) and, for
    # skeleton phases, the exact prompt sent — keys present only
    # when the caller supplied them, so other phases' records keep
    # their prior shape. Diagnosis #145: without these, a skeleton
    # truncation was an inference, never a measurement.
    if transport:
        record["transport"] = dict(transport)
    if prompt_text is not None:
        record["prompt_text"] = prompt_text
    header = (
        f"phase={phase} attempt={attempt} outcome={outcome}"
        + (f" node={node_id}" if node_id else "")
        + (f" target={target}" if target else "")
        + (f" intent={intent}" if intent else "")
        + (
            f" error_codes={','.join(record['error_codes'])}"
            if record["error_codes"]
            else ""
        )
    )
    print(
        f"\n--- PLANNER ATTEMPT [{header}] ---\n"
        f"{response_text}\n"
        "--- END PLANNER ATTEMPT ---\n"
    )
    if _ATTEMPT_SINK is not None:
        try:
            _ATTEMPT_SINK(record)
        except Exception as exc:  # noqa: BLE001 — observability, not a gate
            print(
                "planner attempt sink failed "
                f"({type(exc).__name__}: {exc}); the attempt record "
                "above stands in the log only."
            )
    elif phase.split("/")[0] in _INITIAL_PLANNING_PHASES:
        # Two-pass emission (2026-12-15): a sub-phase record
        # ("plan_skeleton/pass1") belongs to its phase and buffers
        # with it — the split keeps the membership test exact for
        # every pre-existing phase name (none contains "/").
        # Campaign build #10: no sink is installed — in the
        # driver flow this is the initial planning, which runs
        # before LoopRunner.run_plan installs the run's sink.
        # Hold the record for that sink (see the section above);
        # the stdout block above already stands either way.
        _PENDING_ATTEMPTS.append(record)
        del _PENDING_ATTEMPTS[:-_PENDING_ATTEMPT_LIMIT]


def _record_seam_attempt(
    *,
    seam: str,
    attempt: int,
    outcome: str,
    response_text: str,
    decline_reason: str = "",
    shape_repair: bool = False,
    plan_id: str | None = None,
    plan_version: Any = None,
    target: str | None = None,
) -> None:
    """Persist one repair-seam model call (see the section above).

    ``outcome`` is the RESPONSE's disposition: "accepted" when it
    arrived in the seam's required format (edit blocks parsed /
    the definition extracted) and went on to candidate judgment,
    "rejected" when the response itself was unusable — with
    ``decline_reason`` naming the decline it produced. Candidate-
    level declines after an accepted response (an edit set that
    fails to apply, a splice that changes nothing) ride the
    build #2 decline records, as before; this record exists so
    the raw response behind ANY seam outcome is reconstructable.
    """
    record: dict[str, Any] = {
        "kind": "seam_attempt",
        "seam": seam,
        "attempt": attempt,
        "outcome": outcome,
        "decline_reason": decline_reason,
        "shape_repair": shape_repair,
        "plan_id": plan_id,
        "plan_version": plan_version,
        "target": target,
        "response_text": response_text,
    }
    header = (
        f"seam={seam} attempt={attempt} outcome={outcome}"
        + (f" reason={decline_reason}" if decline_reason else "")
        + (" shape_repair=true" if shape_repair else "")
        + (f" target={target}" if target else "")
    )
    print(
        f"\n--- SEAM ATTEMPT [{header}] ---\n"
        f"{response_text}\n"
        "--- END SEAM ATTEMPT ---\n"
    )
    if _ATTEMPT_SINK is not None:
        try:
            _ATTEMPT_SINK(record)
        except Exception as exc:  # noqa: BLE001 — observability, not a gate
            print(
                "seam attempt sink failed "
                f"({type(exc).__name__}: {exc}); the attempt record "
                "above stands in the log only."
            )


def _truncation_steering_block(
    response_text: str, truncation_count: int
) -> str:
    """The repair block after a truncated planner reply (build #31).

    Arm #39's re-plan died on three truncated skeletons: the
    re-plan prompt measured ~23K tokens against a 24,576-token
    window, and the ordinary repair prompt — the full original
    prompt PLUS the rejection apparatus — handed each retry
    strictly less generation room than the attempt before (the
    Ollama slot record: 1,570, then 212, then 73 tokens). A
    repair that grows the prompt cannot fix a failure the
    prompt's size caused. This block is the whole of the repair
    apparatus for such a retry (the caller empties the other
    blocks): it tells the model the truth about what happened —
    a cut-off is not a content rejection — and names the only
    currency the retry has, compactness, with a character budget
    that tightens on a second truncation. The compactness must
    come from prose and node count, never from the declarations
    the validators judge (arm #36's lesson: a repair that drops
    the clause mapping to save space trades one rejection for
    another).
    """
    lines = [
        "TRUNCATION — READ THIS FIRST: your previous reply was not "
        "rejected for its content. It was CUT OFF mid-JSON at "
        f"{len(response_text)} characters: the planning prompt "
        "nearly fills the context window, so a reply has far less "
        "room than the prompt's size suggests, and the reply hit "
        "that limit before the JSON object closed.",
        "Emit the SAME plan in a much more compact form:",
        "- Merge read/inspect steps into the node that uses them, "
        "or into a single inspection node — do not give every file "
        "its own node.",
        "- One short sentence per objective; the shortest command "
        "that does the job; no repeated explanation anywhere.",
        "- Keep EVERY required node field and every clause "
        "declaration (inputs.clauses) — compactness must come from "
        "prose and node count, never from dropping declarations.",
        "- The skeleton rules are unchanged: no file contents in "
        "the skeleton; payloads are filled separately, one node at "
        "a time.",
    ]
    if truncation_count >= 2:
        lines.append(
            "This is the SECOND cut-off reply in this planning "
            "call. Halve it again: keep the WHOLE reply under "
            "3,000 characters — fewer nodes, terse fields, "
            "nothing else."
        )
    else:
        lines.append("Keep the WHOLE reply under 4,000 characters.")
    return "\n".join(lines) + "\n"


def _scoped_edit_grounding_block(
    response_text: str,
    error_text: str,
    codes,
    repo_root=None,
) -> str:
    """Verbatim current content for a scoped-edit not_found retry (#108).

    BACKLOG #106 diagnosis (b): re-plan attempts 2 and 3 carried a
    byte-identical fabricated anchor because the retry prompt
    repeated the copy-character-for-character instruction without
    supplying any characters to copy. On a scoped_edit not_found
    rejection this block appends the verbatim current content of
    each file the rejected output tried to edit (read from disk,
    the text validation will judge), so attempt N+1 differs from
    attempt N by construction. Returns "" for any other rejection.
    """
    if "scoped_edit" not in codes:
        return ""
    if "not_found" not in error_text and "do not apply" not in error_text:
        return ""
    targets: list[str] = []
    try:
        payload = parse_json_object(sanitize_llm_output(response_text))
    except Exception:
        payload = None
    if isinstance(payload, dict):
        raw_nodes = payload.get("nodes")
        if isinstance(raw_nodes, list):
            for raw in raw_nodes:
                if not isinstance(raw, dict):
                    continue
                inputs = raw.get("inputs")
                if not isinstance(inputs, dict) or "edits" not in inputs:
                    continue
                outputs = raw.get("outputs")
                cand = (
                    inputs.get("file_path")
                    or inputs.get("path")
                    or (outputs[0] if isinstance(outputs, list) and outputs else None)
                )
                if isinstance(cand, str) and cand and cand not in targets:
                    targets.append(cand)
    if not targets:
        import re as _re

        for m in _re.finditer(r"for\s+['\"]?([A-Za-z0-9_./-]+\.py)['\"]?", error_text):
            if m.group(1) not in targets:
                targets.append(m.group(1))
    if not targets:
        return ""
    root_resolved = resolve_repo_root(repo_root)
    blocks: list[str] = []
    for target in targets:
        try:
            content = _resolve_plan_target(target, root_resolved).read_text(
                encoding="utf-8"
            )
        except OSError:
            continue
        shown = content[:12000]
        blocks.append(
            f"\nSCOPED-EDIT GROUNDING — {target} as it NOW stands "
            "(verbatim current content; copy every search text "
            "character-for-character from THIS text, do not reuse "
            "the missed search text):\n"
            f"```python\n{shown}\n```\n"
        )
    return "".join(blocks)


REPLAN_SKELETON_INLINE_PAYLOAD_CAP = 2000


REPLAN_TARGET_BODY_CAP = 12 * 1024


def _replan_skeleton_payload_error(response_text: str):
    """Cap inline payloads in a re-plan skeleton (#124D).

    The initial path emits a skeleton with content_intent only and
    fills payloads per node; a re-plan skeleton that inlines full
    scoped-edit payloads is single-shot, unchunked, and truncates
    (run 4: 18,464 chars mid-string on the last attempt). Any node
    whose inline ``content``/``edits`` payload exceeds the cap is a
    named rejection steering the payload through the existing
    replan_content_fill channel. Returns an exception to raise, or
    None when within the cap / unparseable (parse judges that).
    """
    try:
        payload = parse_json_object(sanitize_llm_output(response_text))
    except Exception:  # noqa: BLE001 -- parse owns unparseable output
        return None
    if not isinstance(payload, dict):
        return None
    for raw in payload.get("nodes") or []:
        if not isinstance(raw, dict):
            continue
        inputs = raw.get("inputs") or {}
        # Only scoped-edit payloads are capped: a pre-filled whole
        # file ``content`` is the supported single-shot shape the
        # re-plan path has always accepted (its nodes are judged
        # whole at the skeleton phase); the run-4 truncation came
        # from inlined search/replace edit blocks copied out of
        # existing files, which the fill channel exists to carry.
        size = 0
        if isinstance(inputs.get("edits"), list):
            size += len(json.dumps(inputs["edits"]))
        if size > REPLAN_SKELETON_INLINE_PAYLOAD_CAP:
            return _single_error_rejection(
                "replan_payload_too_large",
                f"Planner node '{raw.get('id')}': the re-plan skeleton "
                f"inlines a {size}-character file payload, over the "
                f"{REPLAN_SKELETON_INLINE_PAYLOAD_CAP}-character cap -- "
                "emit content_intent only in the skeleton and let the "
                "replan_content_fill phase carry the payload in its "
                "own per-node call (chunked emission applies there).",
                STAGE_SCHEMA,
            )
    return None


_TWO_PASS_INPUT_FIELD_SPECS: dict[str, str] = {
    "command": (
        "the shell command this node runs — one non-empty string, "
        "a real shell invocation, not prose or a comment; "
        + _WORKTREE_TEST_RUNNER_CONSTRAINT
    ),
    "file_path": "the file this node writes — its target path",
    "content_intent": (
        "how this node's file content is supplied in a later "
        'phase: "create" for a file that does not exist yet, '
        '"edit" for an existing file changed by scoped edits, '
        '"whole_file" for an existing file rewritten in full'
    ),
}


_TWO_PASS_CRITERION_FIELD_SPECS: dict[str, str] = {
    "path": "a file this node writes or runs (its target, or a file its command writes)",
    "pattern": "a regular expression the file's content must match",
    "sha256": "the expected sha256 hex digest of the file",
    "json_keys": "the JSON keys the file's parsed content must carry",
    "name": "the name this criterion measures",
    "op": "the comparison operator",
    "value": "the numeric value the metric is compared against",
    "suite": "a test file this node writes, or a path that appears in this node's command",
    "command": (
        "the command whose exit code is measured; "
        + _WORKTREE_TEST_RUNNER_CONSTRAINT
    ),
}


_TWO_PASS_FIELD_CAPS: dict[str, int] = {
    "command": 2000,
    "file_path": 1024,
    "path": 1024,
    "suite": 1024,
    "name": 200,
    "pattern": 1000,
    "sha256": 64,
}


_TWO_PASS_JSON_KEYS_MAX_ITEMS = 64


_TWO_PASS_JSON_KEY_CAP = 200


def _two_pass_string_schema(field: str) -> dict[str, Any]:
    return {"type": "string", "maxLength": _TWO_PASS_FIELD_CAPS[field]}


_TWO_PASS_FIELD_SCHEMAS: dict[str, dict[str, Any]] = {
    "command": _two_pass_string_schema("command"),
    "file_path": _two_pass_string_schema("file_path"),
    "path": _two_pass_string_schema("path"),
    "suite": _two_pass_string_schema("suite"),
    "name": _two_pass_string_schema("name"),
    "pattern": _two_pass_string_schema("pattern"),
    "sha256": _two_pass_string_schema("sha256"),
    "json_keys": {
        "type": "array",
        "maxItems": _TWO_PASS_JSON_KEYS_MAX_ITEMS,
        "items": {"type": "string", "maxLength": _TWO_PASS_JSON_KEY_CAP},
    },
    "op": {"type": "string", "enum": sorted(_COMPARISON_OPS)},
    "value": {"type": "number"},
    "content_intent": {
        "type": "string",
        "enum": list(SKELETON_CONTENT_INTENTS),
    },
}


_TWO_PASS_SYSTEM_PROMPT = (
    "You complete missing fields of ONE node of an execution "
    "plan. Reply with ONE JSON object containing exactly the "
    "requested fields and no others — no prose, no explanation."
)


_TWO_PASS_NUM_PREDICT = 512


def _two_pass_nonempty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _node_inputs_missing(
    node: dict[str, Any], *, skeleton_phase: bool
) -> list[str]:
    """The claw-conditional inputs fields pass 2 must complete.

    Mirrors the validators exactly: _validate_bash_command's
    non-empty command for bash/shell_exec nodes,
    _missing_target_errors' target rule for scaffold/file_writer
    nodes, and _skeleton_intent_basic_records' content_intent rule
    for content-less write nodes at the skeleton phase.
    """
    claw = node.get("assigned_claw")
    inputs = node.get("inputs")
    if not isinstance(inputs, dict):
        inputs = {}
    missing: list[str] = []
    if claw in ("bash", "shell_exec"):
        command = inputs.get("command") or inputs.get("cmd")
        if not _two_pass_nonempty_str(command):
            missing.append("command")
    elif claw in ("scaffold", "file_writer"):
        target = inputs.get("file_path") or inputs.get("path")
        if not target:
            outputs = inputs.get("outputs")
            if isinstance(outputs, (list, tuple)) and outputs:
                target = outputs[0]
        if not (isinstance(target, str) and target):
            missing.append("file_path")
        if skeleton_phase and not isinstance(inputs.get("content"), str):
            if inputs.get("content_intent") not in SKELETON_CONTENT_INTENTS:
                missing.append("content_intent")
    return missing


def _criterion_payload_missing(criterion: Any) -> list[str]:
    """The per-type payload fields _usable_criterion_error requires.

    Only the unconditional non-empty requirements — the semantic
    halves of that validator (a path credited to the node, a
    metric the claw reports) need plan context and stay with the
    validator; pass 2 cannot settle them and does not try.
    """
    if not isinstance(criterion, dict):
        return []
    ctype = criterion.get("type")
    if ctype not in _CRITERION_TYPES:
        return []
    missing: list[str] = []
    if ctype == CRITERION_EXIT_CODE:
        # A bare exit_code criterion (no command) is valid — it
        # measures the node's own command. Only a present-but-
        # empty command is a defect.
        if "command" in criterion and not _two_pass_nonempty_str(
            criterion.get("command")
        ):
            missing.append("command")
    elif ctype == CRITERION_FILE_EXISTS:
        if not _two_pass_nonempty_str(criterion.get("path")):
            missing.append("path")
    elif ctype == CRITERION_FILE_MATCHES:
        if not _two_pass_nonempty_str(criterion.get("path")):
            missing.append("path")
        if (
            "sha256" not in criterion
            and "json_keys" not in criterion
            and "pattern" not in criterion
        ):
            missing.append("pattern")
    elif ctype == CRITERION_METRIC:
        if not _two_pass_nonempty_str(criterion.get("name")):
            missing.append("name")
        if criterion.get("op") not in _COMPARISON_OPS:
            missing.append("op")
        value = criterion.get("value")
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            missing.append("value")
    elif ctype == CRITERION_TESTS_PASS:
        if not _two_pass_nonempty_str(criterion.get("suite")):
            missing.append("suite")
    elif ctype == CRITERION_CUSTOM_CHECK:
        if not _two_pass_nonempty_str(criterion.get("name")):
            missing.append("name")
    return missing


def _two_pass_field_value_ok(field: str, value: Any) -> bool:
    """A fill is merged only if it satisfies the field's own rule —
    the same non-empty / enum / type checks the validators apply,
    so a merged fill can never introduce a NEW defect of the class
    it completes."""
    if field == "content_intent":
        return value in SKELETON_CONTENT_INTENTS
    if field == "op":
        return value in _COMPARISON_OPS
    if field == "value":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if field == "json_keys":
        return (
            isinstance(value, list)
            and bool(value)
            and all(_two_pass_nonempty_str(item) for item in value)
        )
    if field == "pattern":
        if not _two_pass_nonempty_str(value):
            return False
        try:
            re.compile(value)
        except re.error:
            return False
        return True
    if field == "command":
        # Runner-aware fill gate (2026-12-19): a command fill is
        # merged only if it could survive the verify_command
        # validator's own runner checks -- it must not invoke
        # pytest and must not name a non-worktree interpreter
        # (_WORKTREE_TEST_RUNNER is the single source of that
        # fact). A fill that fails here is simply not merged:
        # pass 2 degrades to the unfilled node, exactly like an
        # unusable fill, instead of completing a command that is
        # born rejected at revalidation.
        if not _two_pass_nonempty_str(value):
            return False
        if _command_invokes_pytest(value):
            return False
        shell = _strip_heredoc_bodies(value)
        return _non_worktree_interpreter_word(shell) is None
    return _two_pass_nonempty_str(value)


def _two_pass_inputs_prompt(
    node: dict[str, Any], missing: list[str], goal_text: str | None
) -> str:
    lines: list[str] = []
    if goal_text:
        lines.append(f"Goal: {goal_text[:600]}")
    lines.append(f"Node id: {node.get('id')!r}")
    lines.append(f"Node objective: {node.get('objective')!r}")
    lines.append(f"Node claw: {node.get('assigned_claw')!r}")
    lines.append(
        f"Node inputs so far: {json.dumps(node.get('inputs') or {})}"
    )
    if node.get("outputs"):
        lines.append(f"Node outputs: {json.dumps(node['outputs'])}")
    lines.append("Supply exactly these missing fields:")
    for field in missing:
        lines.append(f"- {field}: {_TWO_PASS_INPUT_FIELD_SPECS[field]}")
    return "\n".join(lines)


def _two_pass_criterion_prompt(
    node: dict[str, Any],
    criterion: dict[str, Any],
    missing: list[str],
    goal_text: str | None,
) -> str:
    ctype = criterion.get("type")
    lines: list[str] = []
    if goal_text:
        lines.append(f"Goal: {goal_text[:600]}")
    lines.append(f"Node id: {node.get('id')!r}")
    lines.append(f"Node objective: {node.get('objective')!r}")
    lines.append(f"Node claw: {node.get('assigned_claw')!r}")
    lines.append(
        f"Node inputs: {json.dumps(node.get('inputs') or {})}"
    )
    lines.append(f"Criterion so far: {json.dumps(criterion)}")
    if ctype == CRITERION_METRIC and "name" in missing:
        reported = metrics_reported_by(str(node.get("assigned_claw") or ""))
        if reported:
            lines.append(
                "This node's claw reports only these metrics: "
                + ", ".join(sorted(reported))
            )
    if ctype == CRITERION_CUSTOM_CHECK and "name" in missing:
        lines.append(f"Registered checkers: {_custom_checker_registry_text()}")
    lines.append("Supply exactly these missing criterion fields:")
    for field in missing:
        lines.append(
            f"- {field}: {_TWO_PASS_CRITERION_FIELD_SPECS[field]}"
        )
    return "\n".join(lines)


_TWO_PASS_CLAUSE_SYSTEM_PROMPT = (
    "You assign contract-clause coverage for ONE clause of an "
    "execution plan. Reply with ONE JSON object containing exactly "
    "the requested fields and no others -- no prose, no explanation."
)


_TWO_PASS_CLAUSE_ROLE_SPECS: dict[str, str] = {
    "implements": (
        "the id of the node that implements this clause -- the "
        "write node that produces the clause's behaviour"
    ),
    "verifies": (
        "the id of the node that verifies this clause -- the node "
        "that RUNS the tests or checks proving it, not a node "
        "whose criteria only check that a file exists"
    ),
}


def _two_pass_clause_declaration(
    node: dict[str, Any],
) -> tuple[list[str], list[str]]:
    """One raw node's (implements, verifies) clause declaration.

    Mirrors contract_clauses.node_clause_declaration over the raw
    emission dicts pass 2 works on: an absent declaration is
    empty; a malformed one (not an object, or a role that is not
    a list of non-empty strings) contributes nothing here -- the
    validator owns the malformed-declaration error, and pass 2
    neither repairs nor relies on it. This matches coverage_map,
    which likewise reads only the parsed lists.
    """
    inputs = node.get("inputs")
    if not isinstance(inputs, dict):
        return [], []
    raw = inputs.get("clauses")
    if not isinstance(raw, dict):
        return [], []
    parsed: dict[str, list[str]] = {}
    for role in ("implements", "verifies"):
        value = raw.get(role) or []
        if not isinstance(value, list) or any(
            not isinstance(item, str) or not item for item in value
        ):
            return [], []
        parsed[role] = list(dict.fromkeys(value))
    return parsed["implements"], parsed["verifies"]


def _two_pass_node_is_presence_only(node: dict[str, Any]) -> bool:
    """Mirror of contract_clauses._node_is_presence_only over raw
    dicts: a node whose criteria are ALL presence/content checks
    (file_exists / file_matches) proves an artifact exists, never
    a behaviour. A node with no criteria is not presence-only."""
    criteria = node.get("criteria")
    if not isinstance(criteria, list) or not criteria:
        return False
    return all(
        isinstance(criterion, dict)
        and str(criterion.get("type", ""))
        in _PRESENCE_ONLY_CRITERION_TYPES
        for criterion in criteria
    )


def _two_pass_clause_deficiencies(
    nodes: list[dict[str, Any]],
    clauses: Collection[dict[str, Any]] | None,
) -> list[tuple[dict[str, Any], list[str]]]:
    """The frozen clauses the emission leaves uncovered, per role.

    Computed deterministically from the frozen list and the
    emission's own declarations -- the same rule
    clause_coverage_errors judges by: every clause needs at least
    one implementing node and at least one verifying node, and a
    clause with no system probe is not verified by presence-only
    nodes alone. Returns (clause, missing roles) pairs in
    frozen-list order; empty when there is no frozen list or
    coverage is already complete.
    """
    if not clauses:
        return []
    frozen: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for clause in clauses:
        if not isinstance(clause, dict):
            continue
        clause_id = clause.get("id")
        if not isinstance(clause_id, str) or not clause_id:
            continue
        if clause_id in seen_ids:
            continue
        seen_ids.add(clause_id)
        frozen.append(clause)
    if not frozen:
        return []
    implementers: dict[str, set[int]] = {
        str(clause["id"]): set() for clause in frozen
    }
    verifiers: dict[str, set[int]] = {
        str(clause["id"]): set() for clause in frozen
    }
    for index, node in enumerate(nodes):
        implements, verifies = _two_pass_clause_declaration(node)
        for clause_id in implements:
            if clause_id in implementers:
                implementers[clause_id].add(index)
        for clause_id in verifies:
            if clause_id in verifiers:
                verifiers[clause_id].add(index)
    deficient: list[tuple[dict[str, Any], list[str]]] = []
    for clause in frozen:
        clause_id = str(clause["id"])
        missing: list[str] = []
        if not implementers[clause_id]:
            missing.append("implements")
        verify_nodes = verifiers[clause_id]
        if not verify_nodes:
            missing.append("verifies")
        elif not _clause_has_probes(clause) and all(
            _two_pass_node_is_presence_only(nodes[index])
            for index in verify_nodes
        ):
            # The validator's presence-only rule (BACKLOG #113
            # Fix B): the declaration exists but cannot satisfy
            # verification -- the missing piece is a verifier
            # that runs something.
            missing.append("verifies")
        if missing:
            deficient.append((clause, missing))
    return deficient


def _two_pass_clause_prompt(
    clause: dict[str, Any],
    missing: list[str],
    nodes: list[dict[str, Any]],
    goal_text: str | None,
) -> str:
    lines: list[str] = []
    if goal_text:
        lines.append(f"Goal: {goal_text[:600]}")
    heading = clause.get("heading")
    lines.append(
        f"Contract clause: {clause.get('id')}"
        + (f" -- {heading}" if isinstance(heading, str) and heading else "")
    )
    declared_files = clause.get("declared_files")
    if isinstance(declared_files, list) and declared_files:
        lines.append(
            "Files this clause declares: "
            + ", ".join(str(path) for path in declared_files)
        )
    if clause.get("method_surface"):
        lines.append(
            "This clause pins an HTTP method surface (defined "
            "behaviour for non-GET/POST methods)."
        )
    lines.append("Plan nodes:")
    for node in nodes:
        criteria = node.get("criteria")
        ctypes: list[str] = []
        if isinstance(criteria, list):
            for criterion in criteria:
                if isinstance(criterion, dict) and criterion.get("type"):
                    ctypes.append(str(criterion["type"]))
        implements, verifies = _two_pass_clause_declaration(node)
        declared = ""
        if implements or verifies:
            declared = (
                f" declares implements={implements} verifies={verifies}"
            )
        lines.append(
            f"- {node.get('id')!r}: claw {node.get('assigned_claw')!r}, "
            f"objective {node.get('objective')!r}, "
            f"criteria [{', '.join(ctypes)}]{declared}"
        )
    lines.append("Supply exactly these fields (node ids from the roster):")
    for role in missing:
        lines.append(f"- {role}: {_TWO_PASS_CLAUSE_ROLE_SPECS[role]}")
    return "\n".join(lines)


def _two_pass_clause_pick_ok(
    role: str,
    value: Any,
    *,
    clause: dict[str, Any],
    nodes_by_id: dict[str, dict[str, Any]],
) -> bool:
    """A clause fill is merged only if it passes the coverage
    rule's own checks: the pick names a node in the plan, and a
    verifies pick for a clause with no system probe does not land
    on a presence-only node -- the validator rejects exactly that
    declaration, so merging it would complete nothing."""
    if not isinstance(value, str) or value not in nodes_by_id:
        return False
    if role == "verifies" and not _clause_has_probes(clause):
        return not _two_pass_node_is_presence_only(nodes_by_id[value])
    return True


def _two_pass_merge_clause_pick(
    node: dict[str, Any], clause_id: str, role: str
) -> bool:
    """Add clause_id to node's declaration under role.

    Lands only where the declaration is absent or extends an
    existing well-formed one: a node whose inputs or clauses
    value is malformed is left exactly as emitted (the validator
    owns that error). An id already declared is not duplicated.
    Returns True when the declaration changed.
    """
    inputs = node.get("inputs")
    if inputs is None:
        inputs = {}
        node["inputs"] = inputs
    if not isinstance(inputs, dict):
        return False
    declaration = inputs.get("clauses")
    if declaration is None:
        declaration = {}
        inputs["clauses"] = declaration
    if not isinstance(declaration, dict):
        return False
    current = declaration.get(role)
    if current is None:
        declaration[role] = [clause_id]
        return True
    if not isinstance(current, list) or any(
        not isinstance(item, str) or not item for item in current
    ):
        return False
    if clause_id in current:
        return False
    declaration[role] = [*current, clause_id]
    return True


def _two_pass_call(
    settings: LLMSettings,
    user_prompt: str,
    schema: dict[str, Any],
    *,
    system_prompt: str = _TWO_PASS_SYSTEM_PROMPT,
) -> tuple[str, dict[str, Any] | None]:
    """One short, schema-constrained completion call.

    Returns (raw_text, payload-or-None). Any transport or parse
    failure yields a None payload: pass 2 degrades to the unfilled
    node, never to an exception in the planning loop.
    """
    pass_settings = dataclass_replace(
        settings,
        format_schema=schema,
        format_mode="schema",
        num_predict=_TWO_PASS_NUM_PREDICT,
    )
    try:
        raw_text = call_llm(
            system_prompt, user_prompt, settings=pass_settings
        )
    except Exception:  # noqa: BLE001 — pass 2 degrades, never raises
        return "", None
    try:
        payload = parse_json_object(sanitize_llm_output(raw_text))
    except Exception:  # noqa: BLE001 — unusable fill text = no fill
        return raw_text, None
    return raw_text, payload if isinstance(payload, dict) else None


def _two_pass_verifies_unfillable(
    nodes: list[dict[str, Any]],
    clause_work: list[tuple[dict[str, Any], list[str]]],
) -> list[dict[str, Any]]:
    """Probe-less clauses no roster node can verify (TRACKER #186).

    A verifies pick for a clause with no system probe is merged
    only onto a node that is not presence-only
    (_two_pass_clause_pick_ok mirrors the validator rule from
    BACKLOG #113 Fix B). When EVERY roster node is presence-only,
    the clause verifies role is structurally unfillable: the model
    can pick the only node there is, the pick is discarded at
    merge, and the repair loop re-emits the identical assembled
    plan until the stall detector stops it. The r2-02-waitlist
    holdout run at e41f907 died exactly there (repair-loop stall,
    fingerprint 203f9556cebbedcf): its pass-2 records show
    verifies=step_1 picked for all eight clauses and merged for
    only the three probed ones (C05/C07/C08). Returns the
    unfillable clauses, in frozen-list order.
    """
    dict_nodes = [node for node in nodes if isinstance(node, dict)]
    if not dict_nodes:
        return []
    if not all(
        _two_pass_node_is_presence_only(node) for node in dict_nodes
    ):
        return []
    return [
        clause
        for clause, missing in clause_work
        if "verifies" in missing and not _clause_has_probes(clause)
    ]


def _two_pass_clause_verifier_companion(
    nodes: list[dict[str, Any]], clause_ids: list[str]
) -> dict[str, Any]:
    """The synthesized verification node for unfillable clauses.

    The build #26 impact-companion philosophy, one seam over: the
    node shape is fully determined by the coverage rule itself --
    a bash node (not presence-only: it runs something) carrying an
    exit_code criterion, depending on every roster node so it runs
    after the work it verifies, declaring verifies for exactly the
    unfillable clauses. Its command is hollow on purpose: the
    per-node pass-2 fill completes it like any other bash node.
    Nothing about the clauses content is fabricated -- the node
    claims only that verification will run, and its criterion
    judges whether it passed.
    """
    existing_ids = {
        node.get("id") for node in nodes if isinstance(node, dict)
    }
    companion_id = "verify_clauses"
    suffix = 2
    while companion_id in existing_ids:
        companion_id = f"verify_clauses_{suffix}"
        suffix += 1
    roster = [
        str(node["id"])
        for node in nodes
        if isinstance(node, dict)
        and isinstance(node.get("id"), str)
        and node.get("id")
    ]
    return {
        "id": companion_id,
        "objective": (
            "Run the tests or checks that verify contract clause(s) "
            + ", ".join(clause_ids)
            + " -- every other node in this plan only creates files, "
            "so this node runs the verification those clauses require"
        ),
        "assigned_claw": "bash",
        "depends_on": roster,
        "inputs": {
            "clauses": {"implements": [], "verifies": list(clause_ids)}
        },
        "criteria": [{"type": "exit_code", "equals": 0}],
    }


def _two_pass_complete(
    response_text: str,
    *,
    settings: LLMSettings,
    goal_text: str | None,
    skeleton_phase: bool,
    phase: str,
    attempt: int,
    clauses: Collection[dict[str, Any]] | None = None,
) -> tuple[str, dict[str, int]]:
    """Pass 2: complete a full-plan emission's hollow fields.

    Returns (text, stats): the assembled plan text (the original
    text, byte-identical, when nothing was filled) and this
    emission's call/fill counts. The pass-1 emission is recorded
    before anything is judged; every pass-2 response is recorded
    with its node and claw as its target, filled or not.

    When ``clauses`` carries the frozen contract list, the scan
    also computes the plan-level clause deficiency (see
    _two_pass_clause_deficiencies) and pass 2 produces the
    missing declarations the same way: a deficient clause engages
    the pass exactly like a deficient node, its fill is recorded
    with the clause id as its target, and a node that gains a
    declaration counts its ``clauses`` field as completed.
    """
    stats = {"calls": 0, "fields_filled": 0, "nodes_completed": 0}
    try:
        payload = parse_json_object(sanitize_llm_output(response_text))
    except Exception:  # noqa: BLE001 — not JSON: parse owns the verdict
        return response_text, stats
    nodes_raw = payload.get("nodes") if isinstance(payload, dict) else None
    if not isinstance(nodes_raw, list):
        return response_text, stats
    # Scan before recording anything: pass 2 engages only when a
    # deficiency exists, and only then are the pass records
    # written — a complete emission leaves the attempt stream
    # exactly as it was before two-pass existed.
    work: list[tuple[dict[str, Any], list[str], list[tuple[Any, list[str]]]]] = []
    for node in nodes_raw:
        if not isinstance(node, dict):
            continue
        missing_inputs = _node_inputs_missing(
            node, skeleton_phase=skeleton_phase
        )
        missing_criteria: list[tuple[Any, list[str]]] = []
        criteria = node.get("criteria")
        if isinstance(criteria, list):
            for criterion in criteria:
                if not isinstance(criterion, dict):
                    continue
                missing_criterion = _criterion_payload_missing(criterion)
                if missing_criterion:
                    missing_criteria.append((criterion, missing_criterion))
        if missing_inputs or missing_criteria:
            work.append((node, missing_inputs, missing_criteria))
    clause_work = _two_pass_clause_deficiencies(
        [node for node in nodes_raw if isinstance(node, dict)], clauses
    )
    # TRACKER #186: a verifies deficiency no roster node can fill
    # (every node presence-only, the clause probe-less) is not a
    # model error the repair loop can re-prompt away -- the merge
    # gate discards the only pick available, deterministically, on
    # every attempt. Synthesize the verification node the coverage
    # rule requires, here, before the fills run: its hollow command
    # joins the per-node work like any other bash node, and the
    # unfillable clauses verifies roles are declared on it
    # directly, so their clause fills keep only the roles a pick
    # can still settle (implements).
    synthesized_verifies: list[str] = []
    companion_node: dict[str, Any] | None = None
    unfillable = _two_pass_verifies_unfillable(
        [node for node in nodes_raw if isinstance(node, dict)],
        clause_work,
    )
    if unfillable:
        companion_node = _two_pass_clause_verifier_companion(
            [node for node in nodes_raw if isinstance(node, dict)],
            [str(clause["id"]) for clause in unfillable],
        )
        synthesized_verifies = list(
            companion_node["inputs"]["clauses"]["verifies"]
        )
        nodes_raw.append(companion_node)
        work.append(
            (
                companion_node,
                _node_inputs_missing(
                    companion_node, skeleton_phase=skeleton_phase
                ),
                [],
            )
        )
        pruned_work: list[tuple[dict[str, Any], list[str]]] = []
        for clause, missing in clause_work:
            roles = [
                role
                for role in missing
                if not (
                    role == "verifies"
                    and str(clause.get("id")) in synthesized_verifies
                )
            ]
            if roles:
                pruned_work.append((clause, roles))
        clause_work = pruned_work
    if not work and not clause_work:
        return response_text, stats
    _record_planner_attempt(
        phase=f"{phase}/pass1",
        attempt=attempt,
        outcome="pass1",
        response_text=response_text,
    )
    changed = False
    completed_nodes: set[int] = set()
    for node, missing_inputs, missing_criteria in work:
        filled_here = 0
        if missing_inputs:
            stats["calls"] += 1
            schema = {
                "type": "object",
                "properties": {
                    field: dict(_TWO_PASS_FIELD_SCHEMAS[field])
                    for field in missing_inputs
                },
                "required": list(missing_inputs),
            }
            raw_fill, fill = _two_pass_call(
                settings,
                _two_pass_inputs_prompt(node, missing_inputs, goal_text),
                schema,
            )
            _record_planner_attempt(
                phase=f"{phase}/pass2",
                attempt=attempt,
                outcome="pass2",
                response_text=raw_fill,
                node_id=str(node.get("id") or "") or None,
                target=str(node.get("assigned_claw") or "") or None,
            )
            if fill:
                inputs = node.get("inputs")
                if not isinstance(inputs, dict):
                    inputs = {}
                    node["inputs"] = inputs
                for field in missing_inputs:
                    if field in fill and _two_pass_field_value_ok(
                        field, fill[field]
                    ):
                        inputs[field] = fill[field]
                        filled_here += 1
        for criterion, missing_criterion in missing_criteria:
            if True:
                stats["calls"] += 1
                ctype = str(criterion.get("type"))
                properties: dict[str, Any] = {
                    "type": {"type": "string", "enum": [ctype]}
                }
                for field in missing_criterion:
                    properties[field] = dict(_TWO_PASS_FIELD_SCHEMAS[field])
                schema = {
                    "type": "object",
                    "properties": properties,
                    "required": list(missing_criterion),
                }
                raw_fill, fill = _two_pass_call(
                    settings,
                    _two_pass_criterion_prompt(
                        node, criterion, missing_criterion, goal_text
                    ),
                    schema,
                )
                _record_planner_attempt(
                    phase=f"{phase}/pass2",
                    attempt=attempt,
                    outcome="pass2",
                    response_text=raw_fill,
                    node_id=str(node.get("id") or "") or None,
                    target=ctype,
                )
                if fill:
                    for field in missing_criterion:
                        if field in fill and _two_pass_field_value_ok(
                            field, fill[field]
                        ):
                            criterion[field] = fill[field]
                            filled_here += 1
        if filled_here:
            stats["nodes_completed"] += 1
            stats["fields_filled"] += filled_here
            completed_nodes.add(id(node))
            changed = True
    if clause_work:
        dict_nodes = [node for node in nodes_raw if isinstance(node, dict)]
        nodes_by_id: dict[str, dict[str, Any]] = {}
        for node in dict_nodes:
            node_id = node.get("id")
            if isinstance(node_id, str) and node_id:
                nodes_by_id.setdefault(node_id, node)
        if nodes_by_id:
            roster = list(nodes_by_id)
            clause_touched: set[int] = set()
            for clause, missing_roles in clause_work:
                stats["calls"] += 1
                schema = {
                    "type": "object",
                    "properties": {
                        role: {"type": "string", "enum": roster}
                        for role in missing_roles
                    },
                    "required": list(missing_roles),
                }
                raw_fill, fill = _two_pass_call(
                    settings,
                    _two_pass_clause_prompt(
                        clause, missing_roles, dict_nodes, goal_text
                    ),
                    schema,
                    system_prompt=_TWO_PASS_CLAUSE_SYSTEM_PROMPT,
                )
                _record_planner_attempt(
                    phase=f"{phase}/pass2",
                    attempt=attempt,
                    outcome="pass2",
                    response_text=raw_fill,
                    target=f"clauses:{clause.get('id')}",
                )
                if fill:
                    for role in missing_roles:
                        pick = fill.get(role)
                        if _two_pass_clause_pick_ok(
                            role,
                            pick,
                            clause=clause,
                            nodes_by_id=nodes_by_id,
                        ) and _two_pass_merge_clause_pick(
                            nodes_by_id[pick], str(clause["id"]), role
                        ):
                            clause_touched.add(id(nodes_by_id[pick]))
            for node_key in clause_touched:
                stats["fields_filled"] += 1
                if node_key not in completed_nodes:
                    completed_nodes.add(node_key)
                    stats["nodes_completed"] += 1
            if clause_touched:
                changed = True
    if synthesized_verifies and companion_node is not None:
        stats["fields_filled"] += len(synthesized_verifies)
        if id(companion_node) not in completed_nodes:
            completed_nodes.add(id(companion_node))
            stats["nodes_completed"] += 1
        changed = True
        print(
            "two-pass clause coverage: synthesized verification "
            f"node {companion_node['id']!r} declaring verifies for "
            f"{synthesized_verifies} -- no roster node could verify "
            "a probe-less clause (all presence-only)."
        )
    if not changed:
        return response_text, stats
    print(
        "two-pass emission: completed "
        f"{stats['fields_filled']} field(s) across "
        f"{stats['nodes_completed']} node(s) in {stats['calls']} "
        "pass-2 call(s); the assembled plan is judged as emitted."
    )
    return json.dumps(payload), stats


def _call_llm_with_repair(
    system_prompt: str,
    user_prompt: str,
    settings: LLMSettings | None,
    *,
    max_repairs: int = 2,
    max_free_reprompts: int = 2,
    goal_text: str | None = None,
    workspace: str | None = None,
    repo_root: str | Path | None = None,
    seed_forbidden: list[str] | None = None,
    pinned_contract: list[dict[str, Any]] | None = None,
    clauses: list[dict[str, Any]] | None = None,
    formatter: FormatterSettings | None = None,
    skeleton: bool = False,
    irreversible_actions: Collection[str] | None = None,
    clause_mode: str = "full",
    clause_required: Collection[str] | None = None,
    clause_probe_failures: Collection[dict[str, Any]] | None = None,
    clause_verify_only: Collection[str] | None = None,
    attempt_phase: str = "plan",
    test_suspect_files: dict[str, str] | None = None,
    clause_facts: Any = None,
    run_budget: RunStagnationBudget | None = None,
    accumulated_written: Collection[str] | None = None,
) -> tuple[list[PlanNode], dict[str, Any]]:
    """Call the LLM and parse the plan, repairing rejected output.

    On LLMResponseError the model is re-prompted with the rejection reason
    and a short description of what was wrong with the failed output —
    never the output itself, which at temperature 0 would just be copied
    again. Bounded: at most ``max_repairs`` repair attempts, then the last
    error is raised. Nothing is silently substituted — a plan the model
    cannot fix is an honest failure.

    The repair prompt also carries the full NODE SHAPE block, so the
    model has the valid node in front of it while fixing the named
    error instead of having to remember it from the system prompt
    (retry #11: the model fixed depends_on and invented
    description/output nodes instead). When the new output drops a
    required field the previous attempt had, the prompt names the
    dropped fields.

    Cheap rejections do not spend the repair budget (retry #12): an
    empty plan, or a rejection whose only errors are stand-in /
    code-overwrite fakes — or placeholder scaffolds (retry #17) — is
    re-prompted for free, up to ``max_free_reprompts`` times. The budget
    is not raised — junk that keeps coming eventually spends repairs and
    the loop still ends (at most 1 + max_free_reprompts + max_repairs
    calls). A cheap rejection past the free cap falls through to the
    repair budget.

    The repair prompt also names the approaches the model has already
    tried and had rejected in this planning call (retry #17: the Flask
    heredoc came back verbatim after a rejection that named the fix),
    so the model is told not to repeat them instead of re-discovering
    the same rejection. ``seed_forbidden`` carries approaches rejected
    in an EARLIER planning call into this one (retry #20: the replan
    phase starts with a fresh forbidden list, so Flask — rejected in
    initial planning — came back as the replan's third attempt). Seeded
    approaches are named in the first repair prompt of this call, with
    their replacements and the consequence, exactly like approaches
    rejected inside this call. The accumulated list is returned in the
    metadata under "rejected_approaches" so the caller can carry it
    into the next planning call.

    ``pinned_contract`` is the module contract an earlier accepted
    plan version pinned (module contract pinning): it is rendered
    into every repair prompt as binding and passed to parse, which
    validates each candidate against it and rejects a candidate
    that declares a different contract.

    A run of empty plans is answered with a concrete grounded skeleton
    (retry #16): after any empty reply the next repair prompt carries a
    fill-in-the-blanks plan skeleton for the route goal, so the model has
    structure to complete instead of giving up again. And when the budget
    is exhausted on empty plans, the raised error names the grounded move
    instead of failing silently on an empty reply. A second empty plan in
    the same call gets the skeleton again but with the count and the
    consequence named (retry #21): the model returned an empty plan twice
    despite the skeleton, so the repeat names how many empties there have
    been and that the free re-prompts are used up — the budget itself is
    unchanged. A placeholder rejection gets the skeleton too (retry #21):
    the repair round after a placeholder stub carries the fill-in-the-
    blanks with the actual branch code and a runnable test, not just the
    prohibition.

    The repair prompt also steers back to the scaffold shape when the
    previous plan used it and failed only on command/criterion strings
    (retry #25): attempt 1's scaffold plan was good code rejected for
    two interpreter paths, and attempts 2/3 abandoned the shape for
    sed -i one-liners. When the rejection names no content defect, the
    prompt says the shape was right and to fix only the named strings
    (_shape_steering_block).

    After an overwrite-guard rejection the repair prompt instead
    carries the extension block (retry #28): the failed scaffold's
    FULL dropped-definition list recomputed against the module on
    disk, the module's full definition list, and the concrete pattern
    (the full updated module, definitions in place, plus the new
    code) — and the shape-steering block stays silent, because the
    guard's code is a content-defect code
    (_extension_steering_block).

    After a materialization rejection the repair prompt carries the
    materialization block (retry #33): the failed edit recomputed
    against the module on disk, the module's full definition list,
    the anchor's own indentation, the module's skeleton, and the
    keep-the-edit-form pattern — the extension block's trigger is
    the guard's phrase alone, so before this the repair prompt
    carried only the rejection text and the generic shape example,
    and the repair round abandoned the edit form for a full-content
    scaffold (_materialization_steering_block).

    The repair prompt only steers if the model receives it (retry
    #22): the prompts exceed Ollama's 4096-token context window,
    so planner/replan calls use _PLANNER_NUM_CTX instead. The
    wider window is applied here, not in the driver or intake, so
    the intake path keeps the 4096 default. An explicit num_ctx on
    the caller's settings is respected, never overridden.

    Cycle 2: every call on the Ollama path carries the plan
    envelope schema as its format constraint (steal #1 — a
    caller-supplied schema is respected, like num_ctx); every
    repair prompt restates the task verbatim (steal #5
    re-grounding — the full original prompt already rides along,
    and the restatement puts the unchanged goal directly over the
    rejection, where a drifting repair cannot miss it); a repair
    that widens the first rejected plan's write/dependency scope
    is rejected as 'scope_widening' (steal #5 scope lock); the
    identical rejection signature three times in a row raises
    StuckRepairError and escalates (steal #5 stuck detection);
    and when ``formatter`` is configured, each response first
    passes through the formatter re-emission (steal #7 plumbing).

    L1 (2026-11-23): when an accepted plan couples NEW modules
    its own "contract" declaration omitted — the omission the
    definitive exam measured at zero emissions across every
    candidate on two models — one extra call re-asks for the
    plan under the contract-required schema variant, so the
    decoder cannot emit the envelope without the array. The
    re-asked plan replaces the accepted one only if it parses
    clean, declares every coupled module itself, and passes
    the same scope lock; otherwise the accepted plan stands,
    its contract completed by derivation
    (_contract_constrained_reask). Either outcome is recorded
    in the returned metadata under CONTRACT_REASK_METADATA_KEY
    — a non-adoption names its gate and the concrete failing
    detail, never a bare None. The re-ask fires at most
    once per planning call, only when no contract pin governs,
    and only under the planner-owned schema — a caller-supplied
    schema is respected, never replaced.

    Campaign build #4: every rejected attempt's plan-shape facts
    are recorded (_plan_attempt_facts) and, from the second
    repair on, the repair prompt carries the PLAN-ATTEMPT
    ANCHORING block — the prior attempts' measured facts plus
    DO-NOT-REGRESS constraints for properties an earlier attempt
    satisfied and the latest lost (exam arm #13: each attempt
    fixed the named rejection and regressed a different property,
    so no attempt ever held every validated property at once).
    On success the history rides the returned metadata under
    ATTEMPT_ANCHORING_METADATA_KEY.

    Campaign build #7: ``clause_mode`` / ``clause_required`` are
    threaded to parse (the delta clause rule for re-plan calls)
    and to the attempt facts, so a re-plan's anchoring measures
    the delta properties — open-clause coverage and declared-node
    counts — alongside the full-list counts. (BACKLOG #154:
    clause_coverage rejections are cheap-class now — see
    _collect_plan_error_records — so a clause-only rejection
    re-prompts for free before spending repairs.)

    Campaign build #9: every attempt in this cycle is persisted
    via _record_planner_attempt under ``attempt_phase`` (the
    caller's phase name — "plan_skeleton" for the initial
    planner, "replan_skeleton" for a re-plan), with its outcome
    and, on a rejection, the structured error codes. Recording
    changes no decision this function makes.

    Campaign build #11: at the skeleton phases, parse corrects
    content intents that contradict the tree before judging the
    attempt (arm #20's five-attempt death on a deterministic
    fact); the corrections ride the attempt records kept here —
    from the accepted plan's metadata, or from the rejection
    itself — and every skeleton repair prompt carries the
    SKELETON TARGET FACTS block: the rejected skeleton's write
    targets with their measured existence and legal intents.

    Campaign build #28: parse normalizes a declared clause id
    that unambiguously truncates one frozen id before judging
    the attempt (arm #36: two truncations judged as inventions),
    and every repair prompt in a clauses-carrying call re-states
    the full clause declaration contract next to the rejection —
    arm #36's third attempt regressed the declaration shape its
    second attempt had held, because the re-ask carried only the
    latest error deltas. Clauses-free calls are unchanged.

    Campaign build #31: a rejection carrying the structured
    response_truncated code (parse's diagnosis of a reply cut off
    mid-JSON — arm #39's re-plan died on three, each retry handed
    strictly less generation room than the last) is repaired with
    a COMPACT prompt: the original prompt plus the truncation
    block, with the growth blocks (contract/clauses re-renders,
    steering, anchoring) emptied, because they spend the context
    room whose exhaustion caused the failure; the block escalates
    its compactness demand on a second truncation in the same
    call. Every other rejection builds its prompt exactly as
    before, and the budget accounting is unchanged — a truncation
    spends a repair like any other real rejection.

    Skeleton budget fix (2026-12-12): r2-02's initial skeleton
    call at e231ec8 answered field_too_long rejections by writing
    longer until a reply truncated — twice in one call. The
    skeleton prompts now state the prose caps the validator judges
    (they were in no prompt); a field_too_long repair carries the
    FIELD LENGTH block (shorter, numerically capped, delete —
    don't rephrase); a second truncated reply in one call
    escalates immediately instead of building build #31's
    tightened retry (the compact retry keeps its one chance); and
    the anchoring block compacts attempts older than the newest
    two, so the repair apparatus stops growing linearly. The
    addendum (same day): a whole-response repetition guard
    (response_repetitive — r2-02's attempt 6 was a two-paragraph
    loop wearing a truncation's clothes), the NODE SHAPE block
    in the initial prompt's tail (every sibling prompt carried
    the shape; the first-attempt skeleton prompt never did), and a char budget on the EXISTING FILES
    section.
    """
    # Retry #22: derive the effective settings once, before the loop,
    # so every call in this planning call (initial + repairs) gets
    # the planner context window. A caller that already set num_ctx
    # keeps its value.
    if settings is None:
        effective_settings = LLMSettings.from_env()
    else:
        effective_settings = settings
    if effective_settings.num_ctx is None:
        effective_settings = dataclass_replace(
            effective_settings, num_ctx=_PLANNER_NUM_CTX
        )
    # Planner schema redesign (2026-11-19): the generation ceiling,
    # same rule as num_ctx — a caller that already set num_predict
    # keeps their value. The fuse exists because an unbounded
    # generation is the one planner failure parse-time checks
    # cannot bound: they judge the output only after it exists.
    if effective_settings.num_predict is None:
        effective_settings = dataclass_replace(
            effective_settings, num_predict=_PLANNER_NUM_PREDICT
        )
    # Cycle 2 (steal #1): the plan envelope is grammar-constrained at
    # decode time on the Ollama path, so the envelope's shape is
    # guaranteed by the decoder instead of repaired after the fact.
    # A caller-supplied schema is respected, never overridden — the
    # same rule as num_ctx above.
    planner_schema_owned = False
    if (
        effective_settings.format_schema is None
        and effective_settings.format_mode is None
        and effective_settings.backend == "ollama"
    ):
        # Build #14: an explicit format_mode is the caller's stated
        # expectation and is never overridden here — the same rule
        # as a caller-supplied schema above.
        # Planner contract hardening (2026-12-15): the full-plan
        # emission (clause_mode="full") installs the strict node
        # variant, with the frozen clause ids injected as the
        # declaration enum -- the 7e12949 product test's rejections
        # were empty-field collapses the loose envelope permits.
        # QUEUE #183 (re-plan success slice 3): the re-plan
        # skeleton (attempt_phase="replan_skeleton", clause_mode
        # "delta") installs the strict variant too -- the e41f907
        # batch's re-plan nodes were 449/449 missing assigned_claw
        # and criteria under the loose envelope, and no code path
        # inherits either field from the restated node, so the
        # exemption's premise (fields settled elsewhere) does not
        # hold on this path. Other delta callers keep the
        # envelope variant exactly as before.
        strict_clause_ids: list[str] | None = None
        if (
            clause_mode == "full" or attempt_phase == "replan_skeleton"
        ) and clauses:
            strict_clause_ids = [
                str(clause["id"])
                for clause in clauses
                if isinstance(clause, dict) and clause.get("id")
            ] or None
        effective_settings = dataclass_replace(
            effective_settings,
            format_schema=plan_envelope_schema(
                strict_nodes=(
                    clause_mode == "full"
                    or attempt_phase == "replan_skeleton"
                ),
                clause_ids=strict_clause_ids,
                # QUEUE #181/#184-P2: every phase of this caller
                # gets the validator's prose caps typed into its
                # grammar (maxLength) -- the re-plan skeleton path
                # measured the degeneration first, but the audit
                # showed the same unbounded fields on the full-plan
                # and skeleton phases of this same call.
                cap_prose_fields=True,
            ),
            format_mode="schema",
        )
        planner_schema_owned = True
    # INTAKE #32 follow-up: no model-fit preflight at this layer.
    # The consultation lives at the intake transport boundary (in
    # call_llm), so a substituted transport never triggers a live
    # fit probe; a real transport stop surfaces at the call site
    # below as LLMPreflightError and is converted there.
    # Campaign build #11: the skeleton-phase flag, captured before
    # the loop — the empty-plan branch inside it rebinds the local
    # name ``skeleton`` to the grounded-skeleton TEXT (the
    # long-standing shadowing), so the phase is read here.
    is_skeleton_phase = skeleton
    prompt = user_prompt
    last_error: LLMResponseError | None = None
    prev_response_text: str | None = None
    repairs_used = 0
    free_used = 0
    empty_streak = 0
    empty_count = 0
    # Cycle 2 (steal #5): repair-discipline state — the write scope
    # of the first rejected plan in this call (the scope lock's
    # baseline) and the current run of identical rejection
    # signatures (the stuck detector's input).
    baseline_paths: set[str] | None = None
    baseline_installs = False
    # Paths any prompt in this call has named — accumulated, since
    # the harness's steering across rounds is all endorsed scope for
    # the scope lock (see _scope_widening_error).
    endorsed_paths: set[str] = set()
    last_signature: frozenset | None = None
    signature_streak = 0
    # BACKLOG #160 (F4): every counted signature this call, in
    # order — the period-2 oscillation detector's input (the
    # streak above resets on each alternation and cannot see a
    # cycle; see _signature_oscillation).
    signature_history: list[frozenset] = []
    # Tracker #184 P3: when a run-scoped stagnation budget is in
    # effect (an explicit run_budget, or the run scope opened by
    # the loop), the oscillation detector's history IS the budget's
    # history -- shared across every planning call in the run and
    # never reset by a re-brief, a strategy switch, or a fresh
    # invocation. Without a budget the per-call history is exactly
    # the pre-P3 behaviour.
    _run_budget = (
        run_budget if run_budget is not None else current_run_budget()
    )
    if _run_budget is not None:
        signature_history = _run_budget.signature_history  # type: ignore[assignment]
    # Repair stagnation (2026-11-29): behind
    # FREETALON_REPAIR_STAGNATION_ENABLED (default off), a
    # tracker fingerprints each failed attempt in this call
    # (see stagnation.py). Flag off, the tracker is None and
    # nothing in this loop changes.
    stagnation_tracker = (
        RepairStagnationTracker(limit=repair_stagnation_limit())
        if repair_stagnation_enabled()
        else None
    )
    # Localized recovery (2026-12-18, consultation 2026-12-17):
    # behind FREETALON_LOCALIZED_RECOVERY_ENABLED (default off),
    # a ledger observes this call's counted rejection signatures
    # and owns the repair policy over them (localized_recovery.py).
    # Flag off, the ledger is None and nothing in this loop
    # changes. The joint-constraint block a policy switch arms is
    # sticky for the rest of the call: the constraints it names
    # stay jointly binding on every later repair in the call.
    # Run-scoped ledger (2026-12-18 slice 2): when a run budget is
    # in effect, the ledger lives on it -- one ledger per loop run,
    # carried across planning calls via the same channel that
    # carries signature_history above, never rebuilt per call.
    # Without a run budget the per-call ledger is exactly the
    # pre-slice behaviour. Flag off, no ledger is created or
    # consulted and the budget fields stay untouched.
    recovery_ledger = None
    recovery_block = ""
    if localized_recovery_enabled():
        if _run_budget is not None:
            if _run_budget.recovery_ledger is None:
                _run_budget.recovery_ledger = RecoveryLedger()
            recovery_ledger = _run_budget.recovery_ledger
            recovery_block = _run_budget.recovery_block or ""
            if _run_budget.recovery_blocked is not None:
                # This run already blocked on this route: do not
                # spend another LLM call re-briefing it.
                _prior = _run_budget.recovery_blocked
                _early_blocked = LocalizedRecoveryBlockedError(
                    "Localized recovery blocked: this run already "
                    "reached a blocked decision for the oscillating "
                    "rejection route (run-scoped ledger); the same "
                    "repair is not asked again in this run.",
                    decision=_prior if hasattr(_prior, "action") else None,
                )
                attach_delta_accounting(
                    _early_blocked, _run_budget.delta_accounting
                )
                raise _early_blocked
        else:
            recovery_ledger = RecoveryLedger()
    # Sequential single-constraint repair (2026-12-18 slice 3):
    # behind the same flag (the plan exists only when the ledger
    # does), a per-call sequence over the codes of a multi-code
    # failure -- see localized_recovery.SequentialRepairPlan.
    # While a step is live, seq_block carries its prompt block
    # and seq_rejection_text the rejection filtered to the
    # active code's records. Flag off, both stay inert and no
    # prompt byte changes.
    # Delta caller (2026-12-18 slice 4): the accounting lives
    # beside the ledger -- on the run budget when one is in
    # effect (run-scoped, never reset by a planning call), else
    # per planning call. Flag off, it stays None and nothing in
    # this loop consults it.
    delta_accounting = None
    # Suite-gate completion engagement counter (2026-12-19): the
    # _complete_suite_gate_depends_on callsite below records each
    # consultation as fired (records returned) or not-fired, and
    # the totals are stamped into the plan metadata beside
    # delta_recovery so a smoke reads engagement in one line
    # instead of inferring it outcome-side. Flag off, the delta
    # path never runs and nothing is stamped.
    suite_gate_completion_counts = {"fired": 0, "not_fired": 0}
    # Unittest-module completion engagement counter (2026-12-23):
    # the _complete_unittest_module_delta callsite below records
    # each consultation the same way, stamped beside
    # suite_gate_completions so a smoke reads both in one place.
    unittest_module_completion_counts = {"fired": 0, "not_fired": 0}
    if recovery_ledger is not None:
        if _run_budget is not None:
            if _run_budget.delta_accounting is None:
                _run_budget.delta_accounting = DeltaAccounting()
            delta_accounting = _run_budget.delta_accounting
        else:
            delta_accounting = DeltaAccounting()
    # Sequential lifetime vs the delta caller (slice 4): when a
    # run budget is in effect the sequential plan is carried on
    # it, beside the ledger -- a delta repair consults the one
    # queue for its call and never resets the deferred codes,
    # which therefore survive planning calls in a run exactly as
    # ledger counts do. Without a run budget the plan is per
    # planning call, exactly as slice 3 landed it.
    sequential_plan = None
    if recovery_ledger is not None:
        if _run_budget is not None:
            if _run_budget.sequential_plan is None:
                _run_budget.sequential_plan = SequentialRepairPlan()
            sequential_plan = _run_budget.sequential_plan
        else:
            sequential_plan = SequentialRepairPlan()
    seq_block = ""
    seq_rejection_text: str | None = None
    # Monotone re-plan freeze (2026-12-23, blocked/oscillation
    # diagnosis Slice C): beside the ledger, on the run budget
    # when one is in effect (per planning call otherwise), so
    # the frozen fields survive re-briefs exactly as the ledger
    # does. Flag off, the ledger is None, no freeze exists, and
    # nothing in this loop consults it. The per-attempt
    # imposition trackers name the fields the freeze imposed on
    # the CURRENT candidate, so a rejection landing on an imposed
    # field yields that freeze (see freeze_observe).
    replan_freeze = None
    if recovery_ledger is not None:
        if _run_budget is not None:
            if _run_budget.replan_freeze is None:
                _run_budget.replan_freeze = ReplanFreeze()
            replan_freeze = _run_budget.replan_freeze
        else:
            replan_freeze = ReplanFreeze()
    freeze_counts = {"clause_imposed": 0, "command_imposed": 0, "yielded": 0}
    _freeze_imposed_clause = False
    _freeze_imposed_commands: set[str] = set()

    def _attach_call_accounting(exc):
        # Observability rider (2026-12-23): the terminal error
        # carries this call's delta accounting AND its completion
        # counters, so a failed call's engagement is persisted
        # (planning-failure stamp -> run_state) instead of riding
        # only the accepted plan's metadata.
        attach_delta_accounting(exc, delta_accounting)
        attach_completion_accounting(
            exc,
            suite_gate_completions=suite_gate_completion_counts,
            unittest_module_completions=unittest_module_completion_counts,
        )
        return exc
    # The pending delta for the NEXT attempt: (candidate node
    # dicts, failing node ids, rejection records) when the repair prompt just built
    # was a delta prompt, else None. The next response is then
    # read as a minimal delta, applied via apply_delta, and the
    # merged plan is what parse judges. Per planning call by
    # construction (it names one rejected candidate); the
    # accounting it feeds is run-scoped above.
    delta_pending: tuple | None = None
    delta_refusal: LLMResponseError | None = None
    delta_attempt_applied = False
    # Seed with approaches rejected in an earlier planning call, in
    # order, deduplicated — the first repair prompt of this call already
    # names them (retry #20).
    rejected_approaches: list[str] = []
    for seeded in seed_forbidden or []:
        if isinstance(seeded, str) and seeded and seeded not in rejected_approaches:
            rejected_approaches.append(seeded)
    spent_repair = False
    contract_reask_done = False
    # Campaign build #31: attempts in this call whose reply was
    # cut off mid-JSON; the truncation block escalates on the
    # second (see _truncation_steering_block).
    truncation_count = 0
    truncation_free_used = 0  # BACKLOG #124D: one free truncation retry
    # Skeleton budget fix (2026-12-12): degenerate replies
    # (response_truncated / response_repetitive) counted at
    # rejection time; the second in one call escalates.
    degenerate_responses = 0
    # Campaign build #4: per-attempt plan-shape facts for the
    # anchoring block (see the section above this function). One
    # entry per rejected attempt, in order; the block is rebuilt
    # from the whole history each round, so a property established
    # by ANY earlier attempt anchors every later repair.
    attempt_history: list[dict[str, Any]] = []
    attempt_no = 0
    # Two-pass emission (2026-12-15): this call's pass-2 totals,
    # stamped on the accepted plan's metadata like the anchoring
    # trail — system-owned, never carried in from a payload.
    two_pass_totals = {"calls": 0, "fields_filled": 0, "nodes_completed": 0}
    while True:
        _freeze_imposed_clause = False
        _freeze_imposed_commands = set()
        endorsed_paths |= _prompt_named_paths(prompt)
        try:
            response_text = call_llm(
                system_prompt, prompt, settings=effective_settings
            )
        except LLMPreflightError as exc:
            # A real run whose model only partially offloads stops
            # here, before the timeout/re-issue pattern can form.
            # Converted to LLMResponseError so build #26's invariant
            # holds: the stop is recorded as this run's
            # planning_failure (a FAILED plan with the reason named),
            # never an uncaught exception that kills a driver.
            raise LLMResponseError(str(exc)) from exc
        # BACKLOG #146: capture transport metadata NOW — a later
        # formatter/parse call would overwrite the intake record.
        attempt_transport = last_transport_metadata()
        attempt_no += 1
        # Delta caller (slice 4): when the previous repair prompt
        # was a delta prompt, this response is a MINIMAL DELTA,
        # not a whole envelope. Deterministic code applies it
        # over the rejected candidate via apply_delta; the merged
        # plan (serialized back to an envelope) is what parse
        # judges below -- full revalidation, so a delta that
        # fixes one constraint and breaks another is rejected by
        # the validator, never silently accepted. A locked-node
        # mutation refuses the whole delta: the refusal becomes
        # this attempt's named rejection (delta_locked_mutation)
        # and the loop repairs from the unmutated candidate. The
        # formatter and two-pass passes are skipped for a delta
        # attempt: they judge/re-emit whole envelopes, and the
        # merged envelope here is deterministic code output.
        delta_attempt = delta_pending is not None
        delta_attempt_applied = False
        delta_refusal = None
        if delta_pending is not None:
            _candidate_nodes, _failing_ids, _suite_records = (
                delta_pending
            )
            delta_pending = None
            _delta_nodes = parse_delta_nodes(response_text)
            if _delta_nodes is None:
                if delta_accounting is not None:
                    delta_accounting.refused_locked += 1
                delta_refusal = _attach_plan_errors(
                    LLMResponseError(
                        "Delta repair refused: the delta reply "
                        "carried no parseable node list, so no "
                        "part of it was applied; the rejected "
                        "plan stands unchanged."
                    ),
                    [
                        PlanError(
                            code="delta_locked_mutation",
                            message=(
                                "delta reply carried no parseable "
                                "node list; delta refused whole"
                            ),
                            node_id=None,
                        )
                    ],
                )
            else:
                if localized_recovery_enabled():
                    # Delta pass-2 completion (2026-12-19, delta
                    # re-price diagnosis): a delta attempt otherwise
                    # skips the formatter and two-pass passes, so the
                    # claw-conditional inputs pass 2 exists to fill
                    # (bash command, scaffold file_path /
                    # content_intent) stayed missing on frontier
                    # nodes and every applied delta failed full
                    # revalidation (32/32 at 95e1acd). Behind the
                    # localized-recovery flag, the delta reply's
                    # nodes now run through the same per-node pass-2
                    # completion BEFORE apply_delta / revalidation.
                    # Clauses stay None: a delta's coverage rule is
                    # the brief's required set, not the frozen list.
                    # An unparseable completed text keeps the raw
                    # delta nodes -- completion is never a gate.
                    # Flag off, this block never runs and the delta
                    # path is byte-identical to before.
                    _delta_text, _delta_stats = _two_pass_complete(
                        json.dumps(
                            {"nodes": _delta_nodes, "metadata": {}}
                        ),
                        settings=effective_settings,
                        goal_text=goal_text,
                        skeleton_phase=is_skeleton_phase,
                        phase=attempt_phase,
                        attempt=attempt_no,
                        clauses=None,
                    )
                    for _key in two_pass_totals:
                        two_pass_totals[_key] += _delta_stats[_key]
                    _completed_nodes = parse_delta_nodes(_delta_text)
                    if _completed_nodes is not None:
                        _delta_nodes = _completed_nodes
                _merged, _violations = apply_delta(
                    _candidate_nodes, _failing_ids, _delta_nodes
                )
                if _violations:
                    if delta_accounting is not None:
                        delta_accounting.refused_locked += 1
                    delta_refusal = _attach_plan_errors(
                        LLMResponseError(
                            "Delta repair refused whole: "
                            + ", ".join(_violations)
                            + " -- a delta that mutates a locked "
                            "node is never partially applied; the "
                            "rejected plan stands unchanged."
                        ),
                        [
                            PlanError(
                                code="delta_locked_mutation",
                                message=(
                                    f"delta refused whole: {violation}"
                                ),
                                node_id=violation.split(":", 1)[-1],
                            )
                            for violation in _violations
                        ],
                    )
                else:
                    if delta_accounting is not None:
                        delta_accounting.applied += 1
                    delta_attempt_applied = True
                    # Suite-placement delta completion
                    # (2026-12-19): when the rejection that armed
                    # this delta was SOLELY suite_placement on a
                    # pure full-suite node, deterministically
                    # complete the merged node's depends_on over
                    # the candidate's write nodes (see
                    # _complete_suite_gate_depends_on) before
                    # revalidation -- the delta reply's only
                    # fillable field for that node is its command,
                    # which cannot change the outcome. Any other
                    # rejection shape leaves the merged plan
                    # byte-identical. This block runs only on a
                    # delta attempt, which exists only flag-on.
                    _suite_completion_records = (
                        _complete_suite_gate_depends_on(
                            _merged, _suite_records
                        )
                    )
                    if _suite_completion_records:
                        suite_gate_completion_counts["fired"] += len(
                            _suite_completion_records
                        )
                    else:
                        suite_gate_completion_counts["not_fired"] += 1
                    # Unittest-module delta completion
                    # (2026-12-23, run-104 diagnosis): when the
                    # rejection that armed this delta was SOLELY
                    # unittest_module and the validator identified
                    # exactly one grounded replacement module,
                    # rewrite the merged node's module argument
                    # deterministically (see
                    # _complete_unittest_module_delta) before
                    # revalidation -- for this shape the delta
                    # reply's fillable command field is refilled
                    # byte-identically, which is what stalled
                    # run 104. Any other rejection shape leaves
                    # the merged plan byte-identical. FIX 317-A
                    # (2027-01-01): the frozen clause list now
                    # rides along so a mixed (unittest_module +
                    # probe-gated clause_coverage) rejection --
                    # run 317's pair -- completes both halves in
                    # the same pass; every other mixed shape
                    # still refuses inside the completion.
                    _unittest_completion_records = (
                        _complete_unittest_module_delta(
                            _merged,
                            _suite_records,
                            repo_root=repo_root,
                            extra_written=accumulated_written,
                            clauses=clauses,
                        )
                    )
                    if _unittest_completion_records:
                        unittest_module_completion_counts[
                            "fired"
                        ] += len(_unittest_completion_records)
                    else:
                        unittest_module_completion_counts[
                            "not_fired"
                        ] += 1
                    response_text = json.dumps(
                        {"nodes": _merged, "metadata": {}}
                    )
        if formatter is not None and not delta_attempt:
            # Steal #7 plumbing: the configured formatter pass
            # re-emits the response under the envelope schema before
            # parsing. What is parsed — and described back to the
            # model on a rejection — is the formatted text: it is the
            # plan being judged.
            response_text = reformat_plan_output(
                response_text, effective_settings, formatter
            )
        if not delta_attempt and planner_schema_owned and (
            clause_mode == "full" or attempt_phase == "replan_skeleton"
        ):
            # Two-pass emission (2026-12-15): pass 1 is the
            # emission just received, under the strict envelope;
            # pass 2 completes its claw-conditional inputs and
            # criterion payloads per node under claw-specific
            # schemas and produces the plan's clause declarations
            # from the frozen list (2026-12-16), and the assembled
            # text is what parse judges below. Caller-schema calls
            # never enter here.
            # QUEUE #187: the re-plan skeleton path
            # (attempt_phase="replan_skeleton", clause_mode="delta")
            # enters for the per-node completion ONLY. The b1ac069
            # batch measured why the delta exemption was wrong for
            # this path: 204 of 204 replan_skeleton attempts were
            # rejected, and 274 of 274 emitted bash nodes carried
            # inputs={clauses} with NO command at all -- the strict
            # grammar (#183) cannot require inputs.command (a
            # claw-conditional field JSON Schema expresses only
            # via if/then, which the GBNF conversion does not
            # reliably support), so the command class the full-plan
            # path closes with pass 2 stayed open here and the
            # validator rejected every attempt after the fact.
            # Clause completion does NOT extend to the delta: a
            # delta coverage rule is the brief's required set, not
            # the full frozen list, so clauses are passed only on
            # the full-plan path -- a re-plan's declarations stay
            # exactly as the strict grammar and the delta
            # validators judge them. Other delta callers (not the
            # re-plan skeleton) never enter here.
            response_text, pass_stats = _two_pass_complete(
                response_text,
                settings=effective_settings,
                goal_text=goal_text,
                skeleton_phase=is_skeleton_phase,
                phase=attempt_phase,
                attempt=attempt_no,
                clauses=clauses if clause_mode == "full" else None,
            )
            for key in two_pass_totals:
                two_pass_totals[key] += pass_stats[key]
        if replan_freeze is not None and not delta_attempt:
            # Monotone freeze (Slice C), whole-plan path: the
            # frozen fields are re-imposed on the emitted
            # candidate before validation -- recorded in
            # freeze_counts and stamped on acceptance, never
            # silent. The delta branch imposes on the merged plan
            # instead (above). An empty freeze (first attempts,
            # flag off) makes this a no-op.
            _frozen_payload = _json_object_from_text(response_text)
            _frozen_nodes = (
                _frozen_payload.get("nodes")
                if isinstance(_frozen_payload, dict)
                else None
            )
            if isinstance(_frozen_nodes, list) and _frozen_nodes:
                _freeze_records = freeze_apply(replan_freeze, _frozen_nodes)
                if _freeze_records:
                    for _rec in _freeze_records:
                        if _rec["field"] == "clauses":
                            freeze_counts["clause_imposed"] += 1
                            _freeze_imposed_clause = True
                        else:
                            freeze_counts["command_imposed"] += 1
                            _freeze_imposed_commands.add(_rec["node"])
                    response_text = json.dumps(_frozen_payload)
        try:
            if delta_refusal is not None:
                # Delta caller (slice 4): a refused delta is this
                # attempt's rejection -- recorded, signature-counted
                # and budgeted by the same except path as any
                # validator rejection below.
                raise delta_refusal
            _parse_kwargs: dict[str, Any] = dict(
                goal_text=goal_text,
                workspace=workspace,
                repo_root=repo_root,
                pinned_contract=pinned_contract,
                clauses=clauses,
                skeleton=skeleton,
                irreversible_actions=irreversible_actions,
                clause_mode=clause_mode,
                clause_required=clause_required,
                clause_probe_failures=clause_probe_failures,
                clause_verify_only=clause_verify_only,
                replan_skeleton=(attempt_phase == "replan_skeleton"),
                extra_written=accumulated_written,
                test_suspect_files=test_suspect_files,
                clause_facts=clause_facts,
                # Deterministic full-suite relocation (2026-12-15):
                # the full-plan path only — the same gate that
                # installs the strict envelope and two-pass
                # emission above. Delta replans and caller-schema
                # calls parse byte-identically to before.
                suite_relocation=(
                    planner_schema_owned and clause_mode == "full"
                ),
                # Deterministic missing-directory redirect
                # (2026-12-16): the full-plan path only -- the
                # same gate as the suite relocation above, so
                # pass-2 fills that introduce a freetalon/tests/
                # target are corrected by the parse that judges
                # the assembled text.
                path_redirect=(
                    planner_schema_owned and clause_mode == "full"
                ),
            )
            try:
                nodes, metadata = parse_planner_response(
                    response_text, **_parse_kwargs
                )
            except LLMResponseError as _consult_exc:
                # Whole-plan completion consultation (2026-12-23,
                # blocked/oscillation diagnosis Slice A.2/A.3): a
                # candidate whose ONLY rejection class is
                # unittest_module is put to the deterministic
                # completion -- with the run's accumulated writes
                # in scope -- BEFORE
                # any rejection signature is counted or the
                # recovery ledger observes it. A candidate the
                # machine repairs is accepted here and never arms
                # a policy switch or a run-wide block; a candidate
                # it cannot repair propagates unchanged to the
                # except path below. Gated on the ledger existing
                # (localized recovery on), mirroring the delta
                # consultation's flag discipline. Originally
                # scoped to the re-planning layer (replan_skeleton):
                # every then-diagnosed death was a re-plan call's
                # whole-fragment re-emission, while the initial
                # planner's sole-unittest_module candidates were
                # believed to have their route -- the ledger's
                # delta caller (runs 104/105 completed through
                # it). H4-D3 (2026-12-31, draw-2 diagnosis): that
                # belief was wrong for a fresh heldout planning
                # call -- task p2 died in BOTH draws in the
                # initial call, which has no delta attempt, so
                # the delta route never existed for it and the
                # repair loop re-asked the model into the stuck
                # detector. The consultation therefore also fires
                # on the initial planning call (plan_skeleton,
                # the skeleton call plan_task_intent makes), under
                # the same flag discipline. Other phases keep
                # their existing routes byte-identically (the
                # generic plan phase delta route included).
                _consult_records: list[dict[str, Any]] = []
                if recovery_ledger is not None and attempt_phase in (
                    "replan_skeleton",
                    "plan_skeleton",
                ):
                    _consult_codes = {
                        _record.code
                        for _record in (_consult_exc.plan_errors or [])
                    }
                    # FIX 317-A (2027-01-01, run-317 diagnosis):
                    # the consultation also fires on the mixed
                    # pair {unittest_module, clause_coverage} --
                    # run 317's re-plans carried exactly that
                    # signature, so the sole-code gate here never
                    # consulted the completion and the identical
                    # candidate re-emitted into the stall /
                    # blocked ledgers. The completion itself
                    # refuses every clause_coverage companion
                    # outside the probe-gated verifies-missing
                    # shape, so widening the gate admits no new
                    # completion the function would not judge.
                    if _consult_codes and _consult_codes <= {
                        "unittest_module",
                        "clause_coverage",
                    } and "unittest_module" in _consult_codes:
                        _consult_payload = _json_object_from_text(
                            response_text
                        )
                        _consult_nodes = (
                            _consult_payload.get("nodes")
                            if isinstance(_consult_payload, dict)
                            else None
                        )
                        if isinstance(_consult_nodes, list) and _consult_nodes:
                            _consult_records = (
                                _complete_unittest_module_delta(
                                    _consult_nodes,
                                    list(_consult_exc.plan_errors or []),
                                    repo_root=repo_root,
                                    extra_written=accumulated_written,
                                    clauses=clauses,
                                )
                            )
                            if _consult_records:
                                unittest_module_completion_counts[
                                    "fired"
                                ] += len(_consult_records)
                                response_text = json.dumps(_consult_payload)
                            else:
                                unittest_module_completion_counts[
                                    "not_fired"
                                ] += 1
                if not _consult_records:
                    raise
                nodes, metadata = parse_planner_response(
                    response_text, **_parse_kwargs
                )
            if attempt_phase == "replan_skeleton":
                payload_error = _replan_skeleton_payload_error(response_text)
                if payload_error is not None:
                    raise payload_error
            if baseline_paths is not None:
                # Steal #5 scope lock: a repair that parses is still
                # a rejection when it leaves the endorsed scope —
                # the rejected plan's files, the paths the harness's
                # prompts have named in this call, and the task's
                # workspace (see _scope_widening_error). The widening
                # plan is converted into a named rejection and
                # repaired like any other; when the budget ends it
                # escalates like any other.
                scope_error = _scope_widening_error(
                    nodes,
                    baseline_paths,
                    baseline_installs,
                    endorsed_paths,
                    repo_root,
                    workspace=workspace,
                )
                if scope_error is not None:
                    raise scope_error
            reask_record: dict[str, Any] | None = None
            if (
                not contract_reask_done
                and pinned_contract is None
                and planner_schema_owned
                and not skeleton
            ):
                # Campaign build #5: the re-ask derives omitted
                # contract entries from node CONTENTS (the plan's
                # coupling); a skeleton has none, so the re-ask
                # cannot fire at this phase. Contract derivation
                # and pinning run on the ASSEMBLED plan instead
                # (plan_task_intent's assembly parse), where the
                # contents exist.
                contract_reask_done = True
                omitted = _contract_omitted_modules(
                    nodes, response_text, repo_root
                )
                if omitted:
                    upgraded, reask_record = _contract_constrained_reask(
                        system_prompt,
                        prompt,
                        effective_settings,
                        omitted=omitted,
                        goal_text=goal_text,
                        workspace=workspace,
                        repo_root=repo_root,
                        formatter=formatter,
                        baseline_paths=baseline_paths,
                        baseline_installs=baseline_installs,
                        endorsed_paths=endorsed_paths,
                        clauses=clauses,
                        clause_mode=clause_mode,
                        clause_required=clause_required,
                        clause_probe_failures=clause_probe_failures,
                    )
                    if upgraded is not None:
                        nodes, metadata = upgraded
            metadata = dict(metadata)
            # The re-ask record is system-owned trail, set from
            # this call's own outcome like rejected_approaches
            # below — never carried in from the payload: a call
            # in which the re-ask did not fire clears any value
            # a model-supplied metadata carried.
            if reask_record is not None:
                metadata[CONTRACT_REASK_METADATA_KEY] = reask_record
            else:
                metadata.pop(CONTRACT_REASK_METADATA_KEY, None)
            metadata["rejected_approaches"] = list(rejected_approaches)
            # Delta caller (slice 4): the accounting is system-owned
            # trail like rejected_approaches -- stamped from this
            # run's counts when any delta was requested, cleared
            # otherwise (a model-supplied value never survives).
            metadata.pop("delta_recovery", None)
            if delta_accounting is not None and delta_accounting.requested:
                metadata["delta_recovery"] = delta_accounting.as_dict()
            metadata.pop("suite_gate_completions", None)
            if (
                suite_gate_completion_counts["fired"]
                or suite_gate_completion_counts["not_fired"]
            ):
                metadata["suite_gate_completions"] = dict(
                    suite_gate_completion_counts
                )
            metadata.pop("unittest_module_completions", None)
            if (
                unittest_module_completion_counts["fired"]
                or unittest_module_completion_counts["not_fired"]
            ):
                metadata["unittest_module_completions"] = dict(
                    unittest_module_completion_counts
                )
            metadata.pop("replan_freeze", None)
            if replan_freeze is not None and (
                freeze_counts["clause_imposed"]
                or freeze_counts["command_imposed"]
                or freeze_counts["yielded"]
                or replan_freeze.clause_frozen
                or replan_freeze.commands
            ):
                # System-owned like the completion counters: the
                # freeze state this call ended with, plus how
                # often it was imposed / yielded in this call.
                metadata["replan_freeze"] = {
                    **replan_freeze.as_dict(),
                    "imposed": {
                        "clause": freeze_counts["clause_imposed"],
                        "command": freeze_counts["command_imposed"],
                    },
                }
            if two_pass_totals["calls"]:
                metadata["two_pass"] = dict(two_pass_totals)
            # Campaign build #4: the anchoring trail is system-owned
            # like rejected_approaches — stamped from this call's own
            # attempt history when any repair happened, cleared
            # otherwise (a value a model payload carried under the
            # key never survives, and a first-attempt acceptance
            # carries no anchoring record at all).
            metadata.pop(ATTEMPT_ANCHORING_METADATA_KEY, None)
            if attempt_history:
                metadata[ATTEMPT_ANCHORING_METADATA_KEY] = {
                    "attempts": attempt_history,
                    "do_not_regress": _attempt_anchoring_constraints(
                        attempt_history
                    ),
                }
            # Campaign build #9: the accepted attempt is part of
            # the same record as the rejected ones — the phase's
            # full attempt sequence is recoverable, not only its
            # failures.
            _record_planner_attempt(
                phase=attempt_phase,
                attempt=attempt_no,
                outcome="accepted",
                response_text=response_text,
                intent_corrections=metadata.get(
                    INTENT_CORRECTIONS_METADATA_KEY
                )
                or (),
                suite_relocations=metadata.get(
                    SUITE_RELOCATIONS_METADATA_KEY
                )
                or (),
                transport=attempt_transport or None,
                prompt_text=prompt if skeleton else None,
            )
            return nodes, metadata
        except LLMResponseError as exc:
            last_error = exc
            # Delta caller (slice 4): an applied delta whose merged
            # plan this rejection just judged is a revalidation
            # failure -- counted, never silently accepted.
            if delta_attempt_applied and delta_accounting is not None:
                delta_accounting.revalidation_failed += 1
            delta_attempt_applied = False
            # Steering keys off the rejection's structured codes
            # (A/B refactor) — never off substrings of its message.
            error_codes = {
                record.code
                for record in getattr(exc, "plan_errors", None) or []
            }
            # Campaign build #9: record the rejected attempt
            # before any budget decision, so an attempt that ends
            # the call (budget exhausted, stuck detection) is
            # persisted exactly like one that earns a repair.
            # Repair stagnation (2026-11-29): fingerprint this
            # failed attempt (normalized delta + failure
            # signature) before the record is written, so a
            # stalled attempt is recorded AS stalled. Empty plans
            # are exempt, like the stuck detector below: they
            # carry their own grounded escalation.
            stagnation_fp = None
            stagnation_count = 0
            stagnation_stalled = False
            if stagnation_tracker is not None and not isinstance(
                exc, EmptyPlanError
            ):
                stagnation_fp = repair_fingerprint(
                    response_text, error_codes, [str(exc)]
                )
                stagnation_count = stagnation_tracker.observe(
                    stagnation_fp
                )
                stagnation_stalled = stagnation_tracker.stalled(
                    stagnation_fp
                )
            _record_planner_attempt(
                phase=attempt_phase,
                attempt=attempt_no,
                outcome="stalled" if stagnation_stalled else "rejected",
                response_text=response_text,
                error_codes=error_codes,
                errors=[str(exc)],
                intent_corrections=getattr(
                    exc, "intent_corrections", None
                )
                or (),
                suite_relocations=getattr(
                    exc, "suite_relocations", None
                )
                or (),
                transport=attempt_transport or None,
                prompt_text=prompt if skeleton else None,
            )
            if stagnation_stalled and stagnation_fp is not None:
                stalled_error = StalledRepairError(
                    "Repair loop stalled: the same failure "
                    "signature repeated with a materially "
                    f"identical repair delta {stagnation_count} "
                    "times in this planning call (fingerprint "
                    f"{stagnation_fp.fingerprint[:16]}), so this "
                    "repair path stops early instead of spending "
                    "the remaining attempts. Outcome: stalled. "
                    f"Last rejection: {exc}",
                    fingerprint=stagnation_fp.fingerprint,
                    failure_signature=stagnation_fp.failure_signature,
                    stagnation_count=stagnation_count,
                )
                _attach_call_accounting(stalled_error)
                raise _attach_plan_errors(
                    stalled_error,
                    getattr(exc, "plan_errors", None) or [],
                ) from exc
            # Campaign build #4: record this attempt's plan-shape
            # facts BEFORE the budget decision, so the anchoring
            # block built below describes every attempt the model
            # has made in this call, including the one just rejected.
            attempt_history.append(
                _plan_attempt_facts(
                    response_text,
                    getattr(exc, "plan_errors", None) or [],
                    repo_root,
                    clauses,
                    clause_required,
                )
            )
            if replan_freeze is not None:
                # Monotone freeze learning (Slice C): learn from
                # the candidate validation actually judged (the
                # response text as it stands here -- post freeze
                # imposition and any formatter passes; for a delta
                # attempt, the merged plan the delta branch
                # re-serialized) and this rejection's records:
                # freeze the fields this attempt cleared; yield a
                # freeze whose imposed value this rejection names.
                # Learning reads delta merges too -- run 43's
                # clause-clearing attempt WAS a merged candidate --
                # but imposition (above) is whole-plan only: the
                # delta path already ratchets through its locked
                # nodes, and a freeze imposed over a merged plan
                # would fight the delta's own named repairs.
                _candidate_dicts = extract_plan_nodes(response_text)
                if _candidate_dicts:
                    freeze_counts["yielded"] += freeze_observe(
                        replan_freeze,
                        _candidate_dicts,
                        list(getattr(exc, "plan_errors", None) or []),
                        imposed_clause=_freeze_imposed_clause,
                        imposed_commands=_freeze_imposed_commands,
                    )
            for approach in _rejected_approaches(error_codes):
                if approach not in rejected_approaches:
                    rejected_approaches.append(approach)
            # Cycle 2 (steal #5): the first rejected output that
            # writes anything sets this call's scope baseline; later
            # would-be-accepted repairs are locked to it (above).
            if baseline_paths is None:
                found_paths, found_installs = _response_write_scope(
                    response_text
                )
                if found_paths:
                    baseline_paths = found_paths
                    baseline_installs = found_installs
            # Cycle 2 (steal #5): stuck detection — the identical
            # structured signature three times in a row stops the
            # loop and escalates to re-planning, instead of spending
            # the remaining attempts re-asking for a fix the model
            # is not producing. Empty plans are exempt: they carry
            # their own grounded escalation below.
            #
            # Campaign build #10: the signature carries payload
            # identity (see _rejection_signature). Arm #19's
            # re-plan died here on three 'command' rejections of
            # step_5 whose commands were materially different
            # attempts (a multi-line inline script, then two
            # semicolon one-liners): same code, different payload
            # is iteration, and the repair budget — not the stuck
            # detector — is what ends it.
            if not isinstance(exc, EmptyPlanError):
                _plan_errors = getattr(exc, "plan_errors", None) or []
                _raw_signature = _rejection_signature(
                    response_text,
                    _plan_errors,
                )
                if _plan_errors and not _raw_signature:
                    # BACKLOG #154: every record named a
                    # system-synthesized node absent from the raw
                    # response -- nothing the model authored is
                    # repeated, so the stuck detector does not
                    # count this attempt; the budget ends the call.
                    signature = None
                else:
                    signature = _raw_signature or frozenset(
                        {(type(exc).__name__, None, None)}
                    )
                if signature is not None:
                    if signature == last_signature:
                        signature_streak += 1
                    else:
                        last_signature = signature
                        signature_streak = 1
                    if signature_streak >= _STUCK_REPEAT_LIMIT:
                        _stuck = _stuck_repair_error(
                            exc, signature, signature_streak
                        )
                        _attach_call_accounting(_stuck)
                        raise _stuck from exc
                    # BACKLOG #160 (F4): period-2 oscillation —
                    # A/B/A/B across the call's counted signatures
                    # is the streak detector's blind spot (each
                    # alternation resets the streak), so the cycle
                    # is checked on the full history and broken
                    # with the same StuckRepairError escalation,
                    # carrying the merge instruction.
                    signature_history.append(signature)
                    oscillation = _signature_oscillation(
                        signature_history
                    )
                    if recovery_ledger is not None:
                        # Localized recovery (2026-12-18): the
                        # ledger's policy governs this round. A
                        # policy switch replaces the oscillation
                        # raise -- the switch IS the productive
                        # exit: the next repair prompt carries
                        # both constraints jointly and is told to
                        # change only the named nodes. A blocked
                        # decision stops the call rather than
                        # spending a repair on a closed route.
                        decision = recovery_ledger.observe(signature)
                        if decision.action == ACTION_BLOCKED:
                            if _run_budget is not None:
                                _run_budget.recovery_blocked = decision
                            raise _localized_recovery_blocked_error(
                                exc, decision, delta_accounting
                            ) from exc
                        # Sequential single-constraint repair
                        # (2026-12-18 slice 3): the codes this
                        # round would present jointly -- at a
                        # policy switch, the switch's joint set;
                        # otherwise this rejection's own codes --
                        # are folded into the sequential plan.
                        # 2+ codes in play: the next repair prompt
                        # presents the active code ALONE (the
                        # 0342cd9 batch's joint repairs satisfied
                        # (verify_command) and (clause_coverage)
                        # together 0 times). The ledger's decision
                        # is untouched; only the presentation
                        # changes, and a live sequential step
                        # replaces the joint-constraint block.
                        seq_codes = (
                            decision.joint_codes
                            if decision.action == ACTION_POLICY_SWITCH
                            else signature_codes(signature)
                        )
                        seq_active = (
                            sequential_plan.observe(seq_codes)
                            if sequential_plan is not None
                            else None
                        )
                        if seq_active is not None:
                            seq_block = sequential_constraint_block(
                                sequential_plan
                            )
                            recovery_block = ""
                            _active_records = [
                                record
                                for record in _plan_errors
                                if record.code == seq_active
                            ]
                            seq_rejection_text = (
                                "\n".join(
                                    record.message
                                    for record in _active_records
                                )
                                if _active_records
                                else None
                            )
                        else:
                            seq_block = ""
                            seq_rejection_text = None
                        if decision.action == ACTION_POLICY_SWITCH:
                            if seq_active is None:
                                recovery_block = joint_constraint_block(
                                    decision
                                )
                                if _run_budget is not None:
                                    _run_budget.recovery_block = (
                                        recovery_block
                                    )
                        elif oscillation is not None:
                            _osc = _oscillation_repair_error(
                                exc, oscillation[0], oscillation[1]
                            )
                            _attach_call_accounting(_osc)
                            raise _osc from exc
                    elif oscillation is not None:
                        _osc = _oscillation_repair_error(
                            exc, oscillation[0], oscillation[1]
                        )
                        _attach_call_accounting(_osc)
                        raise _osc from exc
            if isinstance(exc, EmptyPlanError):
                empty_streak += 1
                empty_count += 1
            else:
                empty_streak = 0
            if error_codes & _DEGENERATE_RESPONSE_CODES:
                degenerate_responses += 1
                # QUEUE #178 (slice 2): a REPETITIVE re-plan skeleton
                # reply is terminal on the FIRST occurrence in this
                # call. The compact retry the second-degenerate rule
                # below grants a plan_skeleton call succeeded 0 times
                # in the sampled re-plan records (a7ba05c runs 1-6,
                # 61a2f1e runs 7-8, Coder runs 1/2/4: every compact
                # retry degenerated again at 45k-102k chars), because
                # the repair prompt re-injects the full re-plan
                # prompt whose prose loop caused the degeneration.
                # Truncation and initial-plan behaviour are unchanged.
                replan_repetitive = (
                    attempt_phase == "replan_skeleton"
                    and "response_repetitive" in error_codes
                )
                if degenerate_responses >= 2 or replan_repetitive:
                    # Skeleton budget fix (2026-12-12): a degenerate
                    # reply (cut off at the window, or looped) has
                    # repeated in this call — the compact retry had
                    # its chance and the generation still burned the
                    # window (r2-02 at e231ec8 truncated at attempts
                    # 3 and 6, the second cut-off reply wasting
                    # 49,037 chars on a two-paragraph loop). Stop
                    # burning attempts: escalate with this rejection
                    # instead of building another repair prompt.
                    break
            if isinstance(exc, CheapRejectionError) and free_used < max_free_reprompts:
                free_used += 1
                spent_repair = False
            elif (
                attempt_phase == "replan_skeleton"
                and error_codes == {"response_truncated"}
                and truncation_free_used < 1
            ):
                # BACKLOG #124D: truncation is mechanical, not
                # semantic -- a truncated re-plan attempt does not
                # consume a repair attempt (one free retry per call).
                truncation_free_used += 1
                spent_repair = False
            elif repairs_used < max_repairs:
                repairs_used += 1
                spent_repair = True
            else:
                break
            skeleton_block = ""
            if empty_streak >= 1:
                skeleton = _grounded_skeleton(goal_text, repo_root, workspace)
                if skeleton:
                    skeleton_block = f"\n{skeleton}\n"
                    if empty_count >= 2:
                        # Retry #21: the model returned an empty plan twice
                        # in one call despite the skeleton being in the
                        # prompt after the first one — the same skeleton,
                        # shown unchanged, is easy to ignore. Name the
                        # count and the consequence (free re-prompts are
                        # capped, so the next empty spends a repair)
                        # instead of showing the same block again. The
                        # budget itself is NOT changed: a second empty
                        # still gets its free re-prompt.
                        forceful = (
                            f"\nYou have already returned an empty plan "
                            f"{empty_count} times in this planning call. Do "
                            "NOT return another empty plan — complete the "
                            "skeleton below with real code and return it as "
                            "your output.\n"
                        )
                        if free_used >= max_free_reprompts:
                            forceful += (
                                "Your free re-prompts are used up — another "
                                "empty plan will spend one of your remaining "
                                "repairs.\n"
                            )
                        skeleton_block = f"{forceful}{skeleton_block}"
            elif error_codes & _PLACEHOLDER_SKELETON_CODES:
                # Retry #21: after a placeholder rejection the model needs
                # the concrete shape again, not just the prohibition — the
                # skeleton is the fill-in-the-blanks with the actual branch
                # code and a runnable test, so the repair round has
                # something real to complete instead of another TODO to
                # copy. The lead-in names the placeholder rejection, so
                # the model is never told its reply was empty when it was
                # a stub. The code set is exactly the two cases the old
                # message-phrase test selected (the placeholder delta and
                # the comment-only scaffold — not the placeholder stub).
                skeleton = _grounded_skeleton(
                    goal_text, repo_root, workspace, after="placeholder"
                )
                if skeleton:
                    skeleton_block = f"\n{skeleton}\n"
            forbidden_block = _forbidden_block(
                rejected_approaches,
                goal_text,
                repo_root,
                repairs_used,
                max_repairs,
                spent_repair,
            )
            steering_block = _shape_steering_block(response_text, error_codes)
            length_block = _field_length_steering_block(error_codes)
            extension_block = _extension_steering_block(
                response_text, error_codes, repo_root
            )
            materialization_block = _materialization_steering_block(
                response_text, error_codes, repo_root
            )
            grounding_block = _scoped_edit_grounding_block(
                response_text, str(exc), error_codes, repo_root
            )
            path_redirect_block = _path_redirect_block(
                getattr(exc, "path_redirects", None) or ()
            )
            # Campaign build #11: the skeleton target-facts block
            # — deterministic existence facts for the rejected
            # skeleton's write targets (exists on disk / created
            # earlier in this plan / absent), the legal intents
            # for each, and the corrections this attempt already
            # received. Skeleton phases only; a non-skeleton
            # repair brief is byte-unchanged.
            existence_block = (
                _skeleton_target_facts_block(
                    response_text,
                    repo_root,
                    getattr(exc, "intent_corrections", None) or (),
                )
                if is_skeleton_phase
                else ""
            )
            # Campaign build #4: the anchoring block — prior
            # attempts' measured facts + DO-NOT-REGRESS constraints.
            # Empty until a second attempt exists.
            anchoring_block = _attempt_anchoring_block(attempt_history)
            # Cycle 2 (steal #5 re-grounding): the repair prompt
            # re-injects the original task verbatim, directly over
            # the rejection — the full original prompt rides along
            # above, but a repair that is drifting (a new stack, a
            # new file set) needs the unchanged goal stated where
            # the failure is named, not only at the top of the call.
            task_block = (
                f"THE TASK IS UNCHANGED: {goal_text}\n" if goal_text else ""
            )
            contract_block = (
                _render_contract_block(pinned_contract, pinned=True) + "\n"
                if pinned_contract
                else ""
            )
            # Campaign build #28: the clause declaration contract
            # is re-stated with the repair, on the pinned-contract
            # block's precedent — the frozen ids verbatim, the
            # per-node object-mapping rule, and (build #27) the
            # probe-gated requirements. Arm #36: attempt 2 held
            # every property and its rejection named only five
            # clause-id deltas; attempt 3 answered by losing the
            # mapping shape entirely, because at the point of
            # repair only the last errors were restated, never the
            # contract they are deltas against. Clauses-free calls
            # render byte-identically to before.
            clauses_block = ""
            if clauses:
                if clause_mode == "delta":
                    clauses_block = (
                        format_replan_clauses_block(
                            clauses,
                            clause_required,
                            clause_probe_failures,
                            verify_only_ids=clause_verify_only,
                        )
                        + "\n"
                    )
                else:
                    clauses_block = format_clauses_block(clauses) + "\n"
            # Campaign build #31: after a TRUNCATION rejection
            # the retry prompt is rebuilt compact — the growth
            # blocks are emptied (they spend the context room
            # whose exhaustion caused the failure) and the
            # previous-output lines tell the truth about a cut-off
            # reply instead of describing it as invalid JSON or as
            # dropped fields. Any other rejection leaves every
            # block exactly as computed above.
            if error_codes & _DEGENERATE_RESPONSE_CODES:
                # (Skeleton budget fix: the same compact rebuild
                # serves a REPETITIVE rejection — the other
                # degenerate family — with its own steering block
                # naming the loop.)
                truncation_count += 1
                if "response_repetitive" in error_codes:
                    truncation_block = _repetition_steering_block(
                        response_text
                    )
                else:
                    truncation_block = _truncation_steering_block(
                        response_text, truncation_count
                    )
                forbidden_block = ""
                steering_block = ""
                length_block = ""
                extension_block = ""
                materialization_block = ""
                grounding_block = ""
                existence_block = ""
                anchoring_block = ""
                recovery_block = ""
                seq_block = ""
                skeleton_block = ""
                contract_block = ""
                clauses_block = ""
                if "response_repetitive" in error_codes:
                    previous_output_line = (
                        "Previous output: a response that "
                        "degenerated into repetition — see the "
                        "rejection above.\n"
                    )
                else:
                    previous_output_line = (
                        "Previous output: a JSON document cut off "
                        "before completion — see the rejection above.\n"
                    )
                dropped_fields_line = ""
            else:
                truncation_block = ""
                previous_output_line = (
                    "Previous output: "
                    f"{_describe_failed_output(response_text)}\n"
                )
                dropped_fields_line = _dropped_fields_note(
                    prev_response_text, response_text
                )
            # Sequential presentation (slice 3): while a
            # sequential step is live, the rejection reason shown
            # is filtered to the active code's records and the
            # closing instruction scopes the repair to that one
            # constraint. No live step -- and always, flag off --
            # both keep exactly the pre-slice values.
            presented_rejection = (
                seq_rejection_text
                if seq_block and seq_rejection_text is not None
                else exc
            )
            fix_scope_clause = (
                f"fixes ONLY the {sequential_plan.active} rejection "
                "presented above -- the deferred rejections are not "
                "yours to fix in this repair. Every node "
                if seq_block and sequential_plan is not None
                else "fixes ALL of the rejection reasons listed "
                "above. Every node "
            )
            prompt = (
                f"{user_prompt}\n\n"
                "Your previous output was REJECTED. Do not repeat it.\n"
                f"{task_block}"
                f"{contract_block}"
                f"{clauses_block}"
                f"Rejection reason: {presented_rejection}\n"
                f"{previous_output_line}"
                f"{dropped_fields_line}"
                f"{truncation_block}"
                f"{length_block}"
                f"{forbidden_block}"
                f"{steering_block}"
                f"{extension_block}"
                f"{materialization_block}"
                f"{grounding_block}"
                f"{path_redirect_block}"
                f"{existence_block}"
                f"{anchoring_block}"
                f"{recovery_block}"
                f"{seq_block}"
                f"\nNODE SHAPE — {_NODE_SHAPE_EXAMPLE}\n"
                f"{skeleton_block}\n"
                "Return ONLY a corrected JSON object with a \"nodes\" array that "
                f"{fix_scope_clause}"
                "must match the NODE SHAPE above — do not drop a field from it "
                "and do not invent a field outside it.\n"
                "JSON Output:"
            )
            # Delta caller (slice 4): behind the localized-recovery
            # flag, a repair whose rejected candidate's nodes can
            # be recovered from the raw envelope and whose rejection
            # names at least one of them becomes a DELTA repair
            # instead of a whole-plan re-emission: the prompt
            # presents the locked prefix + the exact validator
            # payload, and the next response is read as a minimal
            # delta (see the transform at the top of the loop).
            # The rejected candidate's validated-as-standing nodes
            # are available to lock ONLY here, as raw dicts in
            # response_text -- parse raised, so no PlanNodes exist.
            # When a sequential step is live, the payload is
            # filtered to the active code's records and the
            # sequential block rides along: the delta consults the
            # one sequential plan for this call and never resets
            # its deferred queue. Ineligible rejections (no
            # recoverable nodes, no named node, degenerate replies)
            # keep the whole-plan prompt above, byte-identical.
            if (
                recovery_ledger is not None
                and not isinstance(exc, EmptyPlanError)
                and not (error_codes & _DEGENERATE_RESPONSE_CODES)
                # A refused delta's own reply is not a candidate:
                # its nodes may carry the very locked mutation
                # that was refused. The next repair is a whole-plan
                # prompt against the original rejection instead.
                and "delta_locked_mutation" not in error_codes
            ):
                _candidate = extract_plan_nodes(response_text)
                # Attribution fix (2026-12-18): failing ids are
                # computed by delta_failing_node_ids, not by the
                # historical node_id-only list comp -- that comp
                # is why the delta caller never fired at f9ec625
                # (verify_command records carried node_id=None and
                # clause_coverage records name no node at all, so
                # _failing_ids was [] for all 19 replan attempts in
                # the pricing batch). The helper attributes
                # validator-named nodes and applies the named
                # CLAUSE_COVERAGE_FRONTIER_RULE to plan-level
                # clause_coverage records. This block runs only
                # when recovery_ledger exists (flag on), so flag-off
                # behaviour is unchanged.
                _failing_ids = delta_failing_node_ids(
                    _plan_errors,
                    _candidate,
                    active_code=(
                        sequential_plan.active
                        if seq_block and sequential_plan is not None
                        else None
                    ),
                )
                if _candidate and _failing_ids and any(
                    str(node.get("id")) in _failing_ids
                    for node in _candidate
                ):
                    if seq_block and sequential_plan is not None:
                        _payload_records = [
                            record_dict
                            for record_dict in _rejection_error_dicts(exc)
                            if record_dict["code"] == sequential_plan.active
                        ] or _rejection_error_dicts(exc)
                    else:
                        _payload_records = _rejection_error_dicts(exc)
                    prompt = delta_repair_prompt(
                        user_prompt=user_prompt,
                        nodes=_candidate,
                        failing_node_ids=_failing_ids,
                        validator_records=_payload_records,
                        node_shape_example=_NODE_SHAPE_EXAMPLE,
                        recovery_block=recovery_block,
                        sequential_block=seq_block,
                        sequential_active=(
                            sequential_plan.active if seq_block else None
                        ),
                    )
                    delta_pending = (
                        _candidate, _failing_ids, _plan_errors
                    )
                    if delta_accounting is not None:
                        delta_accounting.requested += 1
            prev_response_text = response_text
    assert last_error is not None
    if isinstance(last_error, EmptyPlanError):
        # Retry #16: the re-planner returned empty plans five times in a
        # row, and the escalation said only "must include at least one
        # plan node" — no grounded guidance for the next attempt or the
        # operator. Name the grounded move in the escalation itself.
        grounded = _grounded_move_for_goal(goal_text, repo_root)
        if grounded:
            escalation = EmptyPlanError(
                f"{last_error}{grounded} The model returned empty plans "
                "repeatedly instead of a plan DAG — produce the grounded "
                "plan above, do not return another empty plan."
            )
            _attach_plan_errors(
                escalation, getattr(last_error, "plan_errors", None) or []
            )
            _attach_call_accounting(escalation)
            raise escalation from last_error
    _attach_call_accounting(last_error)
    raise last_error
