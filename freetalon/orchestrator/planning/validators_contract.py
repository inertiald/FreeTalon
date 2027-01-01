"""Split-plan skeleton facts, _collect_plan_error_records (H4-B), gated authorship, and unittest delta completion."""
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

from .validators_paths import (
    _ECHO_BODY_PATTERN,
)
from .validators_quality import (
    _CLAUSES_UNSUPPLIED,
    _CONTRACT_UNSUPPLIED,
)


SKELETON_CONTENT_INTENTS = ("create", "edit", "whole_file")


PLAN_EMISSION_METADATA_KEY = "plan_emission"


INTENT_CORRECTIONS_METADATA_KEY = "intent_corrections"


IDENTITY_EDIT_DECLARATIONS_METADATA_KEY = "identity_edit_declarations"


IMPACT_CHECK_SYNTHESIS_METADATA_KEY = "impact_check_synthesis"


CLAUSE_ID_NORMALIZATIONS_METADATA_KEY = "clause_id_normalizations"


TEST_SUSPECT_REPAIR_NOTES_METADATA_KEY = "test_suspect_repair_notes"


DECLARATION_SELF_REPAIRS_METADATA_KEY = "declaration_self_repairs"


SUITE_RELOCATIONS_METADATA_KEY = "suite_relocations"


SUITE_RELOCATED_INPUT_KEY = "_suite_relocated"


PATH_REDIRECTS_METADATA_KEY = "path_redirects"


_SKELETON_CONTENT_CODES = frozenset(
    {
        "scaffold_overwrite",
        "scaffold_parse",
        "elision",
        "placeholder_value",
        "placeholder_scaffold",
        "stub_only_module",
        "code_append",
        "static_standin",
        "heredoc_parse",
    }
)


_CONTENT_FILL_CODES = frozenset(
    _SKELETON_CONTENT_CODES
    | {
        "duplicate_code",
        "criteria",
        "unknown_claw",
        "command",
        "prose_command",
        "field_too_long",
        "repetition_loop",
        "placeholder_bash",
        "sed_noop",
        "sed_ban",
        "missing_target",
    }
)


def _skeleton_intent_basic_records(
    nodes: list[PlanNode],
) -> list[PlanError]:
    """A content-less write node must declare a valid content intent.

    The basic shape rule (fires on every skeleton, like a schema
    error): a scaffold/file_writer node carrying neither "content"
    nor an edit form must carry inputs["content_intent"] naming
    one of SKELETON_CONTENT_INTENTS. Pre-filled nodes (content or
    edits present after materialization) need no intent.
    """
    records: list[PlanError] = []
    for node in nodes:
        if (node.assigned_claw or "") not in ("scaffold", "file_writer"):
            continue
        inputs = node.inputs or {}
        if isinstance(inputs.get("content"), str):
            continue
        intent = inputs.get("content_intent")
        if intent not in SKELETON_CONTENT_INTENTS:
            records.append(
                PlanError(
                    code="skeleton_intent",
                    message=(
                        f"Planner node '{node.id}' is a skeleton write "
                        "node with no content: its inputs must declare "
                        '"content_intent" as one of "create" (a new '
                        'file, filled with full content), "edit" (an '
                        "existing file, filled with scoped/anchored "
                        'edits), or "whole_file" (an existing file, '
                        "filled with a justified whole-file rewrite) "
                        f"— got {intent!r}. The skeleton carries no "
                        "file contents; each write node's payload is "
                        "emitted separately after the skeleton is "
                        "accepted."
                    ),
                    node_id=node.id,
                )
            )
    return records


@dataclass(frozen=True)
class _SkeletonTargetFact:
    """One skeleton write target's existence facts (build #11)."""

    node: Any  # a PlanNode, or a lenient view of one (repair briefs)
    target: str  # the target exactly as the node declares it
    resolved: str  # the resolved on-disk path, as a string
    on_disk: bool  # the target exists in the tree now
    plan_prior: bool  # an earlier node of this same plan writes it

    @property
    def prior(self) -> bool:
        """The validator's existence verdict: on disk, or in-plan."""
        return self.on_disk or self.plan_prior


def _skeleton_write_target_facts(
    nodes: list[PlanNode],
    repo_root: str | Path | None,
    index: Any | None = None,
    modules: Any | None = None,
) -> list[_SkeletonTargetFact]:
    """Existence facts for every judged skeleton write target.

    The one existence computation for skeleton intents (campaign
    build #11): a target is judged only when it resolves inside
    the repo root (the validator's own scope); it exists when it
    is on disk (read through the parse's module-source cache when
    one is given, so each module file is still read at most once
    per parse) or when an earlier node of this same plan writes
    it. Every judged target registers for the nodes after it —
    pre-filled nodes included — exactly as the validator's
    `existing` set always accumulated them.
    """
    root = index.root if index is not None else resolve_repo_root(repo_root)
    root_resolved = Path(root).resolve()
    existing: set[str] = set()
    facts: list[_SkeletonTargetFact] = []
    for node in nodes:
        target = _node_write_target(node)
        if target is None:
            continue
        resolved_path = _resolve_plan_target(target, root).resolve()
        if not resolved_path.is_relative_to(root_resolved):
            continue
        resolved = str(resolved_path)
        if modules is not None:
            on_disk = modules.source(resolved_path) is not None
        else:
            on_disk = resolved_path.is_file()
        plan_prior = resolved in existing
        existing.add(resolved)
        facts.append(
            _SkeletonTargetFact(
                node=node,
                target=target,
                resolved=resolved,
                on_disk=on_disk,
                plan_prior=plan_prior,
            )
        )
    return facts


def _correct_skeleton_intents(
    nodes: list[PlanNode],
    repo_root: str | Path | None,
    index: Any | None = None,
    modules: Any | None = None,
) -> list[dict[str, Any]]:
    """Correct skeleton content intents that contradict the tree.

    The build #11 correction (see the section above for the rule
    and its deliberate exclusions). Mutates the corrected nodes'
    inputs in place — the fill phase reads the intent from the
    node, so the corrected intent is the one the payload is
    requested under — and returns one record per correction:
    {node, target, from, to, reason}. Pre-filled nodes are exempt,
    exactly as in the validator: their form is the model's own
    payload, judged by the ordinary rules.
    """
    corrections: list[dict[str, Any]] = []
    for fact in _skeleton_write_target_facts(
        nodes, repo_root, index, modules
    ):
        node = fact.node
        inputs = node.inputs or {}
        if not isinstance(inputs, dict):
            continue
        if isinstance(inputs.get("content"), str):
            continue
        intent = inputs.get("content_intent")
        corrected: str | None = None
        reason = ""
        if intent == "create" and fact.on_disk:
            corrected = "edit"
            reason = "the target already exists on disk"
        elif intent in ("edit", "whole_file") and not fact.prior:
            corrected = "create"
            reason = (
                "the target does not exist on disk and no earlier "
                "node of this plan creates it"
            )
        if corrected is None:
            continue
        inputs["content_intent"] = corrected
        corrections.append(
            {
                "node": node.id,
                "target": fact.target,
                "from": intent,
                "to": corrected,
                "reason": reason,
            }
        )
    return corrections


def _impact_companion_exists(
    nodes: list[PlanNode], node: PlanNode, resolved: str, root: Path
) -> bool:
    """The override rules' companion condition, verbatim.

    Another node that depends on the write node and carries
    inputs["impact_check_for"] resolving to the same target —
    the exact test _skeleton_intent_errors and the modify-path
    rule both apply, shared so synthesis supplies precisely what
    they demand and never duplicates what the model supplied.
    """
    for other in nodes:
        if other is node:
            continue
        if node.id not in (other.depends_on or []):
            continue
        named = (other.inputs or {}).get("impact_check_for")
        if not isinstance(named, str) or not named:
            continue
        if str(_resolve_plan_target(named, root).resolve()) == resolved:
            return True
    return False


def _derived_impact_command(
    target: str,
    nodes: list[PlanNode],
    repo_root: str | Path | None,
) -> str | None:
    """The deterministic impact check for a whole-file rewrite.

    The module's own test module when the plan writes it or the
    disk holds it (tests/test_<stem>.py, or the repo's flattened
    tests/test_<package>_<stem>.py; for a package __init__,
    tests/test_<package>.py) — the shape the model's own
    companions take (build #9) — else an import of the rewritten
    module (a package __init__ imports as its package). None for
    non-Python targets: no check is derivable, so no synthesis —
    the rejection stands and the model must author the pair.
    """
    if not target.endswith(".py"):
        return None
    root = resolve_repo_root(repo_root)
    target_path = Path(target)
    if target_path.name == "__init__.py":
        test_candidates = [f"tests/test_{target_path.parent.name}.py"]
        module = ".".join(target_path.parent.parts)
    else:
        test_candidates = [f"tests/test_{target_path.stem}.py"]
        if target_path.parent.name not in ("", "tests"):
            # The repo's flattened convention: test_pairing_server.py
            # for freetalon/pairing/server.py.
            test_candidates.append(
                f"tests/test_{target_path.parent.name}_"
                f"{target_path.stem}.py"
            )
        module = ".".join(target_path.with_suffix("").parts)
    plan_written = {
        str(_resolve_plan_target(written, root).resolve())
        for written in (_node_write_target(item) for item in nodes)
        if written
    }
    for test_rel in test_candidates:
        if (root / test_rel).is_file() or str(
            (root / test_rel).resolve()
        ) in plan_written:
            return f"./.venv/bin/python {test_rel}"
    if module:
        return f'./.venv/bin/python -c "import {module}"'
    return None


def _synthesize_impact_checks(
    nodes: list[PlanNode],
    repo_root: str | Path | None,
    *,
    skeleton: bool,
    index: Any | None = None,
    modules: Any | None = None,
) -> list[dict[str, Any]]:
    """Append the impact-check companion a justified whole-file
    override is missing (campaign build #26).

    Arm #34's fatal rejection was never a knowledge gap: the
    skeleton stated a proper overwrite_justification for the
    pairing package's __init__.py on attempt after attempt, and
    the rule is stated at emission time — the model simply never
    landed the companion node, and the repair loop oscillated
    between that rejection and a suite_placement rejection until
    the budget exhausted. The companion is a mechanical form the
    rule itself fully determines (a bash node depending on the
    rewrite, naming its target, running the touched module's
    tests or importing it), so parse supplies it deterministically
    — the build #11 correction seam's philosophy, one step further:
    build #11 would not fabricate a JUSTIFICATION (the model's
    claim to make), and neither does this; it synthesizes only
    the companion, and only when the justification is present.

    Eligibility mirrors the two rules that demand the pair
    (_skeleton_intent_errors for content-less skeleton nodes,
    the modify-path rule for content-carrying ones), including
    their exemptions: the target must exist (on disk or written
    by an earlier node of this plan — a missing target is create
    domain), the justification must be non-empty, no companion
    may already satisfy the pair, a materialized anchored/scoped
    edit needs no override, and a content payload byte-identical
    to the target's current text is a verified no-change, not a
    rewrite. The synthesized node is appended before error
    collection, so every ordinary validator judges it like any
    other node. Returns one record per synthesis:
    {node, for_node, target, command}.
    """
    root = index.root if index is not None else resolve_repo_root(repo_root)
    records: list[dict[str, Any]] = []
    existing_ids = {node.id for node in nodes}
    plan_declares_clauses = any(
        isinstance((node.inputs or {}).get("clauses"), (dict, list))
        for node in nodes
    )
    written: dict[str, str] = {}
    additions: list[PlanNode] = []
    for fact in _skeleton_write_target_facts(
        nodes, repo_root, index, modules
    ):
        node = fact.node
        inputs = node.inputs or {}
        if not isinstance(inputs, dict):
            continue
        content = inputs.get("content")
        current_text: str | None = None
        if isinstance(content, str):
            current_text = written.get(fact.resolved)
            if current_text is None:
                resolved_path = Path(fact.resolved)
                if modules is not None:
                    current_text = modules.source(resolved_path)
                else:
                    try:
                        current_text = resolved_path.read_text(
                            encoding="utf-8"
                        )
                    except OSError:
                        current_text = None
            written[fact.resolved] = content
        if not fact.prior:
            continue
        justification = inputs.get("overwrite_justification")
        if not (
            isinstance(justification, str) and justification.strip()
        ):
            continue
        if isinstance(content, str):
            if inputs.get("_materialized_from") in (
                "anchored_edit",
                "scoped_edits",
            ):
                continue
            if current_text is not None and content == current_text:
                continue
        elif skeleton:
            if inputs.get("content_intent") != "whole_file":
                continue
        else:
            continue
        if _impact_companion_exists(
            nodes + additions, node, fact.resolved, root
        ):
            continue
        command = _derived_impact_command(
            fact.target, nodes + additions, repo_root
        )
        if command is None:
            continue
        companion_id = f"{node.id}__impact_check"
        suffix = 2
        while companion_id in existing_ids:
            companion_id = f"{node.id}__impact_check_{suffix}"
            suffix += 1
        existing_ids.add(companion_id)
        depends_on = [node.id]
        _cmd_parts = command.split(" ")
        if len(_cmd_parts) >= 2 and _cmd_parts[1].startswith("tests/"):
            # The build #9 model-authored shape: when the derived
            # command runs a test module another node of this plan
            # writes, the companion depends on that node too.
            test_target = _cmd_parts[1]
            test_resolved = str((root / test_target).resolve())
            for other in nodes:
                if other is node:
                    continue
                other_target = _node_write_target(other)
                if not other_target:
                    continue
                if (
                    str(
                        _resolve_plan_target(other_target, root).resolve()
                    )
                    == test_resolved
                    and other.id not in depends_on
                ):
                    depends_on.append(other.id)
        companion_inputs: dict[str, Any] = {
            "command": command,
            "impact_check_for": fact.target,
        }
        if plan_declares_clauses:
            companion_inputs["clauses"] = {
                "implements": [],
                "verifies": [],
            }
        additions.append(
            PlanNode(
                id=companion_id,
                objective=(
                    "Impact check for the whole-file rewrite of "
                    f"{fact.target}"
                ),
                depends_on=depends_on,
                assigned_claw="bash",
                inputs=companion_inputs,
                criteria=[{"type": "exit_code", "equals": 0}],
            )
        )
        records.append(
            {
                "node": companion_id,
                "for_node": node.id,
                "target": fact.target,
                "command": command,
            }
        )
    nodes.extend(additions)
    return records


def _skeleton_target_facts_block(
    response_text: str,
    repo_root: str | Path | None,
    corrections: Collection[dict[str, Any]] = (),
) -> str:
    """The SKELETON TARGET FACTS block for a skeleton repair brief.

    Deterministic existence facts for the rejected skeleton's
    write targets (campaign build #11): for each target — whether
    it exists on disk (with the existing-file inventory's
    definition count when the inventory has it), whether an
    earlier node of this same skeleton creates it, or that it
    exists nowhere yet; the content intents that are legal for
    it; the intent the attempt declared; and the correction the
    system already applied to that declaration, when it applied
    one. Read leniently from the raw output (the
    _plan_attempt_facts pattern — the output may be too malformed
    for PlanNode validation) and fail-soft: any extraction
    failure returns "", because a facts failure must never mask
    the rejection it describes. "" when the output names no
    in-tree write target.
    """
    try:
        payload = parse_json_object(sanitize_llm_output(response_text))
    except Exception:
        return ""
    nodes_raw = payload.get("nodes") if isinstance(payload, dict) else None
    if not isinstance(nodes_raw, list):
        return ""
    try:
        root = resolve_repo_root(repo_root)
        root_resolved = Path(root).resolve()
        views = [
            view
            for view in (
                _lenient_node_view(raw, position)
                for position, raw in enumerate(nodes_raw, start=1)
            )
            if view is not None
        ]
        facts = _skeleton_write_target_facts(views, root)
        if not facts:
            return ""
        focus_dirs: set[str] = set()
        for fact in facts:
            try:
                parent = (
                    Path(fact.resolved)
                    .relative_to(root_resolved)
                    .parent.as_posix()
                )
            except ValueError:
                continue
            if parent not in ("", "."):
                focus_dirs.add(parent)
        inventory = dict(existing_file_inventory(root, sorted(focus_dirs)))
        corrected_by_target = {
            entry.get("target"): entry
            for entry in corrections
            if isinstance(entry, dict)
        }
        whole_file_pair = (
            '"whole_file" with a non-empty overwrite_justification '
            "AND an impact-check node"
        )
        lines = [
            "SKELETON TARGET FACTS (system — measured from the "
            "tree on disk and this skeleton's own node order, "
            "not from memory):"
        ]
        for fact in facts:
            inputs = fact.node.inputs or {}
            declared = inputs.get("content_intent")
            try:
                rel = Path(fact.resolved).relative_to(root_resolved).as_posix()
            except ValueError:
                rel = fact.target
            count = inventory.get(rel)
            count_text = (
                f" ({count} definitions)" if count is not None else ""
            )
            if fact.on_disk:
                state = f"EXISTS on disk{count_text}"
                legal = f'"edit", or {whole_file_pair}'
            elif fact.plan_prior:
                state = (
                    "does not exist on disk, but an earlier node "
                    "of this skeleton writes it, so it exists by "
                    "the time it is filled"
                )
                legal = f'"edit", or {whole_file_pair}'
            else:
                state = "does not exist yet"
                legal = '"create"'
            line = (
                f"- {fact.target}: {state}. Legal content "
                f"intents: {legal}."
            )
            if isinstance(inputs.get("content"), str):
                line += (
                    " This node carries its content already, so "
                    "no content intent applies to it."
                )
            elif declared is not None:
                line += f' Declared: "{declared}".'
                correction = corrected_by_target.get(fact.target)
                if (
                    correction is not None
                    and correction.get("from") == declared
                ):
                    line += (
                        " The system corrected that declaration "
                        f'to "{correction.get("to")}" for this '
                        "attempt's validation."
                    )
            lines.append(line)
        lines.append(
            "Declare every write node's content intent from "
            "these facts: whether a file exists is a measured "
            "fact, not a choice — an intent that contradicts it "
            "is corrected mechanically where the correction is "
            "unambiguous, and rejected where it is not (a "
            "whole-file rewrite of an existing file still needs "
            "YOUR overwrite_justification and impact-check node)."
        )
        return "\n" + "\n".join(lines) + "\n"
    except Exception:
        return ""


def _skeleton_intent_errors(
    nodes: list[PlanNode],
    repo_root: str | Path | None,
    index: Any | None = None,
    modules: Any | None = None,
) -> list[str]:
    """Judge skeleton content intents against the tree (gated rule).

    The skeleton-phase analogue of _modify_path_errors, in its
    gated slot: existence is judged exactly as there (on disk, or
    written by an earlier node of this same plan; only in-tree
    targets are judged). "create" against an existing file and
    "edit" against a missing file are contradictions the fill
    phase could only fail on; "whole_file" against an existing
    file must carry the modify rule's gated override (a non-empty
    overwrite_justification AND a companion impact-check node);
    "whole_file" against a missing file is a create mislabeled.
    Pre-filled nodes are exempt — their form was judged by the
    ordinary rules.

    Campaign build #11: existence comes from
    _skeleton_write_target_facts, the one computation the intent
    correction and the repair brief's target facts also read —
    and parse has already corrected the mechanically correctable
    contradictions before this runs, so what remains here is
    exactly the non-correctable residue (the unjustified
    whole-file rewrite, the plan-internal contradiction).
    """
    root = index.root if index is not None else resolve_repo_root(repo_root)
    errors: list[str] = []
    for fact in _skeleton_write_target_facts(
        nodes, repo_root, index, modules
    ):
        node = fact.node
        target = fact.target
        resolved = fact.resolved
        inputs = node.inputs or {}
        prior = fact.prior
        if isinstance(inputs.get("content"), str):
            continue
        intent = inputs.get("content_intent")
        if intent == "create" and prior:
            errors.append(
                f"Planner node '{node.id}' declares content_intent "
                f'"create" for {target!r}, which already exists — a '
                "create fills the node with a NEW file's full "
                "content and would replace the existing file whole. "
                'Use "edit" (scoped/anchored edits against the '
                'current file) or "whole_file" with the '
                "overwrite justification + impact-check pair."
            )
        elif intent == "edit" and not prior:
            errors.append(
                f"Planner node '{node.id}' declares content_intent "
                f'"edit" for {target!r}, which does not exist — '
                "there is no current file for the fill phase to "
                'edit. Use "create" so the node is filled with the '
                "new file's full content."
            )
        elif intent == "whole_file":
            if not prior:
                errors.append(
                    f"Planner node '{node.id}' declares content_intent "
                    f'"whole_file" for {target!r}, which does not '
                    'exist — a whole-file rewrite replaces an '
                    'existing file; use "create" for a new file.'
                )
            else:
                justification = inputs.get("overwrite_justification")
                has_justification = isinstance(
                    justification, str
                ) and bool(justification.strip())
                has_impact_check = False
                for other in nodes:
                    if other is node:
                        continue
                    if node.id not in (other.depends_on or []):
                        continue
                    named = (other.inputs or {}).get("impact_check_for")
                    if not isinstance(named, str) or not named:
                        continue
                    if (
                        str(_resolve_plan_target(named, root).resolve())
                        == resolved
                    ):
                        has_impact_check = True
                        break
                if not (has_justification and has_impact_check):
                    missing: list[str] = []
                    if not has_justification:
                        missing.append(
                            'a non-empty "overwrite_justification" '
                            "explaining why the change cannot be "
                            "expressed as edits"
                        )
                    if not has_impact_check:
                        missing.append(
                            "an impact-check node that depends on "
                            "this node and carries inputs "
                            '{"impact_check_for": "'
                            + target
                            + '"}'
                        )
                    errors.append(
                        f"Planner node '{node.id}' declares "
                        f'content_intent "whole_file" for {target!r} '
                        "without the whole-file override: the node "
                        "must also carry " + " AND ".join(missing) + "."
                    )
    return errors


def _collect_plan_errors(
    nodes: list[PlanNode],
    repo_root: str | Path | None = None,
    goal_text: str | None = None,
    workspace: str | None = None,
    index: Any | None = None,
) -> tuple[list[str], bool]:
    """String view of _collect_plan_error_records (kept for callers
    that compose message lists); the records carry the error codes."""
    records, cheap = _collect_plan_error_records(
        nodes, repo_root, goal_text, workspace, index=index
    )
    return [record.message for record in records], cheap


def _stdlib_shadowing_create_errors(
    nodes: list[PlanNode],
    repo_root: str | Path | None = None,
    index: Any | None = None,
    goal_text: str | None = None,
) -> list[str]:
    """Reject scaffold creates whose top-level segment shadows stdlib.

    QUEUE W W3-S4 (2026-12-29, from the W3 invented-files diagnosis):
    create targets' names were judged nowhere before acceptance, so
    both h3-p1 draws' accepted plans wrote a top-level
    ``unittest/__main__.py`` / ``unittest/__init__.py`` -- a
    worktree-root ``unittest`` package that shadows the stdlib module
    every verifier command (``python -m unittest ...``) depends on.
    No validator named it.

    A scaffold/file_writer create is rejected when ALL of these hold:
    its repo-relative target's top-level segment (the first path
    component, or the file stem for a top-level ``<name>.py``) is a
    stdlib module name (``sys.stdlib_module_names`` -- the same
    runtime list tool_loop._module_exists consults, not a hand-typed
    list); that top-level segment does not already exist at the repo
    root (an existing project package/dir is not a NEW shadowing
    package); and the goal text does not name the target path (a goal
    or contract that names the path makes the create grounded, per
    the diagnosis). Creates nested under a non-shadowing top level
    (``freetalon/unittest/...``, ``tests/...``) are not judged: only
    the top-level segment can shadow an import from the repo root.
    Bash writes are out of scope -- this judges scaffold creates,
    the shape the diagnosis measured.
    """
    root = index.root if index is not None else resolve_repo_root(repo_root)
    errors: list[str] = []
    for node in nodes:
        if (node.assigned_claw or "") not in ("scaffold", "file_writer"):
            continue
        for target in sorted(_node_written_paths(node)):
            candidate = Path(target)
            if candidate.is_absolute():
                try:
                    rel = candidate.relative_to(root).as_posix()
                except ValueError:
                    continue
            else:
                rel = candidate.as_posix()
                if rel.startswith("./"):
                    rel = rel[2:]
            parts = [part for part in rel.split("/") if part not in ("", ".")]
            if not parts or ".." in parts:
                continue
            top = parts[0]
            if len(parts) == 1:
                if not top.endswith(".py"):
                    continue
                top = top[: -len(".py")]
            if top not in sys.stdlib_module_names:
                continue
            if (root / parts[0]).exists():
                continue
            if goal_text and rel in goal_text:
                continue
            errors.append(
                f"Planner node '{node.id}' creates {target!r}, whose "
                f"top-level segment {top!r} shadows the Python standard "
                f"library module of the same name: a new top-level "
                f"{parts[0]!r} package/file at the repo root takes "
                f"precedence over the stdlib {top!r} for every import "
                f"run from the repo root, including the verifier "
                f"commands this plan depends on. Rename the top-level "
                f"segment or place the file under an existing project "
                f"package (for example 'freetalon/...') or under "
                f"'tests/' instead."
            )
    return errors


_GOAL_FORBIDDEN_EXT_RE = (
    r"(?:py|pyi|md|txt|json|jsonl|ya?ml|toml|ini|cfg|sh|bash|zsh|ps1|"
    r"js|mjs|cjs|ts|tsx|jsx|html|css|sql|env|lock|service|timer|conf)"
)
_GOAL_FORBIDDEN_PATH_TOKEN_RE = re.compile(
    r"""^[`'"]?(?P<path>(?:\./)?(?:[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)+/?|[A-Za-z0-9._-]+\."""
    + _GOAL_FORBIDDEN_EXT_RE
    + r"""))[`'"]?$""",
    re.IGNORECASE,
)
_GOAL_FORBIDDEN_VERB_CLAUSE_RE = re.compile(
    r"""\b(?:do\s+not|don['’]t|never|must\s+not|cannot|can['’]t|should\s+not|"""
    r"""forbidden\s+to|not\s+allowed\s+to)\s+"""
    r"""(?:modify|edit|touch|change|alter|overwrite|rewrite|update|patch)\s+"""
    r"""(?:the\s+files?\s+|files?\s+)?"""
    r"""(?P<targets>(?:[^\n;!?\)\.]|\.(?!\s|$))+)""",
    re.IGNORECASE,
)
_GOAL_FORBIDDEN_LEAVE_CLAUSE_RE = re.compile(
    r"""\b(?:leave|keep)\s+(?:the\s+files?\s+|files?\s+)?"""
    r"""(?P<targets>(?:[^\n;!?\)\.]|\.(?!\s|$))+?)\s+"""
    r"""(?:completely\s+|strictly\s+)?"""
    r"""(?:untouched|unmodified|unchanged|intact|as[\s-]is)\b""",
    re.IGNORECASE,
)
_GOAL_FORBIDDEN_READONLY_CLAUSE_RE = re.compile(
    r"""(?P<target>[`'"]?(?:\./)?(?:[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)+/?|"""
    r"""[A-Za-z0-9._-]+\."""
    + _GOAL_FORBIDDEN_EXT_RE
    + r""")[`'"]?)\s+"""
    r"""(?:is|must\s+remain|remains)\s+(?:strictly\s+)?"""
    r"""(?:read[\s-]only|off[\s-]limits|forbidden|no[\s-]touch|untouched|unmodified)\b""",
    re.IGNORECASE,
)


def _normalize_forbidden_path_token(raw: str) -> str | None:
    """Return a normalized repo-relative forbidden path, or None if not a path."""
    token = raw.strip().rstrip(".,;:)]}")
    token = token.lstrip("([{")
    if not token:
        return None
    if "://" in token:
        return None
    match = _GOAL_FORBIDDEN_PATH_TOKEN_RE.match(token)
    if not match:
        return None
    path = match.group("path").replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    parts = [p for p in path.split("/") if p not in ("", ".")]
    if not parts or ".." in parts:
        return None
    if path.endswith("/"):
        return "/".join(parts) + "/"
    return "/".join(parts)


def _extract_forbidden_targets_from_span(span: str) -> list[str]:
    """Extract leading file-path tokens from a prohibition target span."""
    found: list[str] = []
    raw_tokens = re.split(r"[\s,]+", span.strip())
    connectors = {"or", "and", "&", "nor", "the", "file", "files"}
    for raw in raw_tokens:
        if not raw:
            continue
        norm = _normalize_forbidden_path_token(raw)
        if norm is not None:
            found.append(norm)
            continue
        low = raw.strip("`'\"").lower()
        if low in connectors:
            continue
        if found:
            break
        break
    return found


def _goal_forbidden_paths(goal_text: str | None) -> tuple[str, ...]:
    """Extract repo-relative file paths explicitly forbidden from modification.

    INTAKE 2026-12-19 (deltapass2 Q4 — API.PY SKELETON TARGETING): goals
    carrying hard constraints such as ``do not modify freetalon/api.py at all``
    must be enforced at skeleton and plan validation time, before the fill
    phase wastes attempts generating scoped edits for an illegal target.
    """
    if not goal_text or not isinstance(goal_text, str):
        return ()
    forbidden: set[str] = set()
    for regex in (_GOAL_FORBIDDEN_VERB_CLAUSE_RE, _GOAL_FORBIDDEN_LEAVE_CLAUSE_RE):
        for match in regex.finditer(goal_text):
            for path in _extract_forbidden_targets_from_span(match.group("targets")):
                forbidden.add(path)
    for match in _GOAL_FORBIDDEN_READONLY_CLAUSE_RE.finditer(goal_text):
        norm = _normalize_forbidden_path_token(match.group("target"))
        if norm is not None:
            forbidden.add(norm)
    return tuple(sorted(forbidden))


def _goal_forbidden_target_errors(
    nodes: list[PlanNode],
    repo_root: str | Path | None = None,
    index: Any | None = None,
    goal_text: str | None = None,
) -> list[str]:
    """Reject any plan or skeleton node that writes a goal-forbidden file.

    INTAKE 2026-12-19 (deltapass2 Q4): in re-price runs 14/15 the skeleton
    targeted ``freetalon/api.py`` for EDIT fills against the goal's verbatim
    hard constraint ``do not modify freetalon/api.py at all``. No validator
    judged target legality, so both runs burned fill attempts and died
    incidentally on scoped-edit rejections instead of rejecting the illegal
    target immediately.

    Judges every write target returned by ``_node_written_paths(node)`` —
    covering ``scaffold`` / ``file_writer`` nodes in both skeleton and full
    plans as well as ``bash`` / ``shell_exec`` write redirects/heredocs.
    Read-only commands referencing a forbidden file (tests, grep, inspection)
    are not write targets and remain permitted.
    """
    forbidden = _goal_forbidden_paths(goal_text)
    if not forbidden:
        return []
    root = index.root if index is not None else resolve_repo_root(repo_root)
    errors: list[str] = []
    for node in nodes:
        for target in sorted(_node_written_paths(node)):
            candidate = Path(target)
            if candidate.is_absolute():
                try:
                    rel = candidate.relative_to(root).as_posix()
                except ValueError:
                    rel = target.replace("\\", "/")
            else:
                rel = candidate.as_posix()
            while rel.startswith("./"):
                rel = rel[2:]
            basename = Path(rel).name
            for forb in forbidden:
                matched = False
                if forb.endswith("/"):
                    matched = rel.startswith(forb)
                elif "/" in forb:
                    matched = rel == forb
                else:
                    matched = rel == forb or basename == forb
                if matched:
                    errors.append(
                        f"Planner node '{node.id}' targets {target!r}, which "
                        f"violates the goal's explicit no-modify constraint on "
                        f"{forb!r}. Do not create, edit, or write {forb!r}; "
                        f"route the change to a permitted target file instead."
                    )
                    break
    return errors


def _collect_plan_error_records(
    nodes: list[PlanNode],
    repo_root: str | Path | None = None,
    goal_text: str | None = None,
    workspace: str | None = None,
    index: Any | None = None,
    modules: _ModuleSourceCache | None = None,
    contract: Any = _CONTRACT_UNSUPPLIED,
    clauses: Any = _CLAUSES_UNSUPPLIED,
    plan_context: str = "authored",
    skeleton: bool = False,
    clause_mode: str = "full",
    clause_required: Collection[str] | None = None,
    clause_probe_failures: Collection[dict[str, Any]] | None = None,
    clause_verify_only: Collection[str] | None = None,
    extra_written: Collection[str] | None = None,
    clause_facts: Any = None,
    test_suspect_files: dict[str, str] | None = None,
) -> tuple[list[PlanError], bool]:
    """Collect EVERY plan validation error as structured records.

    Each validator is an independent function registered here with a
    stable error code; this aggregator is the only place they are
    composed. Adding a validator is one registration line plus the
    function — previously it also meant extending the steering
    blocks' message-marker lists and hoping no other rejection's
    wording contained the new marker.

    Each node is checked against every rule (claw allowlist, structured
    criteria, command/port validation, repo grounding) and every failure is
    reported, so a single rejection can drive one repair round that fixes
    them all. Plan-level rules run after the per-node checks: static
    stand-in files (a node that echo-writes a hardcoded answer and then
    claims it exists), unwritten files (a file_exists criterion on a
    path no node writes and that does not exist on disk), wrong location
    (a repo-tree path named under the workspace root), and route
    engagement (a goal naming an existing API route must have a node
    that reads, modifies, or calls it). Per-node
    schema errors (missing fields, invented fields) are collected the
    same way in _validate_raw_nodes, before this runs. DAG-level
    structural errors (bad JSON, duplicate ids, dependency cycles,
    self-dependency) are not collected — they are raised first by
    normalize_plan_nodes, since the node list cannot be interpreted at
    all until the DAG is structurally valid. Unknown dependencies are
    the exception: normalize_plan_nodes collects them as a numbered
    rejection (retry #10), so the repair loop can fix them instead of
    the driver dying on a bare raise.

    ``modules`` is the per-parse cache of existing-module sources, so
    the validators that read module files share one read + parse per
    file per parse call; a fresh cache is created when none is given.

    ``plan_context`` (campaign build #2) names whose plan this is:
    "authored" (a model's fresh plan, the default), "derivative"
    (a repair seam's candidate — a mechanical derivative of an
    already-accepted plan), or "enrichment" (records being gathered
    to enrich a rejection that already exists). The two gated rules
    (whole_file_modify, suite_placement) judge how a plan's author
    CHOSE to express work, and each fires only on an authored plan
    that no other rule has rejected: a derivative candidate's nodes
    were judged at acceptance (its culprit's content is an edit
    product by construction), and an enrichment call serves a plan
    already under rejection — in both cases the plan is not the
    otherwise-acceptable plan these rules exist to steer. The
    clause-coverage rule (clause_coverage) is gated differently
    (campaign build #10): authored plan + a supplied clause list
    is its whole gate, and it contributes its records alongside
    any others — see its block below for the arm #19 evidence.

    Returns (records, cheap): ``cheap`` is True when every error is a
    stand-in / code-overwrite fake (retry #12) or a placeholder scaffold
    (retry #17), or placeholder values (cycle 6), or a suite run attached
    to a criterion command (cycle 12), or a stub-only module (2026-11-23),
    or one of the mechanical guard classes (verify_command,
    test_write_in_delta, clause_coverage -- BACKLOG #154;
    scoped_edit, declared_implements_no_impl_write -- BACKLOG
    #159)
    — a rejection the repair
    loop may re-prompt for free, without spending the repair budget.
    """
    if modules is None:
        modules = _ModuleSourceCache()
    records: list[PlanError] = []
    needs_index = any(
        node.assigned_claw in ("scaffold", "file_writer") for node in nodes
    ) or goal_text is not None
    if index is None and needs_index:
        index = build_repo_index(repo_root)
    plan_written: set[str] = set()
    for node in nodes:
        plan_written.update(_node_written_paths(node))
    if extra_written:
        # Campaign build #20: a caller validating one node of a
        # larger plan (the fill phase) supplies the whole plan's
        # written paths, so plan-level rules that read them (the
        # duplicate_code new-package exemption) judge the plan the
        # node belongs to, not the node in isolation.
        plan_written.update(extra_written)
    for node in nodes:
        error = _claw_error(node)
        if error is not None:
            records.append(
                PlanError(code="unknown_claw", message=error, node_id=node.id)
            )
        records.extend(
            _error_records(
                "criteria",
                _criteria_errors(node, repo_root, plan_written=plan_written),
            )
        )
        records.extend(_command_error_records(node, repo_root))
        if index is not None:
            error = _grounding_error(node, index, plan_written)
            if error is not None:
                records.append(
                    PlanError(
                        code="duplicate_code", message=error, node_id=node.id
                    )
                )
    records.extend(
        _error_records(
            "unwritten_file", _unwritten_file_errors(nodes, repo_root)
        )
    )
    records.extend(
        _error_records(
            "unwritten_file",
            _unwritten_file_matches_errors(nodes, repo_root),
        )
    )
    placeholder_records = _placeholder_scaffold_error_records(
        nodes, repo_root, index=index, goal_text=goal_text
    )
    if not placeholder_records:
        # Retry #20: a plan whose only placeholder defect is a bash
        # heredoc (no scaffold placeholder) is the same failed approach,
        # named once. When a scaffold placeholder already names it, the
        # heredoc placeholder is the same defect in the same plan, not a
        # new one — listing it too only inflates the count (retry #17
        # attempt-4 stays 1 error) while the cheap free re-prompt lets
        # the model iterate one placeholder defect at a time.
        placeholder_records = _error_records(
            "placeholder_bash",
            _placeholder_bash_errors(
                nodes, repo_root, index=index, goal_text=goal_text
            ),
        )
    records.extend(placeholder_records)
    records.extend(
        _heredoc_python_parse_error_records(
            nodes, repo_root, goal_text, index, modules=modules
        )
    )
    records.extend(
        _error_records(
            "code_append", _code_append_errors(nodes, repo_root, goal_text, index)
        )
    )
    records.extend(
        _error_records(
            "scaffold_parse",
            _scaffold_parse_errors(nodes, repo_root, goal_text, index),
        )
    )
    records.extend(
        _error_records(
            "static_standin",
            _scaffold_unparseable_binding_errors(nodes, goal_text, index),
        )
    )
    records.extend(
        _error_records(
            "scaffold_overwrite",
            _scaffold_overwrite_errors(
                nodes, repo_root, goal_text, index, modules=modules
            ),
        )
    )
    records.extend(
        _error_records(
            "elision",
            _elision_errors(nodes, repo_root, goal_text, index, modules=modules),
        )
    )
    placeholder_value_records = _error_records(
        "placeholder_value",
        _placeholder_value_errors(
            nodes, repo_root, goal_text, index, modules=modules
        ),
    )
    records.extend(placeholder_value_records)
    stub_only_records = _error_records(
        "stub_only_module",
        _stub_only_module_errors(nodes, repo_root, goal_text, index),
    )
    records.extend(stub_only_records)
    records.extend(
        _error_records(
            "sed_noop",
            _sed_noop_errors(nodes, repo_root, goal_text, index, modules=modules),
        )
    )
    records.extend(
        _error_records(
            "sed_ban",
            _sed_ban_errors(nodes, goal_text, index),
        )
    )
    standin_records = _error_records(
        "static_standin",
        _static_standin_errors(nodes, index=index, goal_text=goal_text),
    )
    records.extend(standin_records)
    if index is not None:
        records.extend(
            _error_records(
                "route_engagement",
                _route_engagement_errors(nodes, index, goal_text),
            )
        )
        records.extend(
            _error_records(
                "tmp_write", _tmp_write_errors(nodes, index, goal_text)
            )
        )
        records.extend(
            _error_records(
                "framework", _framework_errors(nodes, index, goal_text)
            )
        )
        records.extend(
            _error_records(
                "wrong_location",
                _wrong_location_errors(nodes, index, workspace),
            )
        )
    records.extend(
        _error_records(
            "missing_directory",
            _missing_directory_errors(nodes, repo_root, index),
        )
    )
    records.extend(
        _error_records("missing_target", _missing_target_errors(nodes))
    )
    # Track M S1 scope (gate finding at 0ad4748) judged full plans
    # only: a delta fragment's test module may have been written by
    # an earlier plan version. QUEUE M2 (2026-12-22, run 100): that
    # exemption is exactly how run 100's re-plans escaped — their
    # invented modules and discovery directories were resolved
    # against nothing at all. The validator now runs in delta mode
    # too: it resolves against the worktree tree at validation (the
    # run worktree, which is where an earlier version's test file
    # actually sits) plus the fragment's declared writes, so a
    # module an earlier version genuinely wrote still resolves,
    # and only targets that exist nowhere are rejected. The
    # fictional-fixture exemption (non-package test root, no test
    # write in the plan) is carried inside _unittest_module_errors
    # itself, so it applies in both modes.
    records.extend(
        _error_records(
            "unittest_module",
            _unittest_module_errors(nodes, repo_root, index, extra_written),
        )
    )
    # QUEUE W W3-S4: judge scaffold create targets' top-level
    # segment against the stdlib -- the one invented-path shape
    # that previously reached the tree unjudged (top-level
    # unittest/__main__.py in h3-p1 draw 2's accepted plan).
    records.extend(
        _error_records(
            "stdlib_shadowing_create",
            _stdlib_shadowing_create_errors(
                nodes, repo_root, index, goal_text=goal_text
            ),
        )
    )
    # INTAKE 2026-12-19 (deltapass2 Q4): reject any plan or skeleton
    # node that writes/edits a file explicitly forbidden by the goal
    # (e.g. "do not modify freetalon/api.py at all").
    records.extend(
        _error_records(
            "goal_forbidden_target",
            _goal_forbidden_target_errors(
                nodes, repo_root, index, goal_text=goal_text
            ),
        )
    )
    suite_criterion_records = _error_records(
        "suite_criterion_command",
        _suite_criterion_command_errors(nodes),
    )
    records.extend(suite_criterion_records)
    # Planner schema redesign (2026-11-19): the prose bounds. Not
    # cheap — a degenerate or bloated generation is a real defect
    # the repair round must regenerate against, not a mechanical
    # relocation it can re-prompt for free.
    records.extend(
        _error_records("field_too_long", _prose_length_errors(nodes))
    )
    records.extend(
        _error_records("repetition_loop", _repetition_loop_errors(nodes))
    )
    # Module contract coherence: runs only when the caller supplies
    # a contract context (parse_planner_response always does — the
    # effective contract, or None when none was declared, which
    # still arms the contract_missing trigger; the node-local
    # repair passes the plan's pin when it has one). Every other
    # caller keeps the pre-contract behavior exactly.
    if contract is not _CONTRACT_UNSUPPLIED:
        records.extend(_contract_error_records(nodes, contract, repo_root))
    # Campaign build #2: the gated authorship rules — the modify-
    # path rule (an existing file is changed with scoped edits, not
    # a whole-file rewrite) and the tiered criteria rule (a full-
    # suite run belongs only on the plan's final gate node). Each
    # fires ONLY when the plan is authored (plan_context) and every
    # other rule has passed: a plan rejected for substantive
    # defects gets those fixed first (the one-defect-class rhythm
    # of retry #20's placeholder suppression), and the rules bite
    # with full force on exactly the plans that would otherwise be
    # accepted — the only plans whose expression choices can do
    # harm, since a rejected plan never executes. Neither is cheap:
    # re-expressing a write as edits, or re-tiering a suite run, is
    # a real regeneration, not a mechanical relocation. The modify
    # rule runs first; when it fires, the suite rule waits for the
    # next round, for the same one-class-at-a-time reason. Campaign
    # build #3 added a third rule behind both — clause coverage —
    # under the identical gate; campaign build #10 moved it out
    # (see its own block below): the gate starved it — arm #19's
    # re-plan attempts each carried an unrelated 'command' record,
    # so the clause slot never ran at all.
    if skeleton:
        # Campaign build #5: content-dependent validators judge a
        # write node's payload; a skeleton write node has none yet
        # (its content arrives in the fill phase, where the same
        # validators run per node). Their records against a
        # content-less write node are artifacts of the missing
        # payload, not defects of the skeleton — drop exactly those.
        contentless = {
            node.id
            for node in nodes
            if (node.assigned_claw or "") in ("scaffold", "file_writer")
            and not isinstance((node.inputs or {}).get("content"), str)
        }
        if contentless:
            records = [
                record
                for record in records
                if not (
                    record.node_id in contentless
                    and record.code in _SKELETON_CONTENT_CODES
                )
            ]
    if plan_context == "authored" and not records:
        if skeleton:
            # Campaign build #5: at the skeleton phase the modify-
            # path rule's analogue is the content-intent legality
            # rule — a "create" intent against a file that exists,
            # an "edit" intent against a file that does not, or a
            # "whole_file" intent without the justification +
            # impact-check pair the modify rule demands. It takes
            # the modify rule's slot in the gated sequence; the
            # suite-placement rule behind it, and the independent
            # clause-coverage slot below, run on the skeleton
            # exactly as on a full plan.
            modify_records = _error_records(
                "skeleton_intent",
                _skeleton_intent_errors(nodes, repo_root, index, modules),
            )
        else:
            modify_records = _error_records(
                "whole_file_modify",
                _modify_path_errors(nodes, repo_root, index, modules),
            )
        records.extend(modify_records)
        if not modify_records:
            suite_records = _error_records(
                "suite_placement",
                _suite_placement_errors(nodes, repo_root, index),
            )
            records.extend(suite_records)
    verify_records: list[PlanError] = []
    test_write_records: list[PlanError] = []
    declared_records: list[PlanError] = []
    clause_records: list[PlanError] = []
    if plan_context == "authored" and clauses is not _CLAUSES_UNSUPPLIED:
        # Campaign build #3: the clause-coverage rule — every
        # frozen contract clause must be implemented by at least
        # one node and verified by at least one node (the panel's
        # requirement-to-node binding). It fires only on an
        # authored plan, and only when the caller supplied the
        # clause list extracted from the goal-named spec (the
        # sentinel keeps corpus and other clause-less callers
        # byte-identical). Not cheap: completing a coverage map
        # is a real regeneration of the plan's declarations.
        #
        # Campaign build #7: a re-plan parse is marked
        # clause_mode="delta" and judged by the delta rule in the
        # same slot, under the same code — every emitted node
        # must declare its mapping, and the brief's open clauses
        # (clause_required) must be implemented and verified
        # within the delta. Full coverage of the frozen list is
        # the initial planner's burden, not a repair delta's
        # (arm #16: the full rule rejected the re-plan wholesale
        # and no v2 ever landed). The delta branch requires a
        # non-empty frozen list: with no contract there is
        # nothing to declare against, and the empty-list full
        # rule below is exactly the pre-build-#7 behavior for
        # contract-less plans.
        #
        # Campaign build #10: the clause slot is INDEPENDENT of
        # the gated sequence above. Through build #9 it sat
        # behind both authorship rules AND behind an empty
        # record set, so any other rejection — however unrelated
        # — suppressed it entirely: in arm #19 all three re-plan
        # attempts carried a 'command' record, the slot never
        # ran, and the delta rule went a third arm without ever
        # judging a live delta (one attempt's dropped
        # declarations went unflagged for the same reason).
        # Clause coverage is a judgment about the contract, not
        # about how the author expressed the work, so it does
        # not belong to the one-defect-class rhythm: it now runs
        # whenever its own gate (authored plan, clauses
        # supplied) holds and contributes its records alongside
        # whatever else the plan is rejected for, so one repair
        # round can fix every defect at once. The modify/suite
        # pair keeps the gated rhythm between themselves,
        # unchanged.
        if clause_mode == "delta":
            if localized_recovery_enabled():
                # Attribution fix (2026-12-18): flag on, the
                # verify_command records carry their node_id from
                # the validator itself. Flag off, the historical
                # _error_records shape (node_id parsed from the
                # message prefix, i.e. None for these messages) is
                # byte-identical to before.
                verify_records = _delta_verify_command_error_records(nodes)
            else:
                verify_records = _error_records(
                    "verify_command",
                    _delta_verify_command_errors(nodes),
                )
            records.extend(verify_records)
            test_write_records = _error_records(
                "test_write_in_delta",
                _delta_test_write_errors(nodes, repo_root),
            )
            records.extend(test_write_records)
            declared_records = _error_records(
                "declared_implements_no_impl_write",
                _delta_declared_implements_errors(nodes, clause_facts),
            )
            records.extend(declared_records)
            suspect_binding_records = _error_records(
                "suspect_determination_binding",
                _delta_suspect_binding_errors(nodes, test_suspect_files),
            )
            records.extend(suspect_binding_records)
        if clause_mode == "delta" and clauses:
            clause_errors = clause_delta_errors(
                nodes,
                clauses,
                clause_required or (),
                probe_failures=clause_probe_failures,
                verify_only_ids=clause_verify_only,
                clause_facts=clause_facts,
            )
        elif clauses:
            clause_errors = clause_coverage_errors(nodes, clauses)
        else:
            # H4-B (2026-12-31): an EMPTY supplied clause list counts
            # as unsupplied. A heading-less goal-named spec extracts
            # to [] (one clause per '## ' section); judging declared
            # IDs against () rejected every declaration the model
            # could make -- h4-p1 planning FAILED on clause_coverage
            # x3 with no passing shape offered. The other delta-mode
            # validators above still run; only the coverage rule,
            # which has no list to judge against, is skipped.
            clause_errors = []
        if localized_recovery_enabled():
            # Attribution fix (2026-12-18): flag on, per-node
            # clause records are attributed to the node their
            # message names; plan-level coverage records keep
            # node_id=None here -- their frontier is decided by
            # the named CLAUSE_COVERAGE_FRONTIER_RULE at the delta
            # caller, not guessed at record time.
            clause_records = _error_records_with_validator_attribution(
                "clause_coverage",
                clause_errors,
            )
        else:
            clause_records = _error_records(
                "clause_coverage",
                clause_errors,
            )
        records.extend(clause_records)
    # Cheap rejection (retry #12): the only errors are stand-in /
    # code-overwrite fakes, so re-prompting costs the model nothing to
    # fix and must not spend the repair budget. A rejection whose only
    # errors are placeholder scaffolds is cheap too (retry #17): a
    # comment stub costs the model nothing to replace with real code —
    # and so is a rejection whose only errors are placeholder bash
    # heredocs (retry #20), and so is one whose only errors are
    # placeholder values (cycle 6): a bare '...' costs the model nothing
    # to replace with the real expression. A missing-target rejection
    # (cycle 7) is NOT cheap: the node is structurally incomplete — a
    # schema-class defect, like the raw-node schema errors. Any other
    # error mixed in makes it a real rejection. A suite-criterion
    # rejection (cycle 12) is cheap by the same rationale as
    # placeholder values: the plan is executable as written except
    # that the suite run sits on a criterion instead of the node's
    # own command — a mechanical relocation, fixed in one re-prompt.
    # A stub-only module rejection (2026-11-23) is cheap by the
    # placeholder rationale too: the module's shape is complete
    # except that every definition defers to a step that does not
    # exist — real code is one re-prompt away.
    # BACKLOG #154 (thread 2 of the #153 diagnosis): the mechanical
    # guard classes are cheap too. verify_command,
    # test_write_in_delta and clause_coverage rejections name a
    # mechanical defect the model can repair in one re-prompt (a
    # command form, a declaration, a coverage map) -- at f4b8b61
    # they spent a repair each, so a guard-rejected re-plan got
    # exactly 3 attempts per call and run 2's 22/22 re-plan died
    # judge-inconclusive. Cheap-classing them raises guard-only
    # rejections to 1 + max_free_reprompts + max_repairs = 5
    # attempts per call; the free cap still ends the loop, so the
    # risk is bounded. Mixed rejections (any non-cheap record
    # alongside) stay repair-spending, as before.
    # BACKLOG #159 (F2+F6, from the #158 diagnosis): two more
    # mechanical guard classes join the cheap set on the same
    # principle. scoped_edit (F2): an applicability fact about a
    # scoped edit's search text (absent / ambiguous / overlapping),
    # repairable in one re-prompt by widening the search text --
    # at 5d2ec08 verification run 4's A/B oscillation spent both
    # repairs on it while its clause_coverage partner was free.
    # (Scoped-edit records normally raise earlier, at the
    # materialize stage -- see _materialize_plan_edits, cheap-
    # classed there too; counting the code here keeps any record
    # that reaches this aggregator under the same class.)
    # declared_implements_no_impl_write (F6, #155's code): a
    # declaration-shape defect -- the delta claimed implementation
    # but wrote no implementation file -- likewise one re-prompt
    # to repair; at 5d2ec08 verification run 1's attempts 2/4
    # spent both repairs on it. The free cap still bounds the
    # loop, and mixed rejections stay repair-spending, as before.
    scoped_records = [
        record for record in records if record.code == "scoped_edit"
    ]
    suspect_binding_records = [
        record
        for record in records
        if record.code == "suspect_determination_binding"
    ]
    cheap = (
        bool(records)
        and len(standin_records)
        + len(placeholder_records)
        + len(placeholder_value_records)
        + len(stub_only_records)
        + len(suite_criterion_records)
        + len(verify_records)
        + len(test_write_records)
        + len(declared_records)
        + len(scoped_records)
        + len(suspect_binding_records)
        + len(clause_records)
        == len(records)
    )
    return records, cheap


def _modify_path_errors(
    nodes: list[PlanNode],
    repo_root: str | Path | None,
    index: Any | None = None,
    modules: Any | None = None,
) -> list[str]:
    """Reject authored whole-file writes to files that already exist.

    Campaign build #2 (step 1.5), from live proof-2: the accepted
    plan's first node rewrote the EXISTING freetalon/api.py
    whole-file and broke 19 sibling endpoint tests — a whole-file
    write replaces every line it does not mention, so retyping a
    file from memory silently reverts whatever the retype omits or
    misremembers. Prior art is unanimous (Aider / SWE-agent /
    OpenHands, and Gemini's consultation answer): create and
    modify are different operations, and no modify path is a
    wholesale rewrite. The def-retention guard
    (_scaffold_overwrite_errors) catches a rewrite that DROPS
    definitions; this rule is the structural one — it judges the
    form, whatever the content happens to keep.

    A write node violates when its target exists — on disk, or
    written by an earlier node of this same plan (by execution
    time the file is there either way) — and its content is an
    authored whole-file payload. Edit-derived content is exempt:
    materialization stamps inputs["_materialized_from"] on nodes
    whose content the system produced from an anchored or scoped
    edit, and parse strips the key from raw model nodes, so only
    materialization can set it. A write whose content is
    byte-identical to the target's current text is also not a
    violation (campaign build #17): it changes nothing, so it
    cannot commit this rule's harm — the fill path's no-change
    completion (an all-identity edit set, converted by
    _fill_node_payload) reaches assembly in exactly that shape,
    and identity is verified here from the same sources the rule
    already reads, never merely claimed by a stamp. The gated
    override: the node
    carries a non-empty "overwrite_justification" AND a companion
    impact-check node exists — another node that depends on the
    write node and carries inputs["impact_check_for"] naming the
    same target (path-keyed because normalization remaps node ids,
    never paths). The justification is for the cases edits cannot
    carry (an edit set that repeatedly failed to apply, or a
    rewrite of more than about two-thirds of the file); the impact
    check is the symbol/test evidence the rewrite is safe.

    Two scoping decisions, both from the rule's own wording ("a
    target path that EXISTS in the tree"): only targets resolving
    INSIDE the repo root are judged — a plan's scratch outputs
    outside the tree (workspace scripts, /tmp artifacts) are not
    the tree the planner is modifying — and existence is read
    through the validation pass's module-source cache when the
    collector threaded one in, so this rule judges the same tree
    presentation as every other validator (the recorded-fixture
    pins that present a file as absent apply to it uniformly).
    """
    root = index.root if index is not None else resolve_repo_root(repo_root)
    root_resolved = Path(root).resolve()
    errors: list[str] = []
    existing: set[str] = set()
    written: dict[str, str] = {}
    for node in nodes:
        target = _node_write_target(node)
        if target is None:
            continue
        resolved_path = _resolve_plan_target(target, root).resolve()
        if not resolved_path.is_relative_to(root_resolved):
            continue
        resolved = str(resolved_path)
        content = (node.inputs or {}).get("content")
        if modules is not None:
            on_disk = modules.source(resolved_path) is not None
        else:
            on_disk = resolved_path.is_file()
        prior = resolved in existing or on_disk
        if isinstance(content, str) and prior:
            # Campaign build #17: byte-identity with the target's
            # current text (an earlier node's write in this plan,
            # else the file as it stands) is verified no-change,
            # not a rewrite — skip before the stamp/override
            # checks (see the docstring).
            if resolved in written:
                current_text: str | None = written[resolved]
            elif modules is not None:
                current_text = modules.source(resolved_path)
            else:
                try:
                    current_text = resolved_path.read_text(
                        encoding="utf-8"
                    )
                except OSError:
                    current_text = None
            if current_text is not None and content == current_text:
                existing.add(resolved)
                written[resolved] = content
                continue
            inputs = node.inputs or {}
            if inputs.get("_materialized_from") not in (
                "anchored_edit",
                "scoped_edits",
            ):
                justification = inputs.get("overwrite_justification")
                has_justification = isinstance(
                    justification, str
                ) and bool(justification.strip())
                has_impact_check = False
                for other in nodes:
                    if other is node:
                        continue
                    if node.id not in (other.depends_on or []):
                        continue
                    named = (other.inputs or {}).get("impact_check_for")
                    if not isinstance(named, str) or not named:
                        continue
                    if (
                        str(_resolve_plan_target(named, root).resolve())
                        == resolved
                    ):
                        has_impact_check = True
                        break
                if not (has_justification and has_impact_check):
                    missing: list[str] = []
                    if not has_justification:
                        missing.append(
                            'a non-empty "overwrite_justification" '
                            "explaining why the change cannot be "
                            "expressed as edits"
                        )
                    if not has_impact_check:
                        missing.append(
                            "an impact-check node that depends on "
                            "this node and carries inputs "
                            '{"impact_check_for": "'
                            + target
                            + '"} — a node running the touched '
                            "module's tests or a symbol-level diff "
                            "of the rewrite"
                        )
                    errors.append(
                        "Planner node '"
                        + node.id
                        + "' writes the whole file "
                        + repr(target)
                        + ", which already exists — a whole-file "
                        "write replaces every line it does not "
                        "mention, so retyping an existing file from "
                        "memory silently reverts whatever the "
                        "retype omits or misremembers. Change the "
                        "file with scoped edits instead: inputs "
                        '{"file_path": "'
                        + target
                        + '", "edits": [{"search": "<text copied '
                        "exactly from the current file>\", "
                        '"replace": "<the new text>"}]} with NO '
                        '"content" — or, for one Python definition, '
                        "an anchored edit. Reserve whole-file "
                        '"content" for creating a NEW file. To keep '
                        "a whole-file rewrite of an existing file, "
                        "the node must also carry "
                        + " AND ".join(missing)
                        + "."
                    )
        existing.add(resolved)
        if isinstance(content, str):
            written[resolved] = content
    return errors


def _transitive_ancestors(
    node: PlanNode, by_id: dict[str, PlanNode]
) -> set[str]:
    ancestors: set[str] = set()
    stack = list(node.depends_on or [])
    while stack:
        current = stack.pop()
        if current in ancestors:
            continue
        ancestors.add(current)
        parent = by_id.get(current)
        if parent is not None:
            stack.extend(parent.depends_on or [])
    return ancestors


def _is_gate_node(node: PlanNode, nodes: list[PlanNode]) -> bool:
    """True when ``node`` is a plan's final verification gate.

    A gate node transitively depends on every node that writes a
    file, and no write node transitively depends on it — so a
    suite run placed on it measures the plan's complete product,
    and nothing written later escapes its verdict. Trailing
    non-write steps (a live probe, a summary) do not disqualify
    it: the barrier's purpose is that the suite is the last word
    over the plan's WRITES, not that it is the plan's last node.
    When the plan writes nothing, the ancestry condition is
    vacuous: a pure verification plan's suite node is its gate.
    """
    by_id = {item.id: item for item in nodes}
    ancestors = _transitive_ancestors(node, by_id)
    writes = [
        other
        for other in nodes
        if other.id != node.id and _node_written_paths(other)
    ]
    if any(other.id not in ancestors for other in writes):
        return False
    return all(
        node.id not in _transitive_ancestors(other, by_id)
        for other in writes
    )


_UNITTEST_VALUE_FLAGS = frozenset({"-k"})


_DISCOVER_VALUE_FLAGS = frozenset(
    {"-s", "--start-directory", "-t", "--top-level-directory", "-p", "--pattern"}
)


def _unittest_invocations(command: str) -> list[list[str]]:
    """Token lists following every ``-m unittest`` in a command.

    Segments split on shell separators; each invocation's tokens
    run to the end of its segment.
    """
    invocations: list[list[str]] = []
    for segment in re.split(r"&&|\|\||;", command):
        try:
            tokens = shlex.split(segment)
        except ValueError:
            continue
        for pos, token in enumerate(tokens):
            if token != "unittest" or pos == 0 or tokens[pos - 1] != "-m":
                continue
            invocations.append(tokens[pos + 1 :])
            break
    return invocations


def _unittest_module_args(command: str) -> list[str]:
    """Explicit module arguments of every ``-m unittest`` run in a command.

    A discovery run (``discover`` as the first argument) names no
    module and contributes nothing here (its start directory is
    grounded separately, by _unittest_discover_dirs). Flags may
    precede or follow the module arguments — run 100's v1 plan ran
    ``-m unittest -v tests.test_notes_change_request``, and the
    original parser stopped at the first flag token and never saw
    the module at all (QUEUE M2, 2026-12-22). Valueless flags are
    skipped; ``-k`` consumes its value. A path-style argument
    (``tests/test_x.py``) is returned in dotted form so the same
    resolution judges it.
    """
    found: list[str] = []
    for rest in _unittest_invocations(command):
        if rest and rest[0] == "discover":
            continue
        skip_next = False
        for tok in rest:
            if skip_next:
                skip_next = False
                continue
            if tok in _UNITTEST_VALUE_FLAGS:
                skip_next = True
                continue
            if tok.startswith("-"):
                continue
            if "/" in tok:
                # A path-style argument: a relative .py path is
                # judged in dotted form; an absolute path names a
                # file outside this tree's presentation (the
                # retry18 fixtures point at another checkout) and
                # is not judged.
                if tok.startswith("/") or not tok.endswith(".py"):
                    continue
                tok = tok.removeprefix("./").removesuffix(".py").replace("/", ".")
            found.append(tok)
    return found


def _unittest_discover_dirs(command: str) -> list[str]:
    """Start directories of every ``-m unittest discover`` run in a command.

    Run 100's re-plans ran ``discover -s freetalon/notes/tests`` —
    a directory that does not exist; discovery against it can only
    fail (ImportError: start directory is not importable), and S1
    as landed grounded no discovery argument at all (QUEUE M2,
    2026-12-22). The start directory comes from ``-s`` /
    ``--start-directory`` (either spelling) or the first positional
    argument; ``-t`` / ``--top-level-directory`` names a directory
    by the same rule and is returned alongside. A run with no
    explicit directory discovers from the worktree root itself and
    contributes nothing.
    """
    found: list[str] = []
    for rest in _unittest_invocations(command):
        if not rest or rest[0] != "discover":
            continue
        args = rest[1:]
        positional_seen = False
        pos = 0
        while pos < len(args):
            tok = args[pos]
            name, eq, inline = tok.partition("=")
            if eq and name in _DISCOVER_VALUE_FLAGS:
                if name in ("-s", "--start-directory", "-t", "--top-level-directory"):
                    found.append(inline)
                pos += 1
                continue
            if tok in _DISCOVER_VALUE_FLAGS:
                if pos + 1 < len(args) and tok in (
                    "-s",
                    "--start-directory",
                    "-t",
                    "--top-level-directory",
                ):
                    found.append(args[pos + 1])
                pos += 2
                continue
            if tok.startswith("-"):
                pos += 1
                continue
            if not positional_seen:
                positional_seen = True
                found.append(tok)
            pos += 1
    return found


def _declared_rel_path(target: str, root: Path) -> str:
    """A plan write target as a root-relative POSIX path."""
    text = target.replace("\\", "/")
    if text.startswith("./"):
        text = text[2:]
    path = Path(text)
    if path.is_absolute():
        try:
            path = path.resolve().relative_to(root.resolve())
        except (OSError, ValueError):
            return text
    return path.as_posix()


def _module_resolves(
    module: str,
    root: Path,
    declared: set[str],
    declared_dirs: Collection[str] | None = None,
) -> bool:
    """True when a dotted unittest module argument names a real module.

    The walk mirrors import semantics over the tree at ``root`` plus
    the plan's declared file writes: each intermediate segment must
    be a directory (namespace packages need no ``__init__.py``), and
    the path must end at a ``.py`` file or a package directory. A
    prefix landing on a ``.py`` module file resolves the remaining
    segments as an attribute path (unittest accepts
    ``pkg.mod.Class.test_method`` spellings).

    ``declared_dirs`` (2026-12-23, blocked/oscillation diagnosis
    Slice B): the directories the plan's declared writes imply.
    An intermediate segment naming one of them resolves against
    the post-execution tree the plan itself creates -- before the
    fix the walk consulted the disk only, so a module under a
    directory the plan writes into existence (run 106 attempt #2:
    the test file moved to freetalon/notes/tests/, a directory
    no earlier version had created) never resolved even though
    the plan's own declared write lands exactly there.
    """
    parts = module.split(".")
    if any(not part or part in (".", "..") for part in parts):
        return False
    implied = set(declared_dirs or ())
    for depth in range(1, len(parts) + 1):
        prefix = parts[:depth]
        rel_file = "/".join(prefix) + ".py"
        if rel_file in declared or (root / rel_file).is_file():
            return True
        if (root / "/".join(prefix)).is_dir() or "/".join(prefix) in implied:
            if depth == len(parts):
                return True
            continue
        return False
    return False


def _declared_dirs_for(declared: Collection[str]) -> set[str]:
    """The directories a set of declared write paths implies."""
    return {
        "/".join(path.split("/")[:depth])
        for path in declared
        for depth in range(1, len(path.split("/")))
    }


def _dotted_module_for_path(rel_path: str) -> str | None:
    """The dotted module a declared .py path is run as, or None."""
    if not rel_path.endswith(".py"):
        return None
    dotted = rel_path[: -len(".py")].replace("/", ".")
    if dotted.endswith(".__init__"):
        dotted = dotted[: -len(".__init__")]
    return dotted or None


def _unittest_module_errors(
    nodes: list[PlanNode],
    repo_root: str | Path | None,
    index: Any | None = None,
    extra_written: Collection[str] | None = None,
) -> list[str]:
    """Reject unittest module arguments that name no module in the tree.

    Track L diagnosis (2026-12-22), Head 1 mechanism 1: across the
    12 localization-oracle runs, every v1 plan's test-run node invoked
    ``python -m unittest freetalon.notes.<something>`` — 41/41
    explicit module arguments invented; the planner's own test files
    sat at ``tests/test_*.py`` and no plan ever named one. Each such
    command can only fail with ModuleNotFoundError, and because the
    node is the plan's executing verifier, its failure vetoes every
    clause it verifies (the #162 shared veto) — the criteria leg
    never passed in any of the 12 runs. The executor already grounds
    the interpreter token of these commands (_resolve_grounded_
    interpreter); the module argument beside it was never grounded.

    This validator resolves every explicit ``-m unittest <module>``
    argument — in bash/shell_exec node commands and in criterion
    commands — against the worktree filesystem and the plan's own
    declared file writes, and rejects the ones that name nothing.
    A module is judged only when its top-level segment belongs to
    the tree under validation (a directory or module file at the
    root, or the first segment of a plan write target); anything
    else is outside this tree and is not judged.

    Scope (fleet gate at 394b865, three false positives): as
    landed, the validator judged only plans that write their own
    test file (a declared target named test_*.py / *_test.py),
    because a plan that writes no test file may be verifying
    against a pre-existing tree the validator does not see whole
    (fictional-project fixtures: tests.test_alpha /
    tests.test_example plans writing only implementation files).

    QUEUE M2 widening (2026-12-22, priced smoke run 100 at
    5eb92dd): run 100's plans escaped that scope three ways — the
    module argument sat behind a ``-v`` flag, the invented targets
    were discovery start directories (``discover -s
    freetalon/notes/tests``, never grounded), and the later
    versions were re-plan fragments whose test file had been
    written by an earlier version, not by the fragment itself.
    The widened rule therefore judges a target whenever the plan
    writes its own test file (the original measured shape) OR the
    target's top-level segment is a package of the tree under
    validation (a directory carrying ``__init__.py``, on disk or
    among the plan's declared writes) — package targets are
    resolved against the worktree tree regardless of who writes
    the test file. The fictional-fixture exemption survives for
    targets under a test root (``tests`` / ``test``, package or
    not) in a plan that writes no test file: a test root is where
    harness-injected and fixture tests live partly outside the
    presented tree. Discovery
    start directories are judged by the same rule, against the
    worktree directories plus the directories the plan's declared
    writes imply.
    """
    root = index.root if index is not None else resolve_repo_root(repo_root)
    if root is None:
        return []
    root_path = Path(root)
    declared: set[str] = set()
    for node in nodes:
        target = _node_write_target(node)
        if target:
            declared.add(_declared_rel_path(target, root_path))
    for path in extra_written or ():
        if isinstance(path, str) and path:
            declared.add(_declared_rel_path(path, root_path))
    writes_own_tests = any(
        name.startswith("test_") or name.endswith("_test.py")
        for name in (path.rsplit("/", 1)[-1] for path in declared)
    )
    # Package tops whose targets are judged regardless of who
    # writes the test file. The conventional test roots are
    # excluded even when they carry __init__.py: a test root is
    # where harness-injected and fixture tests live partly
    # outside the presented tree (the held-out gate's own tests
    # land under tests/), so a tests.* target in a plan that
    # writes no test file keeps the 394b865 exemption.
    package_tops = {
        path.split("/")[0] for path in declared if path.endswith("/__init__.py")
    }
    if root_path.is_dir():
        package_tops |= {
            entry.name
            for entry in root_path.iterdir()
            if entry.is_dir() and (entry / "__init__.py").is_file()
        }
    package_tops -= {"tests", "test"}
    declared_dirs = _declared_dirs_for(declared)
    top_segments = {path.split("/")[0] for path in declared if "/" in path}
    test_modules = sorted(
        dotted
        for dotted in (
            _dotted_module_for_path(path)
            for path in declared
            if path.rsplit("/", 1)[-1].startswith("test_")
        )
        if dotted
    )
    # Steering honesty (2026-12-23, diagnosis Slice B): the
    # steering names only declared test modules that RESOLVE.
    # Run 106 attempt #2's rejection steered the model TO the
    # bad module itself -- the repair had moved the test file to
    # the invented module's path, so the steering computation
    # (declared writes, unchecked) named the very module being
    # rejected, and the validator simultaneously rejected the
    # module and named it as the fix. A declared test module
    # that does not resolve is never steering; when none
    # resolves, the generic grounded steering below stands.
    steering_modules = [
        dotted
        for dotted in test_modules
        if _module_resolves(dotted, root_path, declared, declared_dirs)
    ]
    if len(steering_modules) == 1:
        steering = (
            "the plan's own test file is run as \"python -m unittest "
            + steering_modules[0]
            + "\""
        )
    elif steering_modules:
        steering = (
            "the plan's own test files are run as "
            + ", ".join(
                '\"python -m unittest ' + name + '\"'
                for name in steering_modules
            )
        )
    else:
        steering = (
            'name a module that exists in the tree (for example '
            '\"python -m unittest tests.test_<module>\" for a test '
            "file the plan writes under tests/)"
        )
    errors: list[str] = []
    for node in nodes:
        commands: list[str] = []
        if (node.assigned_claw or "") in ("bash", "shell_exec"):
            inputs = node.inputs or {}
            command = inputs.get("command") or inputs.get("cmd")
            if isinstance(command, str):
                commands.append(command)
        for criterion in node.criteria or []:
            if isinstance(criterion, dict):
                crit_command = criterion.get("command")
                if isinstance(crit_command, str):
                    commands.append(crit_command)
        for command in commands:
            for module in _unittest_module_args(command):
                top = module.split(".")[0]
                if (
                    top not in top_segments
                    and not (root_path / top).is_dir()
                    and not (root_path / (top + ".py")).is_file()
                ):
                    continue
                if not writes_own_tests and top not in package_tops:
                    continue
                if _module_resolves(
                    module, root_path, declared, declared_dirs
                ):
                    continue
                errors.append(
                    "Planner node '"
                    + node.id
                    + "' runs \"python -m unittest "
                    + module
                    + '\" — no module \"'
                    + module
                    + '\" exists in the tree or among the files this '
                    "plan writes, so the command can only fail with "
                    "ModuleNotFoundError; as the plan's executing "
                    "verifier its failure vetoes every clause it "
                    "verifies. Fix the module argument: "
                    + steering
                    + "."
                )
            for start_dir in _unittest_discover_dirs(command):
                rel_dir = _declared_rel_path(start_dir, root_path)
                if rel_dir in ("", "."):
                    continue
                if start_dir.startswith("/") and rel_dir == start_dir:
                    # An absolute directory outside the worktree is
                    # outside this tree and is not judged.
                    continue
                top = rel_dir.split("/")[0]
                if (
                    top not in top_segments
                    and not (root_path / top).is_dir()
                    and not (root_path / (top + ".py")).is_file()
                ):
                    continue
                if not writes_own_tests and top not in package_tops:
                    continue
                if rel_dir in declared_dirs or (root_path / rel_dir).is_dir():
                    continue
                errors.append(
                    "Planner node '"
                    + node.id
                    + "' runs \"python -m unittest discover -s "
                    + start_dir
                    + '\" — no directory \"'
                    + start_dir
                    + '\" exists in the tree or among the directories '
                    "this plan's writes imply, so the command can "
                    "only fail with ImportError (start directory is "
                    "not importable); as the plan's executing "
                    "verifier its failure vetoes every clause it "
                    "verifies. Fix the discovery start directory: "
                    "name a directory that exists in the tree (for "
                    "example \"python -m unittest discover -s tests\" "
                    "for test files the plan writes under tests/)."
                )
    return errors


def _suite_placement_errors(
    nodes: list[PlanNode],
    repo_root: str | Path | None,
    index: Any | None = None,
) -> list[str]:
    """Reject full-suite runs placed anywhere but the final gate.

    Campaign build #2 (tiered criteria): proof-2's plan carried
    ~13-minute full-suite runs as mid-plan node criteria — two of
    them burned ~26 minutes, and a suite run attached to a timed
    criterion is what manufactured the false FAIL record behind
    the judge-gate defect. Prior art agrees (Aider lints only
    touched files; SWE-agent's in-loop check is a seconds-long
    reproduction script; FAIL_TO_PASS lives in the grading layer):
    the full suite is a boundary artifact, never a per-step
    assertion. Detection is the executor's own definition,
    _command_runs_full_suite, applied to a node's own command and
    to criterion commands — the command forms are where the
    measured harm lives (proof-2's ~13-minute node criteria; the
    60-second criterion-command timeout that manufactured the
    judge-gate defect's false FAIL). A tests_pass criterion over
    the whole tests directory is deliberately NOT this rule's
    concern: it is the canonical cycle-9 verification shape,
    measured through measure's own budget rather than the
    criterion-command cap, and its failure is an ordinary
    measured FAIL the judge can re-plan on. The prompts still
    steer criteria toward targeted tests; this rule hard-stops
    only the command forms. The exit_code-criterion-command
    placement is cycle 12's cheap error already — when it fires,
    this rule is gated off with the rest, so the two never
    double-name. A node carrying a non-empty
    "suite_justification" is exempt.
    """
    root = index.root if index is not None else resolve_repo_root(repo_root)
    errors: list[str] = []
    for node in nodes:
        inputs = node.inputs or {}
        placement: str | None = None
        if (node.assigned_claw or "") in ("bash", "shell_exec"):
            command = inputs.get("command") or inputs.get("cmd")
            if isinstance(command, str) and _command_runs_full_suite(command):
                placement = "its own command"
        if placement is None:
            for criterion in node.criteria or []:
                if not isinstance(criterion, dict):
                    continue
                command = criterion.get("command")
                if isinstance(command, str) and _command_runs_full_suite(
                    command
                ):
                    placement = "a criterion command"
                    break

        if placement is None:
            continue
        justification = inputs.get("suite_justification")
        if isinstance(justification, str) and justification.strip():
            continue
        if _is_gate_node(node, nodes):
            continue
        errors.append(
            "Planner node '"
            + node.id
            + "' runs the full test suite as "
            + placement
            + " — the full suite takes ~13 minutes on this repo "
            "and is a synchronization barrier, not a per-step "
            "assertion: placed mid-plan it makes every earlier step "
            "wait behind a run that can only report the accumulated "
            "state, and a suite run under a criterion's timeout "
            "manufactures failures that belong to no step. Default "
            "to TARGETED tests for the module the node touches "
            '(for example "python -m unittest tests.test_<module>" '
            "— seconds). Reserve the full suite for ONE final gate "
            "node: a node that depends (directly or transitively) "
            "on every write node in the plan and that no write "
            "node follows. Or "
            'carry a non-empty "suite_justification" on this node '
            "explaining why the suite must run here."
        )
    return errors


def _suite_segment_suite_name(segment: str) -> str | None:
    """The tests directory a full-suite shell segment runs, or None.

    The suite name is derived from the segment's own words — the
    only derivation the relocation may honestly record. A
    unittest discovery names its start directory (-s /
    --start-directory, in either spelling; the canonical tests
    directory when the flag is absent, the target every measured
    plan means by an unnamed discovery); a bare unittest run
    names the canonical tests directory; a pytest run names it
    when its target is the tests directory in any spelling, and
    runs it when its target is the working directory or absent.
    A segment whose suite cannot be named from its own words
    returns None and is never relocated.
    """
    try:
        tokens = shlex.split(segment)
    except ValueError:
        return None
    for position, token in enumerate(tokens):
        if (
            token == "unittest"
            and position >= 1
            and tokens[position - 1] == "-m"
        ):
            args = tokens[position + 1 :]
            for index, arg in enumerate(args):
                if arg in ("-s", "--start-directory"):
                    if index + 1 < len(args):
                        return args[index + 1]
                elif arg.startswith("--start-directory="):
                    return arg.split("=", 1)[1] or None
                elif arg.startswith("-s") and len(arg) > 2:
                    return arg[2:]
            return "tests"
        if token.rsplit("/", 1)[-1] == "pytest":
            positional = _positional_args(
                tokens[position + 1 :], _PYTEST_VALUE_FLAGS
            )
            for target in positional:
                if target in ("tests", "tests/", "./tests"):
                    return "tests"
            if all(target in (".", "./") for target in positional):
                return "tests"
            return None
    return None


def _suite_segment_pattern(segment: str) -> str | None:
    """The -p/--pattern selection a unittest discovery segment carries.

    Run 224 scope-loss fix (2026-12-28): a scoped discovery
    (``discover -s tests -p 'test_notes*.py'``) relocated onto a
    tests_pass criterion must keep its pattern, or the criterion
    re-runs the whole suite. Returns None when the segment names
    no pattern (a genuinely unscoped run).
    """
    try:
        tokens = shlex.split(segment)
    except ValueError:
        return None
    for position, token in enumerate(tokens):
        if (
            token == "unittest"
            and position >= 1
            and tokens[position - 1] == "-m"
        ):
            args = tokens[position + 1:]
            for index, arg in enumerate(args):
                if arg in ("-p", "--pattern"):
                    if index + 1 < len(args):
                        return args[index + 1]
                elif arg.startswith("--pattern="):
                    return arg.split("=", 1)[1] or None
                elif arg.startswith("-p") and len(arg) > 2:
                    return arg[2:]
            return None
    return None


def _relocate_full_suite_commands(
    nodes: list[PlanNode],
) -> list[dict[str, Any]]:
    """Move mid-plan full-suite node commands onto tests_pass criteria.

    The deterministic inverse of _suite_placement_errors
    (2026-12-15), of the same family as cycle 12's cheap
    relocation: that rule names the suite's sound placements and
    rejects the mid-plan command form; this transform performs
    the move to a sound placement in code instead of spending a
    repair round asking the model for a mechanical relocation —
    at temperature 0 the ask is answered with the same emission
    (product test 4, 2026-12-15: six runs, one rejection class,
    this one, after every field-presence class was closed).

    A node is relocated only when the placement rule would
    reject it for its own command — bash/shell_exec claw, the
    command runs the full suite (the executor's
    _command_runs_full_suite, the codebase's one definition of
    a suite run), no model-supplied "suite_justification", and
    not the plan's final gate node — and only when the move is
    lossless: the command holds exactly one suite segment, and
    the segments around it (the model's own words, separators
    preserved) survive as the node's command. A command that is
    nothing but the suite run has no remainder to keep, and a
    command with several suite segments has no single suite to
    name: both keep today's rejection, byte-unchanged.

    The move: the suite segment leaves the command; a
    tests_pass criterion naming the suite the segment ran (see
    _suite_segment_suite_name) joins the node's criteria — the
    canonical cycle-9 verification shape the placement rule
    explicitly exempts, measured through measure's own budget;
    and the node is stamped (SUITE_RELOCATED_INPUT_KEY) with
    that suite, so the criterion crediting rule can see the
    suite was named by this node's own command before the
    rewrite. The system never writes a "suite_justification":
    inventing the model's reason would be a fib, not a
    completion. Every relocation is returned as a record — the
    transform is recorded, never silent.
    """
    relocations: list[dict[str, Any]] = []
    for node in nodes:
        if (node.assigned_claw or "") not in ("bash", "shell_exec"):
            continue
        inputs = node.inputs
        if not isinstance(inputs, dict):
            continue
        command_key = "command" if inputs.get("command") else "cmd"
        command = inputs.get(command_key)
        if not isinstance(command, str) or not _command_runs_full_suite(
            command
        ):
            continue
        justification = inputs.get("suite_justification")
        if isinstance(justification, str) and justification.strip():
            continue
        if _is_gate_node(node, nodes):
            continue
        parts = re.split(r"(&&|\|\||;)", command)
        segments = parts[0::2]
        separators = parts[1::2]
        suite_indexes = [
            index
            for index, segment in enumerate(segments)
            if _command_runs_full_suite(segment)
        ]
        if len(suite_indexes) != 1:
            continue
        suite_index = suite_indexes[0]
        suite = _suite_segment_suite_name(segments[suite_index])
        if suite is None:
            continue
        pattern = _suite_segment_pattern(segments[suite_index])
        kept = [
            (index, segment)
            for index, segment in enumerate(segments)
            if index != suite_index and segment.strip()
        ]
        if not kept:
            continue
        remaining = kept[0][1]
        for index, segment in kept[1:]:
            remaining += separators[index - 1] + segment
        remaining = remaining.strip()
        if not remaining:
            continue
        inputs[command_key] = remaining
        inputs[SUITE_RELOCATED_INPUT_KEY] = suite
        criteria = list(node.criteria or [])
        existing = next(
            (
                criterion
                for criterion in criteria
                if isinstance(criterion, dict)
                and criterion.get("type") == CRITERION_TESTS_PASS
                and criterion.get("suite") == suite
            ),
            None,
        )
        if existing is None:
            criterion: dict[str, Any] = {
                "type": CRITERION_TESTS_PASS,
                "suite": suite,
            }
            if pattern:
                criterion["pattern"] = pattern
            criteria.append(criterion)
            node.criteria = criteria
        elif pattern and not existing.get("pattern"):
            existing["pattern"] = pattern
            node.criteria = criteria
        record: dict[str, Any] = {
            "node": node.id,
            "from_command": command,
            "suite": suite,
            "remaining_command": remaining,
        }
        if pattern:
            record["pattern"] = pattern
        relocations.append(record)
    return relocations


def _plan_targeted_test_command(
    nodes: list[PlanNode], exclude_id: str, position: int
) -> str | None:
    """The plan's own targeted test command, nearest to ``position``.

    A targeted test command is a bash/shell_exec node's own command
    that runs tests but does NOT run the full suite (the executor's
    _command_runs_full_suite is the one definition): a scoped
    unittest module run or a scoped pytest target, in the plan's
    own words. The replan suite rewrite below may only reuse a
    command the plan itself already carries -- it invents no
    module name, because an invented unittest target is exactly
    the grounding failure the command-repair builds measured.
    """
    candidates: list[tuple[int, str]] = []
    for index, other in enumerate(nodes):
        if other.id == exclude_id:
            continue
        if (other.assigned_claw or "") not in ("bash", "shell_exec"):
            continue
        inputs = other.inputs
        if not isinstance(inputs, dict):
            continue
        command = inputs.get("command") or inputs.get("cmd")
        if not isinstance(command, str) or not command.strip():
            continue
        if _command_runs_full_suite(command):
            continue
        if "unittest" not in command and "pytest" not in command:
            continue
        candidates.append((index, command))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (abs(item[0] - position), item[0]))
    return candidates[0][1]


def _relocate_replan_suite_commands(
    nodes: list[PlanNode],
) -> list[dict[str, Any]]:
    """Deterministic suite relocation at replan emission time.

    Combined-smoke diagnosis (2026-12-20, runs 46/47 at 2e9582b):
    suite_placement sat in 25/27 rejected replan attempts and was
    the terminal/downstream cause of most branch deaths. The
    replan skeleton carries no depends_on at all, so a pure
    full-suite node is never the gate _is_gate_node requires, and
    the existing transforms cannot reach it: _relocate_full_suite_
    commands is full-plan opt-in only and needs a non-suite
    remainder, and _complete_suite_gate_depends_on judges only a
    sole-rejection delta. This transform runs at EMISSION time in
    the planner's replan path (parse_planner_response with
    replan_skeleton=True), before the validators judge the
    attempt, and converts the shape instead of emitting it to be
    rejected:

    - A pure full-suite command on the plan's FINAL node is moved
      to the single final gate position: its depends_on becomes
      every write node in the plan (plan order, existing entries
      kept first) -- the exact ancestry _is_gate_node tests. The
      command itself is preserved verbatim.
    - A pure full-suite command on a NON-final node is rewritten
      in place to the targeted module test command for the module
      the plan itself targets -- the plan's own nearest targeted
      test command (see _plan_targeted_test_command), preserving
      this node's own leading ``cd <dir> &&`` prefix when the
      targeted command carries none. When the plan carries no
      targeted test command, no module can be named honestly and
      the node keeps today's rejection, byte-unchanged.

    Every other shape stands unchanged: a gate node, a justified
    suite command, a non-suite command, and a compound command
    (the existing _relocate_full_suite_commands family, not this
    seam). The system never writes a suite_justification. Every
    relocation is returned as a record -- recorded, never silent.
    """
    relocations: list[dict[str, Any]] = []
    write_ids = [
        node.id for node in nodes if _node_written_paths(node)
    ]
    last_index = len(nodes) - 1
    for position, node in enumerate(nodes):
        if (node.assigned_claw or "") not in ("bash", "shell_exec"):
            continue
        inputs = node.inputs
        if not isinstance(inputs, dict):
            continue
        command_key = "command" if inputs.get("command") else "cmd"
        command = inputs.get(command_key)
        if not isinstance(command, str) or not _command_runs_full_suite(
            command
        ):
            continue
        justification = inputs.get("suite_justification")
        if isinstance(justification, str) and justification.strip():
            continue
        if _is_gate_node(node, nodes):
            continue
        if not _is_pure_full_suite_command(command):
            continue
        if position == last_index:
            completed = list(node.depends_on or [])
            for write_id in write_ids:
                if write_id != node.id and write_id not in completed:
                    completed.append(write_id)
            if not completed or completed == list(node.depends_on or []):
                continue
            node.depends_on = completed
            relocations.append(
                {
                    "node": node.id,
                    "from_command": command,
                    "relocated_to": "final_gate",
                    "depends_on": list(completed),
                }
            )
            continue
        targeted = _plan_targeted_test_command(nodes, node.id, position)
        if targeted is None:
            continue
        rewritten = targeted
        cd_match = re.match(
            r"\s*(cd\s+(?:'[^']+'|\"[^\"]+\"|\S+)\s*&&\s*)",
            command,
        )
        if cd_match and not targeted.lstrip().startswith("cd "):
            rewritten = cd_match.group(1) + targeted
        if rewritten == command:
            continue
        inputs[command_key] = rewritten
        relocations.append(
            {
                "node": node.id,
                "from_command": command,
                "relocated_to": "targeted_test",
                "targeted_command": rewritten,
            }
        )
    return relocations


def _dict_node_written_paths(node: dict[str, Any]) -> set[str]:
    """Written paths of a raw node dict, by _node_written_paths' rule.

    The delta caller works on raw node dicts (a rejected candidate
    never survived parse, so no PlanNodes exist); this adapter
    judges a dict through the one write computation the validators
    use, by way of a minimal PlanNode carrying only the fields
    that computation reads. A dict too malformed to judge writes
    nothing.
    """
    if not isinstance(node, dict):
        return set()
    inputs = node.get("inputs")
    outputs = node.get("outputs")
    try:
        view = PlanNode(
            id=str(node.get("id") or "node"),
            objective=str(node.get("objective") or "objective"),
            assigned_claw=str(node.get("assigned_claw") or ""),
            inputs=inputs if isinstance(inputs, dict) else {},
            outputs=(
                [str(item) for item in outputs]
                if isinstance(outputs, list)
                else []
            ),
        )
    except Exception:
        return set()
    return _node_written_paths(view)


def _is_pure_full_suite_command(command: Any) -> bool:
    """True when a command is nothing but one full-suite run.

    The _relocate_full_suite_commands docstring's bare case: the
    command holds exactly one shell segment and that segment runs
    the full suite (the executor's _command_runs_full_suite), so
    there is no remainder to keep and no targeted part to preserve.
    A sole leading ``cd <dir> &&`` segment counts as a prefix on
    that one segment, not as a second segment (the measured replan
    shape, 2026-12-19); every other compound stays excluded.
    """
    if not isinstance(command, str) or not command.strip():
        return False
    segments = [
        segment
        for segment in re.split(r"(&&|\|\||;)", command)[0::2]
        if segment.strip()
    ]
    if len(segments) == 1:
        return _command_runs_full_suite(command)
    if len(segments) == 2:
        # Measured replan shape (suite-placement smoke diagnosis,
        # 2026-12-19): the replan skeleton prefixes the suite run
        # with a sole leading ``cd <worktree> &&`` segment. That cd
        # is a prefix, not a second command: strip it and judge the
        # remainder by the same one-segment rule. The join must be
        # ``&&`` and the first segment must be nothing but the cd;
        # any other compound (a non-cd first segment, a ``||``/``;``
        # join, or a remainder that is not itself a pure full-suite
        # run) stays excluded, exactly as before.
        cd_match = re.match(
            r"\s*cd\s+(?:'[^']+'|\"[^\"]+\"|\S+)\s*&&\s*(.+)$",
            command,
            flags=re.DOTALL,
        )
        if cd_match is None:
            return False
        remainder = cd_match.group(1).strip()
        if re.search(r"&&|\|\||;", remainder):
            return False
        return _command_runs_full_suite(remainder)
    return False


def _complete_suite_gate_depends_on(
    nodes: list[dict[str, Any]],
    error_records: Collection,
) -> list[dict[str, Any]]:
    """Deterministically complete a sole suite_placement delta.

    Suite-placement delta completion (2026-12-19, runner-aware
    re-price diagnosis Q3/Q5): at 4c0920b, Task B runs 16/17
    stalled deterministically -- s22's skeleton carries no
    depends_on on any node, step_6's pure full-suite command is
    rejected by _suite_placement_errors because _is_gate_node
    requires transitive depends_on over every write node, and the
    delta frontier's only fillable field (step_6's command) is
    refilled byte-identically, so a materially identical delta is
    guaranteed and the stall detector fires (delta accounting
    2/2/0/2 per run, revalidation_failed 100%, class
    suite_placement). This completion is the deterministic
    inverse for exactly that shape, of the same family as
    _relocate_full_suite_commands: when the candidate's SOLE
    rejection is suite_placement on a bash/shell_exec node whose
    own command is a pure full-suite run, set that node's
    depends_on to every write-node id in the candidate (candidate
    order) -- the exact ancestry _is_gate_node tests -- instead of
    leaving the merged delta to re-fail on a field no delta reply
    was ever going to change.

    Every other shape stands unchanged and returns no records: a
    multi-error rejection, a non-suite_placement rejection, a
    suite run carried by a criterion command or mixed into a
    longer command, a node already carrying a
    suite_justification, a candidate with no write nodes, and a
    flagged node some write node already depends on (completing
    it would close a cycle and the node would still not be the
    gate -- the rejection stands for the model to repair). The
    system never writes a suite_justification: inventing the
    model's reason would be a fib, not a completion. Mutates the
    flagged dict in place and returns one record per completion,
    so the transform is recorded, never silent. The caller gates
    this behind FREETALON_LOCALIZED_RECOVERY_ENABLED (the delta
    path itself only exists flag-on); flag off, nothing consults
    it.
    """
    records = list(error_records or [])
    if len(records) != 1:
        return []
    record = records[0]
    if isinstance(record, dict):
        code = record.get("code")
        node_id = record.get("node_id")
        message = record.get("message")
    else:
        code = getattr(record, "code", None)
        node_id = getattr(record, "node_id", None)
        message = getattr(record, "message", "")
    if code != "suite_placement":
        return []
    if not node_id:
        node_id = validator_node_id_from_message(str(message or ""))
    if not node_id:
        return []
    target: dict[str, Any] | None = None
    for node in nodes or []:
        if isinstance(node, dict) and str(node.get("id")) == str(node_id):
            target = node
            break
    if target is None:
        return []
    if (target.get("assigned_claw") or "") not in ("bash", "shell_exec"):
        return []
    inputs = target.get("inputs")
    if not isinstance(inputs, dict):
        return []
    justification = inputs.get("suite_justification")
    if isinstance(justification, str) and justification.strip():
        return []
    command = inputs.get("command") or inputs.get("cmd")
    if not _is_pure_full_suite_command(command):
        return []
    write_ids = [
        str(node.get("id"))
        for node in nodes
        if isinstance(node, dict)
        and node.get("id") is not None
        and str(node.get("id")) != str(node_id)
        and _dict_node_written_paths(node)
    ]
    if not write_ids:
        return []
    # _is_gate_node's second condition: no write node may depend
    # (transitively) on the flagged node -- completing its
    # depends_on cannot change that, so such a shape stands.
    by_id = {
        str(node.get("id")): node
        for node in nodes
        if isinstance(node, dict) and node.get("id") is not None
    }

    def _dict_ancestors(node: dict[str, Any]) -> set[str]:
        ancestors: set[str] = set()
        stack = list(node.get("depends_on") or [])
        while stack:
            current = str(stack.pop())
            if current in ancestors:
                continue
            ancestors.add(current)
            parent = by_id.get(current)
            if parent is not None:
                stack.extend(parent.get("depends_on") or [])
        return ancestors

    if any(
        str(node_id) in _dict_ancestors(by_id[write_id])
        for write_id in write_ids
    ):
        return []
    existing = target.get("depends_on")
    completed = list(existing) if isinstance(existing, list) else []
    for write_id in write_ids:
        if write_id not in completed:
            completed.append(write_id)
    if isinstance(existing, list) and completed == existing:
        return []
    target["depends_on"] = completed
    return [
        {
            "node": str(node_id),
            "depends_on": list(completed),
            "command": command,
        }
    ]


_UNITTEST_MODULE_MESSAGE_RE = re.compile(r'no module "([^"]+)" exists')


_UNITTEST_MODULE_STEERING_RE = re.compile(
    r'the plan\'s own test file is run as "python -m unittest ([^"]+)"'
)


def _dict_node_plan_view(node: dict[str, Any]) -> PlanNode | None:
    """A raw node dict as the minimal PlanNode the validators judge.

    The delta caller works on raw node dicts (a rejected candidate
    never survived parse, so no PlanNodes exist); this adapter
    builds the view _node_write_target reads -- the same fields
    _dict_node_written_paths builds for _node_written_paths. A
    dict too malformed to judge views as None and writes nothing.
    """
    if not isinstance(node, dict):
        return None
    inputs = node.get("inputs")
    outputs = node.get("outputs")
    try:
        return PlanNode(
            id=str(node.get("id") or "node"),
            objective=str(node.get("objective") or "objective"),
            assigned_claw=str(node.get("assigned_claw") or ""),
            inputs=inputs if isinstance(inputs, dict) else {},
            outputs=(
                [str(item) for item in outputs]
                if isinstance(outputs, list)
                else []
            ),
        )
    except Exception:
        return None


def _rewrite_unittest_module_arg(
    command: str, bad_module: str, replacement: str
) -> str | None:
    """A command with one unittest module argument rewritten.

    Only the argument tokens of ``-m unittest`` invocations are
    eligible, judged exactly as _unittest_module_args judges them
    (valueless flags skipped, ``-k``'s value skipped, a relative
    path-style argument judged in dotted form); every token whose
    judged form is ``bad_module`` is replaced by ``replacement``
    in dotted form. Segments the rewrite does not touch survive
    byte-identically, separators included; a touched segment is
    rebuilt from its tokens. Returns None when no invocation in
    the command names the bad module -- the caller then leaves
    the command byte-unchanged.
    """
    parts = re.split(r"(&&|\|\||;)", command)
    segments = parts[0::2]
    separators = parts[1::2]
    rewritten_segments: list[str] = []
    replacements = 0
    for segment in segments:
        try:
            tokens = shlex.split(segment)
        except ValueError:
            rewritten_segments.append(segment)
            continue
        changed = False
        for pos, token in enumerate(tokens):
            if token != "unittest" or pos == 0 or tokens[pos - 1] != "-m":
                continue
            rest = tokens[pos + 1 :]
            if rest and rest[0] == "discover":
                break
            skip_next = False
            for offset, arg in enumerate(rest):
                if skip_next:
                    skip_next = False
                    continue
                if arg in _UNITTEST_VALUE_FLAGS:
                    skip_next = True
                    continue
                if arg.startswith("-"):
                    continue
                judged = arg
                if "/" in arg:
                    if arg.startswith("/") or not arg.endswith(".py"):
                        continue
                    judged = (
                        arg.removeprefix("./")
                        .removesuffix(".py")
                        .replace("/", ".")
                    )
                if judged == bad_module:
                    tokens[pos + 1 + offset] = replacement
                    replacements += 1
                    changed = True
            break
        rewritten_segments.append(
            shlex.join(tokens) if changed else segment
        )
    if not replacements:
        return None
    result = rewritten_segments[0]
    for index, segment in enumerate(rewritten_segments[1:]):
        result += separators[index] + segment
    return result


def _unittest_module_stem_pair(bad_module: str, candidate: str) -> bool:
    """True when a bad module and a grounded test module stem-pair.

    W3-S1 (2026-12-29): the invented modules in the H3 draws are
    convention guesses whose distinguishing stem survives in the
    grounded module's name -- ``freetalon.usageledger.test_store``
    pairs with ``tests.test_usageledger_store`` because the token
    sequence of one stem (``test_`` stripped) occurs contiguously
    in the other's (``store`` in ``usageledger_store``; the
    run-104 shape is the mirror image, ``change_request`` in
    ``notes_change_request``). Exact stem equality pairs too.
    Anything weaker (a shared substring without a token boundary)
    does not pair.
    """
    bad_stem = bad_module.rsplit(".", 1)[-1]
    if bad_stem in ("tests", "test"):
        # H4-D3 (2026-12-31, draw-2 p2): the invented module ends
        # in a bare package segment -- ``freetalon.vinylshelf.tests``
        # names no test file at all; the distinguishing stem is
        # the package segment BEFORE it (``vinylshelf``), which
        # the grounded module's stem carries
        # (``tests.test_vinylshelf``). Pair on that segment
        # instead; a lone ``tests`` with no package segment
        # before it pairs with nothing.
        parts = bad_module.split(".")
        if len(parts) < 2:
            return False
        bad_stem = parts[-2]
    cand_stem = candidate.rsplit(".", 1)[-1]
    if bad_stem == cand_stem:
        return True
    bad_tokens = (
        bad_stem[len("test_"):].split("_")
        if bad_stem.startswith("test_")
        else bad_stem.split("_")
    )
    cand_tokens = (
        cand_stem[len("test_"):].split("_")
        if cand_stem.startswith("test_")
        else cand_stem.split("_")
    )
    bad_tokens = [t for t in bad_tokens if t]
    cand_tokens = [t for t in cand_tokens if t]
    if not bad_tokens or not cand_tokens:
        return False
    shorter, longer = (
        (bad_tokens, cand_tokens)
        if len(bad_tokens) <= len(cand_tokens)
        else (cand_tokens, bad_tokens)
    )
    span = len(shorter)
    return any(
        longer[i : i + span] == shorter
        for i in range(len(longer) - span + 1)
    )


_CLAUSE_COVERAGE_CLAUSE_RE = re.compile(
    r"(?:open contract clause|contract clause) (\S+) \("
)


def _probe_gated_verifies_targets(
    messages: list[str],
    clauses: Collection | None,
) -> list[str] | None:
    """Clause ids a mixed rejection's clause_coverage half may complete.

    FIX 317-A (2027-01-01, run-317 diagnosis): the clause_coverage
    companion of a mixed (unittest_module + clause_coverage)
    rejection is completable only when EVERY such record is the
    verifies-missing error for a PROBE-GATED clause -- the one
    coverage shape whose correction the validator itself fully
    specifies (the clause id, its probe-gated status, and the
    instruction to declare "verifies" on the re-checking node).
    A record qualifies when its message names the clause, states
    that no node verifies it, and the clause is probe-gated:
    judged against the frozen list when the caller supplies it
    (_clause_has_probes), otherwise by the validator's own
    PROBE-GATED marker in the delta error text. Any other
    clause_coverage record -- an implements-missing error, an
    unknown or malformed declaration, a non-probe-gated clause --
    returns None and the whole mixed completion refuses.
    Returns the deduped clause ids in record order.
    """
    by_id: dict[str, Any] = {}
    if clauses:
        for clause in clauses:
            if isinstance(clause, dict) and clause.get("id"):
                by_id[str(clause["id"])] = clause
    targets: list[str] = []
    for message in messages:
        match = _CLAUSE_COVERAGE_CLAUSE_RE.search(message)
        if match is None:
            return None
        clause_id = match.group(1)
        if (
            "is not verified by any node" not in message
            and "has no verification node" not in message
        ):
            return None
        if clauses is not None:
            clause = by_id.get(clause_id)
            if clause is None or not _clause_has_probes(clause):
                return None
        elif "PROBE-GATED" not in message:
            return None
        if clause_id not in targets:
            targets.append(clause_id)
    return targets


def _complete_unittest_module_delta(
    nodes: list[dict[str, Any]],
    error_records: Collection,
    repo_root: str | Path | None = None,
    index: Any | None = None,
    extra_written: Collection[str] | None = None,
    clauses: Collection | None = None,
) -> list[dict[str, Any]]:
    """Deterministically complete unittest_module rejections.

    Unittest-module completion (2026-12-23, run-104 diagnosis;
    generalized by W3-S1, 2026-12-29, from the H3 diagnosis):
    when a candidate's rejections are ALL unittest_module and
    every bad module argument pairs uniquely -- by stem, see
    _unittest_module_stem_pair -- with exactly one grounded test
    module (a declared test_*.py write, an accumulated write
    passed as extra_written, or a test_*.py file already in the
    worktree tree under tests/ or the root) that resolves, rewrite
    every bad argument to its paired replacement instead of
    leaving the model to refill it byte-identically. The original
    sole-error / exactly-one-module / exactly-one-replacement
    conditions are dropped for this code only: h3-t1 draw 1
    carried 2 bad modules and 2 grounded replacements in a full
    re-plan skeleton and the old shape fired 0 times in all 6
    H3 draws.

    H4-R2 exception (2026-12-31, draw-3 p1): a candidate with
    >=2 bad modules that are invented siblings (same first two
    dotted segments, outside the tests/test roots) whose
    rejection messages ALL name the same grounded replacement
    module (the validator's singular steering form) completes
    every bad module to that named module -- stem pairing is
    not consulted and the shared claim is the point. Named
    replacements that disagree, a bad module with no named
    replacement, or non-sibling bad modules keep the discipline
    below (the pinned W3-S1 reuse refusal included).

    FIX 317-A generalization (2027-01-01, run-317 diagnosis):
    a clause_coverage rejection may now stand alongside, when
    every such record is the verifies-missing error for a
    PROBE-GATED clause (see _probe_gated_verifies_targets) --
    run 317's re-plans carried exactly that pair, the
    all-or-nothing rule below refused the module rewrite over
    the companion, and the model re-emitted the identical delta
    into the stall detector. The completion then performs BOTH
    halves in one pass: the module rewrite, and the insertion of
    the missing "verifies" declaration for the probe-gated
    clause onto each node whose command was rewritten (the
    re-checking node the validator's own text names). One
    verifies-insertion record per (node, clause) is returned
    alongside the module records. Non-probe-gated coverage
    rejections, implements-missing companions, and every other
    mixed shape keep the refusal below.

    Every other shape stands unchanged and returns no records:
    any non-unittest_module rejection alongside, a bad module
    with zero or several stem-paired replacements, one grounded
    module pairing with two different bad modules, a named module
    that is not among the flagged node's own-command arguments
    (a criterion command's module, a discovery start directory),
    and a command that already names the grounded module. The
    rewrite is all-or-nothing across the candidate: a partially
    grounded candidate is never half-rewritten. Mutates the
    flagged dicts in place only after every rewrite is computed,
    and returns one record per completed module, so the transform
    is recorded, never silent. Callers: the delta merge path and
    the whole-plan consultations in _call_llm_with_repair (the
    re-plan skeleton since 2026-12-23, the initial planning call
    since H4-D3, 2026-12-31), under their existing flag
    discipline.
    """
    records = list(error_records or [])
    if not records:
        return []
    # Group the records by flagged node, deduping records that
    # name the same bad module for the same node. FIX 317-A:
    # clause_coverage records are set aside, not refused on
    # sight -- they are judged as a set by
    # _probe_gated_verifies_targets below, and any one of them
    # outside the probe-gated verifies-missing shape refuses
    # the whole completion exactly as before.
    grouped: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    clause_messages: list[str] = []
    for record in records:
        if isinstance(record, dict):
            code = record.get("code")
            node_id = record.get("node_id")
            message = record.get("message")
        else:
            code = getattr(record, "code", None)
            node_id = getattr(record, "node_id", None)
            message = getattr(record, "message", "")
        if code == "clause_coverage":
            clause_messages.append(str(message or ""))
            continue
        if code != "unittest_module":
            return []
        message_text = str(message or "")
        if "unittest discover" in message_text:
            # A discovery start directory names no module argument
            # to rewrite; this completion does not touch it.
            return []
        if not node_id:
            node_id = validator_node_id_from_message(message_text)
        if not node_id:
            return []
        key = str(node_id)
        if key not in grouped:
            grouped[key] = {
                "named": set(),
                "saw_named": False,
                "steered": {},
            }
            order.append(key)
        named = _UNITTEST_MODULE_MESSAGE_RE.search(message_text)
        if named:
            grouped[key]["named"].add(named.group(1))
            grouped[key]["saw_named"] = True
            steered = _UNITTEST_MODULE_STEERING_RE.search(message_text)
            if steered:
                grouped[key]["steered"].setdefault(
                    named.group(1), set()
                ).add(steered.group(1))
    # FIX 317-A: the mixed pair completes only when a module
    # rewrite exists to carry the verifies insertion (the
    # re-checking node is the rewritten node) and every
    # clause_coverage companion is a probe-gated
    # verifies-missing error. A pure clause_coverage rejection
    # has no carrier node and keeps the old refusal.
    verifies_targets: list[str] = []
    if clause_messages:
        if not grouped:
            return []
        judged_targets = _probe_gated_verifies_targets(
            clause_messages, clauses
        )
        if not judged_targets:
            return []
        verifies_targets = judged_targets
    root = index.root if index is not None else resolve_repo_root(repo_root)
    if root is None:
        return []
    root_path = Path(root)
    declared: set[str] = set()
    for node in nodes or []:
        view = _dict_node_plan_view(node)
        if view is None:
            continue
        write_target = _node_write_target(view)
        if write_target:
            declared.add(_declared_rel_path(write_target, root_path))
    for path in extra_written or ():
        if isinstance(path, str) and path:
            declared.add(_declared_rel_path(path, root_path))
    declared_dirs = _declared_dirs_for(declared)
    # Grounded replacements: declared test modules that resolve
    # (the validator's own steering computation), plus test
    # modules already in the worktree tree under tests/ or the
    # root -- the re-plan fragment case, where the test file was
    # written by an earlier plan version and now exists on disk.
    candidate_set: set[str] = set()
    for path in declared:
        if path.rsplit("/", 1)[-1].startswith("test_"):
            dotted = _dotted_module_for_path(path)
            if dotted and _module_resolves(
                dotted, root_path, declared, declared_dirs
            ):
                candidate_set.add(dotted)
    if root_path.is_dir():
        disk_paths: list[Path] = []
        tests_dir = root_path / "tests"
        if tests_dir.is_dir():
            disk_paths.extend(sorted(tests_dir.glob("test_*.py")))
        disk_paths.extend(sorted(root_path.glob("test_*.py")))
        for disk_path in disk_paths:
            dotted = _dotted_module_for_path(
                disk_path.relative_to(root_path).as_posix()
            )
            if dotted:
                candidate_set.add(dotted)
    candidates = sorted(candidate_set)
    if not candidates:
        return []
    # Per-node bad modules, from each flagged node's OWN command.
    per_node: list[dict[str, Any]] = []
    for key in order:
        target: dict[str, Any] | None = None
        for node in nodes or []:
            if isinstance(node, dict) and str(node.get("id")) == key:
                target = node
                break
        if target is None:
            return []
        if (target.get("assigned_claw") or "") not in ("bash", "shell_exec"):
            return []
        inputs = target.get("inputs")
        if not isinstance(inputs, dict):
            return []
        command_key = "command" if inputs.get("command") else "cmd"
        command = inputs.get(command_key)
        if not isinstance(command, str) or not command.strip():
            return []
        bad_modules = {
            module
            for module in _unittest_module_args(command)
            if not _module_resolves(
                module, root_path, declared, declared_dirs
            )
        }
        named = grouped[key]["named"]
        if grouped[key]["saw_named"]:
            # Only the modules the rejection named are this
            # completion's business; a record whose named module
            # is no longer among the command's unresolvable
            # arguments is stale for this command.
            if not named <= bad_modules:
                return []
            bad_modules = set(named)
        if not bad_modules:
            return []
        per_node.append(
            {
                "node_id": key,
                "target": target,
                "inputs": inputs,
                "command_key": command_key,
                "command": command,
                "bad_modules": sorted(bad_modules),
            }
        )
    # H4-R2 (2026-12-31, draw-3 p1): multi-candidate completion
    # on the validator's own named replacement. p1's re-plans
    # each emitted TWO invented verifier modules at once
    # (freetalon.orchardcrates.test_orchardcrates +
    # freetalon.orchardcrates.test_change_request); one of them
    # does not stem-pair with the grounded module and the
    # stem-pairing discipline below refuses any grounded module
    # claimed by two bad modules, so every re-plan was rejected
    # whole and the budget exhausted over a grader-clean tree --
    # while the rejection messages themselves named the SAME
    # grounded replacement (tests.test_orchardcrates_change) for
    # both bad modules. When the candidate carries >=2 bad
    # modules, every bad module's rejection names exactly one
    # replacement, all naming the same grounded module, and the
    # bad modules are invented siblings -- they share their
    # first two dotted segments (freetalon.orchardcrates.*),
    # the package whose tests the model was guessing at --
    # complete every bad module to that named module. The
    # sibling scope is what keeps the W3-S1 claimed-module
    # refusal intact for its pinned shape (a package module and
    # a tests-root module converging on one candidate are NOT
    # siblings: tests.test_store may be a different suite's
    # near-miss, not another guess at the same package's tests).
    # When the named replacements disagree, any bad module
    # carries no named replacement, or the bad modules are not
    # siblings, fall through to the stem-pairing discipline
    # unchanged (which refuses this shape whole).
    pairing: dict[str, str] = {}
    all_bad = sorted(
        {module for entry in per_node for module in entry["bad_modules"]}
    )
    named_pairing: dict[str, str] | None = None
    if len(all_bad) >= 2:
        named_targets: set[str] = set()
        all_named = True
        for entry in per_node:
            steered = grouped[entry["node_id"]].get("steered", {})
            for bad_module in entry["bad_modules"]:
                targets = steered.get(bad_module) or set()
                if len(targets) != 1:
                    all_named = False
                    break
                named_targets |= targets
            if not all_named:
                break
        prefixes = {
            ".".join(module.split(".")[:2]) for module in all_bad
        }
        siblings = len(prefixes) == 1 and not next(iter(prefixes)).split(
            "."
        )[0] in ("tests", "test")
        if all_named and siblings and len(named_targets) == 1:
            (only_target,) = tuple(named_targets)
            if only_target in candidates and only_target not in all_bad:
                named_pairing = {
                    bad_module: only_target for bad_module in all_bad
                }
    if named_pairing is not None:
        pairing = named_pairing
    else:
        # Unique stem pairing across the whole candidate: every
        # bad module pairs with exactly one grounded module, and
        # no grounded module is claimed by two different bad
        # modules.
        claimed: dict[str, str] = {}
        for entry in per_node:
            for bad_module in entry["bad_modules"]:
                paired = [
                    cand
                    for cand in candidates
                    if cand != bad_module
                    and _unittest_module_stem_pair(bad_module, cand)
                ]
                if len(paired) != 1:
                    return []
                replacement = paired[0]
                if claimed.get(replacement, bad_module) != bad_module:
                    return []
                claimed[replacement] = bad_module
                pairing[bad_module] = replacement
    # Compute every rewrite before mutating anything.
    completions: list[dict[str, Any]] = []
    for entry in per_node:
        rewritten = entry["command"]
        for bad_module in entry["bad_modules"]:
            replacement = pairing[bad_module]
            next_text = _rewrite_unittest_module_arg(
                rewritten, bad_module, replacement
            )
            if next_text is None or next_text == rewritten:
                return []
            completions.append(
                {
                    "node": entry["node_id"],
                    "from_command": entry["command"],
                    "module": bad_module,
                    "replacement": replacement,
                    "command": next_text,
                }
            )
            rewritten = next_text
        entry["rewritten"] = rewritten
    # FIX 317-A: plan the verifies insertions before mutating
    # anything, on the same all-or-nothing discipline as the
    # rewrites. Each insertion lands on a node whose command was
    # rewritten (the re-checking node). A flagged node whose
    # clause declaration is malformed (not an object, or a
    # verifies/implements value that is not a list of strings),
    # or that already declares the clause verified -- a stale
    # record for this candidate -- refuses the whole completion.
    verifies_insertions: list[dict[str, Any]] = []
    if verifies_targets:
        for entry in per_node:
            raw = entry["inputs"].get("clauses")
            if raw is None:
                existing_verifies: list[Any] = []
            elif isinstance(raw, dict):
                existing_verifies = raw.get("verifies") or []
                existing_implements = raw.get("implements") or []
                if not isinstance(
                    existing_implements, list
                ) or not isinstance(existing_verifies, list):
                    return []
            else:
                return []
            if any(
                not isinstance(item, str) for item in existing_verifies
            ):
                return []
            for clause_id in verifies_targets:
                if clause_id in existing_verifies:
                    return []
                verifies_insertions.append(
                    {"node": entry["node_id"], "clause": clause_id}
                )
    for entry in per_node:
        entry["inputs"][entry["command_key"]] = entry["rewritten"]
    # Each completion record's command is the node's final text.
    final_by_node = {
        entry["node_id"]: entry["rewritten"] for entry in per_node
    }
    for completion in completions:
        completion["command"] = final_by_node[completion["node"]]
    if verifies_insertions:
        additions: dict[str, list[str]] = {}
        for insertion in verifies_insertions:
            additions.setdefault(insertion["node"], []).append(
                insertion["clause"]
            )
        for entry in per_node:
            add = additions.get(entry["node_id"])
            if not add:
                continue
            inputs = entry["inputs"]
            raw = inputs.get("clauses")
            if raw is None:
                inputs["clauses"] = {
                    "implements": [],
                    "verifies": list(add),
                }
            else:
                raw["verifies"] = list(raw.get("verifies") or []) + add
        completions.extend(
            {
                "node": insertion["node"],
                "kind": "verifies_insertion",
                "clause": insertion["clause"],
            }
            for insertion in verifies_insertions
        )
    return completions


def _restamp_suite_relocations(
    nodes: list[PlanNode],
    prior_records: Collection[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Re-stamp nodes an earlier phase's parse relocated.

    The assembly parse in plan_task_intent re-judges the
    skeleton parse's accepted nodes from their serialized
    dicts; the raw strip at the top of parse removed the
    SUITE_RELOCATED_INPUT_KEY stamp along with every other
    system key, and the relocated command no longer runs the
    suite, so the relocation cannot re-derive itself. The
    caller supplies the skeleton parse's own relocation
    records (its plan metadata — system-computed, never model
    text); a node regains its stamp when it still carries the
    record's tests_pass criterion and its command no longer
    runs the suite. Returns the records actually re-stamped,
    so the assembly parse's metadata carries the same account.
    """
    by_id = {node.id: node for node in nodes}
    restamped: list[dict[str, Any]] = []
    for record in prior_records:
        if not isinstance(record, dict):
            continue
        node = by_id.get(record.get("node"))
        if node is None:
            continue
        suite = record.get("suite")
        if not isinstance(suite, str) or not suite:
            continue
        inputs = node.inputs
        if not isinstance(inputs, dict):
            continue
        command = inputs.get("command") or inputs.get("cmd")
        if isinstance(command, str) and _command_runs_full_suite(command):
            continue
        if not any(
            isinstance(criterion, dict)
            and criterion.get("type") == CRITERION_TESTS_PASS
            and criterion.get("suite") == suite
            for criterion in node.criteria or []
        ):
            continue
        inputs[SUITE_RELOCATED_INPUT_KEY] = suite
        restamped.append(dict(record))
    return restamped


def _redirected_target_text(
    target: str, rel: str, corrected_rel: str, root: Path
) -> str:
    """The corrected spelling of a write target, in its own style.

    A relative target stays relative; an absolute target under
    this checkout stays absolute under it; an absolute fixture
    target elsewhere (the CI case _repo_relative_target reads
    through its repo-relative tail) keeps its own prefix with
    only the repo-relative tail corrected.
    """
    if target == rel:
        return corrected_rel
    root_prefix = str(root) + "/"
    if target.startswith(root_prefix):
        return str(root / corrected_rel)
    if rel in target:
        return target.replace(rel, corrected_rel, 1)
    return corrected_rel


def _rewrite_node_target(
    node: PlanNode,
    target: str,
    rel: str,
    corrected_rel: str,
    corrected_target: str,
    root: Path,
) -> bool:
    """Rewrite one node's references to a redirected write target.

    Only the fields that name the target are touched: the write
    inputs themselves (scaffold file_path/path, bash
    command/cmd), the node's outputs, and criterion path/suite
    fields that name the same target. File content and every
    other field stay byte-identical -- the content is the model's
    payload, not a path the system may move.
    """
    changed = False

    def _fix(value: Any) -> Any:
        if not isinstance(value, str):
            return value
        fixed = value.replace(str(root / rel), str(root / corrected_rel))
        fixed = fixed.replace(rel, corrected_rel)
        return fixed

    inputs = node.inputs
    if isinstance(inputs, dict):
        for key in ("file_path", "path", "command", "cmd"):
            if key in inputs:
                fixed = _fix(inputs[key])
                if fixed != inputs[key]:
                    inputs[key] = fixed
                    changed = True
    if node.outputs:
        fixed_outputs = [_fix(entry) for entry in node.outputs]
        if fixed_outputs != list(node.outputs):
            node.outputs = fixed_outputs
            changed = True
    if node.criteria:
        for criterion in node.criteria:
            if not isinstance(criterion, dict):
                continue
            for key in ("path", "suite", "file_path"):
                if key in criterion:
                    fixed = _fix(criterion[key])
                    if fixed != criterion[key]:
                        criterion[key] = fixed
                        changed = True
    return changed


def _redirect_missing_directory_paths(
    nodes: list[PlanNode],
    repo_root: str | Path | None,
    index: Any | None = None,
) -> list[dict[str, Any]]:
    """Rewrite freetalon/tests/ write targets onto tests/.

    The deterministic inverse of the one missing_directory
    shape whose correction is unique (2026-12-16, QUEUE #177):
    _missing_directory_errors rejects a write to
    freetalon/tests/<name> -- a directory that does not exist --
    with a hint that already names the single correct location,
    the repo-root tests/ directory. At temperature 0 the repair
    loop re-emits the same path against that hint (9834dfc:
    missing_directory in 15 of 21 assembled-plan cycles, the
    step_3 path itself supplied by a pass-2 fill no phase
    re-checked). This transform performs the hinted move in
    code instead of spending a repair round on it.

    A target is redirected only when the validator would
    actually reject it for this shape: its repo-relative form
    is under freetalon/tests/, that directory does not exist,
    the plan itself does not create it (the validator's own
    mkdir crediting, mirrored here), and the corrected
    directory tests/ (or the corrected target's own parent
    under it) exists on disk -- the ground truth the move
    claims. A target whose corrected parent does not exist
    either keeps today's rejection: code does not invent a
    location. Every other missing-directory shape (a bash
    write into any other missing directory) likewise keeps
    today's rejection, because no unique correction exists.
    Every redirect is returned as a record -- the transform
    is recorded, never silent.
    """
    root = index.root if index is not None else resolve_repo_root(repo_root)
    created_by = _plan_created_directories(nodes, root)
    ancestors = _ancestor_node_ids(nodes)
    redirects: list[dict[str, Any]] = []
    for node in nodes:
        credited: set[str] = set()
        for ancestor in ancestors.get(node.id, set()):
            credited |= created_by.get(ancestor, set())
        credited |= created_by.get(node.id, set())
        for target in sorted(_node_written_paths(node)):
            rel = _repo_relative_target(target, root)
            if rel is None or not rel.startswith("freetalon/tests/"):
                continue
            if (root / Path(rel).parent).exists():
                continue
            if _directory_is_created(Path(rel).parent.as_posix(), credited):
                continue
            corrected_rel = "tests/" + rel[len("freetalon/tests/"):]
            if not (root / Path(corrected_rel).parent).exists():
                continue
            corrected_target = _redirected_target_text(
                target, rel, corrected_rel, root
            )
            if _rewrite_node_target(
                node, target, rel, corrected_rel, corrected_target, root
            ):
                redirects.append(
                    {
                        "node": node.id,
                        "from_path": target,
                        "to_path": corrected_target,
                    }
                )
    return redirects


_LITERAL_WRITE_RE = re.compile(
    r"^\s*(?P<verb>echo|printf)\s+(?P<body>" + _ECHO_BODY_PATTERN + r")\s*(?:>>|>)\s*(?P<target>\S+)",
    re.DOTALL,
)


_HEREDOC_RE = re.compile(
    r"^\s*cat\s*>>?\s*(?P<target>\S+)\s*<<-?\s*['\"]?(?P<marker>[A-Za-z_][A-Za-z0-9_]*)['\"]?",
    re.MULTILINE,
)


_STRIP_HEREDOC_RE = re.compile(
    r"cat\s*>>?\s*(?P<target>\S+)\s*<<-?\s*['\"]?(?P<marker>[A-Za-z_][A-Za-z0-9_]*)['\"]?"
)


def _strip_heredoc_bodies(command: str) -> str:
    """Remove heredoc bodies from a bash command, leaving the shell around them.

    A heredoc body is file content, not shell: its lines must not be
    tokenized by the glued-word checks or scanned for localhost ports.
    (Retry #3: a heredoc test file containing
    ``requests.get("http://localhost:8765/health")`` was rejected as
    glued words, because shlex turns the body line into a token
    containing "://" that does not start with "http://".) The head line
    (``cat > path <<'MARKER'``), the closing marker line, and any
    commands after the marker are kept and still validated.
    """
    out: list[str] = []
    rest = command
    while True:
        match = _STRIP_HEREDOC_RE.search(rest)
        if not match:
            out.append(rest)
            break
        out.append(rest[: match.end()])
        tail = rest[match.end() :]
        lines = tail.splitlines(keepends=True)
        marker = match.group("marker")
        marker_idx = next(
            (i for i, line in enumerate(lines) if line.strip() == marker), None
        )
        if marker_idx is None:
            # Unterminated heredoc: leave the rest as-is for validation.
            out.append(tail)
            break
        out.append(lines[0] if lines else "")
        out.append(lines[marker_idx])
        rest = "".join(lines[marker_idx + 1 :])
    return "".join(out)


def _quoted_segments(body: str) -> list[str]:
    """Quoted segments of a shell fragment, in order.

    Only quoted text can be a hardcoded answer: an unquoted word is a
    variable, a substitution, or a plain word, not a literal the model
    wrote. Single quotes nest double quotes and vice versa, so the scan
    pairs each opening quote with the next matching one.
    """
    segments: list[str] = []
    index = 0
    while index < len(body):
        quote = body[index]
        if quote == "'":
            # Single quotes have no escapes in shell: the next single
            # quote closes the segment.
            close = body.find(quote, index + 1)
            if close == -1:
                break
            segments.append(body[index + 1 : close])
            index = close + 1
        elif quote == '"':
            # Double quotes: a \" is an escaped quote, not the end of
            # the segment (and \\ escapes the backslash) — the old
            # next-quote pairing split a body like
            # "{\"status\": \"ok\"}" at the first escaped quote and
            # lost the write. The shell consumes those two escapes
            # itself, so the segment carries the unescaped character
            # (a JSON literal written this way becomes valid JSON);
            # every other backslash is the shell's literal text and
            # stays for the echo-escape interpreter downstream.
            chars: list[str] = []
            cursor = index + 1
            while cursor < len(body):
                ch = body[cursor]
                if (
                    ch == "\\"
                    and cursor + 1 < len(body)
                    and body[cursor + 1] in ('"', "\\")
                ):
                    chars.append(body[cursor + 1])
                    cursor += 2
                    continue
                if ch == '"':
                    break
                chars.append(ch)
                cursor += 1
            if cursor >= len(body):
                break
            segments.append("".join(chars))
            index = cursor + 1
        else:
            index += 1
    return segments


def _literal_write(command: str) -> tuple[str, str] | None:
    """If a bash command only writes a quoted literal to a file, return (path, literal).

    Matches ``echo '...' > path``, ``printf '...' > path`` (and ``>>``),
    and ``cat > path <<'MARKER'`` heredocs. Returns None when the command
    does anything else. This is a heuristic for the observed fake shapes,
    not a shell parser.
    """
    heredoc = _HEREDOC_RE.search(command)
    if heredoc:
        marker = heredoc.group("marker")
        lines = command[heredoc.end() :].splitlines()
        body: list[str] = []
        for line in lines:
            if line.strip() == marker:
                break
            body.append(line)
        # No closing marker: the shell reads to EOF and writes what it got
        # (retry #15 attempt 2), so the body is everything after the
        # heredoc line either way.
        return heredoc.group("target"), "\n".join(body)
    match = _LITERAL_WRITE_RE.match(command)
    if not match:
        return None
    segments = _quoted_segments(match.group("body"))
    if (
        match.group("verb") == "printf"
        and len(segments) > 1
        and "%" in segments[0]
    ):
        # printf's first argument is the FORMAT, not written content:
        # printf '%s' '<literal>' writes the argument. (A printf whose
        # format carries no directives, or that has no argument
        # segments, writes the format itself and keeps it.)
        segments = segments[1:]
    if not segments:
        return None
    return match.group("target"), " ".join(segments)


def _literal_is_answer(literal: str) -> bool:
    """True when a written literal is a hardcoded answer, not data.

    A JSON object/array literal (``{"health": "OK", ...}``) or a
    single-line string containing ``assert`` is the expected answer
    written out by hand.
    Plain text (``echo hello > out.txt``) is ordinary scratch output and
    is not flagged.
    """
    text = literal.strip()
    # A single-line assert sentence is the expected answer written out
    # by hand (retry #2: an assert sentence echoed into test.sh). A
    # multi-line literal containing "assert" is real code (a test file),
    # not an answer sentence - the JSON check below still catches a
    # multi-line fake JSON answer.
    if "assert" in text.lower() and "\n" not in text:
        return True
    try:
        parsed = json.loads(text)
    except (ValueError, TypeError):
        return False
    return isinstance(parsed, (dict, list))


def _same_path(left: str, right: str) -> bool:
    """True when two path spellings name the same file."""
    return left == right or left.endswith("/" + right) or right.endswith("/" + left)


_DICT_BINDING_RE = re.compile(
    r"[\"'](?P<key>[A-Za-z_][A-Za-z0-9_]*)[\"']\s*:\s*"
    r"(?P<value>true|false|null|True|False|None|-?\d+(?:\.\d+)?"
    r"|\"(?:[^\"\\]|\\.)*\"|'(?:[^'\\]|\\.)*')"
)


_DICT_SPAN_RE = re.compile(r"\{[^{}]*\}")


def _is_measured_key(key: str) -> bool:
    """True for keys that name a measured value, not static metadata.

    The /health contract reports whether Ollama is reachable and the
    GPU temperature — values that exist only by probing the service /
    reading the sensor. A status or a service name is static metadata
    the code may legitimately state as a constant; reachability and
    temperature cannot be stated, only measured.
    """
    lowered = key.lower()
    return (
        "reachable" in lowered
        or "temperature" in lowered
        or lowered == "temp"
        or lowered.endswith("_temp")
    )


def _hardcoded_measured_bindings(text: str) -> list[str]:
    """Constant bindings of measured keys inside dict literals in text.

    Scans flat {...} spans for key: constant pairs whose key names a
    measured value (see _is_measured_key) and returns them in the
    canonical '"key": value' spelling, so the rejection can name the
    exact fabricated values. A dict whose measured values are computed
    (a variable, a call) yields nothing — only constants are
    stand-ins. This is a heuristic for the observed fake shape
    (retry #25 attempt 3), not a Python parser.
    """
    bindings: list[str] = []
    for span in _DICT_SPAN_RE.findall(text):
        for match in _DICT_BINDING_RE.finditer(span):
            if not _is_measured_key(match.group("key")):
                continue
            rendered = f'"{match.group("key")}": {match.group("value")}'
            if rendered not in bindings:
                bindings.append(rendered)
    return bindings


def _grounded_move_sentence(
    route: str, module: str, api_port: int, handler: str | None = None
) -> str:
    """One sentence naming the valid move for a route goal.

    The sentence is the concrete form of the ROUTE GOAL shape: extend
    the serving module, write real tests, verify against the live API
    port. It is appended to the anti-fake rejection so the repair round
    is pointed TOWARD the real work, not just away from the fake.
    ``module`` is the absolute repo path of the serving module, so the
    model is never left guessing which directory the code lives in.
    ``handler`` is the repo index's description of the request handler
    that already serves the route ("the do_GET method of the Handler
    class (defined inside HiveAPIServer.start)"), when known: the move
    is then named as a branch on that handler, not just "extend the
    module" — the model otherwise reads "implement the endpoint" as
    "write a new app" and elaborates the wrong framework instead
    (retry #13: two Flask scaffolds, the second more elaborate than
    the first, both rejected by the framework rule).
    """
    if handler is not None:
        return (
            f"The grounded move is: extend {module} in place — add a "
            f"{route} branch to {handler}; write the tests (scaffold or "
            f"heredoc) and run them; start the API server from the repo "
            f"root with ./.venv/bin/python -m freetalon.cli start (stop a "
            f"stale server first with ./.venv/bin/python -m freetalon.cli "
            f"stop) and wait for it to answer; verify live with "
            f"curl http://localhost:{api_port}{route}."
        )
    return (
        f"The grounded move is: extend {module} (scaffold claw, or a bash "
        f"heredoc) to implement {route}; write the tests (scaffold or "
        f"heredoc) and run them; start the API server from the repo root "
        f"with ./.venv/bin/python -m freetalon.cli start (stop a stale "
        f"server first with ./.venv/bin/python -m freetalon.cli stop) and "
        f"wait for it to answer; verify live with "
        f"curl http://localhost:{api_port}{route}."
    )


def _bash_payload_standin_errors(
    node: PlanNode, command: str, grounded: str
) -> list[str]:
    """Stand-in shape 3: measured values hardcoded inside a bash payload.

    Retry #25 attempt 3 edited api.py with a sed -i whose replacement
    text inserted a status dict binding "ollama_reachable": True and
    "gpu_temp": "N/A" — the endpoint's measured values, asserted as
    constants inside a bash string. Shapes 1-2 never see it: the
    command is not a literal write, and the scaffold checks do not
    scan bash payloads. The payloads that write Python files — heredoc
    bodies and echo/printf contents (_bash_code_writes), and sed -i
    replacement texts (_sed_script_replacements) — are scanned for
    dict literals binding measured keys to constants
    (_hardcoded_measured_bindings). A payload that computes the values
    (a probe call, a variable) is untouched, and a payload that is
    itself a JSON literal is skipped: shapes 1-2 own that defect.
    """
    payloads: list[tuple[str, str]] = []
    for target, content, _is_append in _bash_code_writes(command):
        if Path(target).suffix.lower() != ".py":
            continue
        if _literal_is_answer(content):
            continue
        payloads.append((target, content))
    shell = _strip_heredoc_bodies(command)
    for script, target in _sed_in_place_edits(shell):
        if Path(target).suffix.lower() != ".py":
            continue
        for replacement in _sed_script_replacements(script):
            payloads.append((target, replacement))
    errors: list[str] = []
    seen: set[str] = set()
    for target, payload in payloads:
        if target in seen:
            continue
        bindings = _hardcoded_measured_bindings(payload)
        if not bindings:
            continue
        seen.add(target)
        errors.append(
            f"Planner node '{node.id}' writes a hardcoded answer into "
            f"{target!r}: the payload binds measured fields to "
            f"constants ({', '.join(bindings)}) instead of measuring "
            f"them — whether a service is reachable and what a sensor "
            f"reads exist only by probing (call the service, run "
            f"nvidia-smi), so a constant is a fabricated measurement. "
            f"Write real code that measures the values it reports "
            f"(scaffold claw, or a bash heredoc).{grounded}"
        )
    return errors


def _static_standin_errors(
    nodes: list[PlanNode],
    index: Any | None = None,
    goal_text: str | None = None,
) -> list[str]:
    """Flag nodes that manufacture their own evidence.

    Three shapes, all general:
    1. A bash node that echo-writes a hardcoded answer (a JSON literal
       or an assert string) into a file and then claims file_exists on
       that same file never ran any code or service: the file's contents
       were asserted, not produced. (Retry #2: node-1 echoed a hardcoded
       api.json; node-2 echoed an assert sentence into test.sh.)
    2. A node that writes a hardcoded answer into a CODE file — a bash
       redirect/heredoc, or a scaffold write whose content is a JSON
       literal. A JSON literal is not code, so this overwrites the
       implementation instead of producing it. (Retry #12 attempt 2
       echoed a JSON answer over freetalon/api.py with an exit_code
       criterion, so shape 1 never fired — only the int-id type error
       caught it, and string ids would have let the plan through and
       destroyed api.py.) Shape 2 fires regardless of the node's
       criteria: the criterion type must not be the escape hatch.
       Data/generated files are exempt: writing a JSON config to a new
       file is legitimate file production, so only code paths (.py and
       friends) are guarded. The scaffold claw's normal pattern —
       writing real code and claiming file_exists on it — is untouched:
       real code is not a JSON literal.
    3. A bash payload that writes a Python file — a heredoc body, an
       echo/printf body, or a sed -i replacement text — containing a
       dict literal that binds measured fields (reachability,
       temperature) to constants: the surrounding code is real, but
       the values it reports are fabricated, because those fields
       exist only by probing. See _bash_payload_standin_errors
       (retry #25 attempt 3).
    4. A literal write (bash or scaffold) whose JSON binds measured
       fields to constants, into a non-code file shapes 1-2 do not
       claim: a fabricated measurement is manufactured evidence in a
       data file too, under any criterion — shape 3's principle
       applied to the literal writes shapes 1-2 own (gap closure,
       2026-11-20). Ordinary literal data stays legitimate file
       production under the data-file exemption (a JSON config states
       settings; it does not report probe results): only the measured
       bindings fire.
    The escape hatch is the scaffold claw for real files, or a node that
    runs the real code and checks ITS output. When the goal names an
    existing route, the rejection also names the grounded move (extend
    the serving module, write real tests, curl the live API port): the
    rule used to steer AWAY from the fake without pointing TOWARD the
    real work, so the model burned repair rounds re-discovering it
    (retry #5: two fakes, then a wrong-service probe, budget spent
    before the engagement error fired).
    """
    errors: list[str] = []
    grounded = ""
    if index is not None and goal_text:
        named = _routes_named_in_goal(goal_text, index)
        if named:
            grounded = " " + " ".join(
                _grounded_move_sentence(
                    route,
                    str(index.root / module),
                    index.api_port,
                    index.route_handlers.get(route),
                )
                for route, module in named
            )
    for node in nodes:
        claw = node.assigned_claw or ""
        writes: list[tuple[str, str]] = []
        if claw in ("bash", "shell_exec"):
            command = node.inputs.get("command") or node.inputs.get("cmd")
            if isinstance(command, str):
                written = _literal_write(command)
                if written is not None:
                    writes.append(written)
        elif claw in ("scaffold", "file_writer"):
            target = node.inputs.get("file_path") or node.inputs.get("path")
            content = node.inputs.get("content")
            if isinstance(target, str) and target and isinstance(content, str):
                writes.append((target, content))
        for target, literal in writes:
            if not _literal_is_answer(literal):
                continue
            if is_code_path(target):
                errors.append(
                    f"Planner node '{node.id}' writes a hardcoded answer into "
                    f"{target!r} — a JSON literal is not code, and {target!r} "
                    f"is a code file. That overwrites code with a hardcoded "
                    f"answer instead of implementing it. Write real code in "
                    f"the module (scaffold claw, or a bash heredoc) and verify "
                    f"it by running the tests and curling the live service.{grounded}"
                )
                continue
            claimed = False
            if claw in ("bash", "shell_exec"):
                for criterion in node.criteria or []:
                    if (
                        isinstance(criterion, dict)
                        and criterion.get("type") == CRITERION_FILE_EXISTS
                        and isinstance(criterion.get("path"), str)
                        and _same_path(criterion["path"], target)
                    ):
                        errors.append(
                            f"Planner node '{node.id}' writes a static file {target!r} "
                            "containing a hardcoded answer and then claims it exists — "
                            "that manufactures the deliverable instead of producing it. "
                            "Run the real code or service and check ITS output instead "
                            "(implement the endpoint in its module, run the tests, "
                            f"curl the live service).{grounded}"
                        )
                        claimed = True
                        break
            if claimed:
                continue
            bindings = _hardcoded_measured_bindings(literal)
            if bindings:
                errors.append(
                    f"Planner node '{node.id}' writes a hardcoded answer into "
                    f"{target!r}: the literal binds measured fields to "
                    f"constants ({', '.join(bindings)}) instead of measuring "
                    f"them — whether a service is reachable and what a sensor "
                    f"reads exist only by probing (call the service, run "
                    f"nvidia-smi), so a constant is a fabricated measurement. "
                    f"Produce the file from a real probe instead (run the "
                    f"check and write ITS output).{grounded}"
                )
        if claw in ("bash", "shell_exec"):
            command = node.inputs.get("command") or node.inputs.get("cmd")
            if isinstance(command, str):
                errors.extend(
                    _bash_payload_standin_errors(node, command, grounded)
                )
    return errors


_ROUTE_SUBJECT_VERBS = (
    "add",
    "build",
    "change",
    "create",
    "delete",
    "extend",
    "fix",
    "implement",
    "introduce",
    "modify",
    "remove",
    "update",
)


def _path_literal_is_route_subject(text: str, match: re.Match[str]) -> bool:
    """Whether a path literal in a goal is the goal's subject.

    The check is local to the sentence (or line) enclosing the literal:
    the sentence must frame the literal as endpoint work — call it an
    endpoint/route, or direct a build/change verb at it from earlier in
    the same sentence. Spec prose that merely contains the literal (a
    contract's ``- POST /x: 201`` listing, ``method/path/status``) frames
    nothing, so the literal is not a route subject.
    """
    start = max(
        text.rfind(".", 0, match.start()), text.rfind("\n", 0, match.start())
    ) + 1
    ends = [
        pos
        for pos in (text.find(".", match.end()), text.find("\n", match.end()))
        if pos != -1
    ]
    end = min(ends) if ends else len(text)
    sentence = text[start:end]
    if re.search(r"\b(endpoint|route)\b", sentence):
        return True
    before = sentence[: match.start() - start]
    return any(
        re.search(rf"\b{verb}\b", before) for verb in _ROUTE_SUBJECT_VERBS
    )


def _routes_named_in_goal(goal_text: str, index: Any) -> list[tuple[str, str]]:
    """Existing routes the goal makes its subject, as (route, module) pairs.

    A route is captured only when the goal makes it the subject: the
    route name with ``endpoint``/``route`` (``health endpoint``), or a
    standalone path literal (``/health``) in a sentence that frames it
    as endpoint work (see _path_literal_is_route_subject). A path-like
    token that merely appears inside spec prose — ``method/path/status``
    in a contract description, a ``- POST /pairing/register: 201``
    contract listing, a file path like ``freetalon/pairing/server.py`` —
    captures nothing. Bare words like ``status`` or ``metrics`` do not
    count on their own — they are too common to mean the API route.
    """
    text = (goal_text or "").lower()
    named: list[tuple[str, str]] = []
    for route in sorted(index.routes):
        name = route.strip("/").split("/", 1)[0]
        if not name:
            continue
        word_hit = re.search(rf"\b{re.escape(name)}\s+(endpoint|route)\b", text)
        path_hit = any(
            _path_literal_is_route_subject(text, match)
            for match in re.finditer(
                rf"(?<![A-Za-z]){re.escape('/' + name)}(?![A-Za-z0-9_.\-])",
                text,
            )
        )
        if path_hit or word_hit:
            named.append((route, index.routes[route]))
    return named


def _route_engagement_errors(
    nodes: list[PlanNode], index: Any, goal_text: str | None
) -> list[str]:
    """Reject a plan that claims route work without touching the route.

    When the goal names an existing API route, at least one node must
    engage it: mention the module that serves it, or call the live route
    on the API's own port. A route literal on any other host/port does
    NOT count — it is a different service. (Retry #2: the goal asked for
    GET /health in freetalon/api.py, but no node read, modified, or called
    anything in freetalon/api.py — the plan wrote a static api.json
    instead. Retry #4: node-1 curled http://localhost:11434/health — the
    route literal on Ollama's port — and the plan passed while never
    touching freetalon/api.py and curling a service with no /health
    endpoint.)
    """
    if not goal_text:
        return []
    errors: list[str] = []
    api_port = index.api_port
    for route, module in _routes_named_in_goal(goal_text, index):
        engaged = False
        wrong_service: list[str] = []
        # A call to the route on the API's own port, e.g.
        # curl http://localhost:8765/health or
        # requests.get("http://localhost:8765/health").
        live_re = re.compile(
            rf":{api_port}[^\s\"']*{re.escape(route)}(?![A-Za-z0-9_.\-])"
        )
        # The same route literal after any other port is a different
        # service (Ollama on 11434 has no /health endpoint).
        other_port_re = re.compile(
            rf":(\d+)[^\s\"']*{re.escape(route)}(?![A-Za-z0-9_.\-])"
        )
        for node in nodes:
            for text in _node_path_strings(node):
                if module in text or live_re.search(text):
                    engaged = True
                    break
                for match in other_port_re.finditer(text):
                    if int(match.group(1)) != api_port:
                        wrong_service.append(f"localhost:{match.group(1)}")
            if engaged:
                break
        if not engaged:
            if wrong_service:
                ports = ", ".join(sorted(set(wrong_service)))
                errors.append(
                    f"Planner goal asks for the {route} endpoint, served by "
                    f"{module} on port {api_port}, but no node reads, modifies, "
                    f"or calls it — a node calls {route} on {ports} instead, "
                    f"which is a different service, not the FreeTalon API. "
                    f"Call {route} on port {api_port} or extend {module}."
                )
            else:
                errors.append(
                    f"Planner goal asks for the {route} endpoint, served by "
                    f"{module}, but no node reads, modifies, or calls it — "
                    f"extend {module} instead of writing a stand-in file."
                )
    return errors


def _describe_param_value(key: str, value: Any) -> str:
    """One prose phrase for a past parameter — its kind, never its text.

    A failed command or file path handed to the model verbatim is a node
    waiting to be copied: at temperature 0 the model pastes what it last
    saw. Retry #4's replan 1 copied the failed curl command out of the
    memory prose, and the retry-#2 test.sh / glued-unittest commands the
    same way (all under 80 chars, so truncation did not save them).
    Short plain tokens — a model name, a flag, a number — carry no command
    and are safe to name; anything shaped like a command, a path, or code
    is described by kind only.
    """
    if isinstance(value, bool):
        return f"{key}={value}"
    if isinstance(value, (int, float)):
        return f"{key}={value}"
    text = str(value)
    if len(text) <= 40 and not any(ch in text for ch in " /|<>$\"'{}()[]"):
        return f"{key}={text}"
    if key == "command":
        return f"{key}=a shell command"
    if key in ("file_path", "path"):
        return f"{key}=a file path"
    return f"{key}=a longer value"


def _describe_measurement(measurement: Any) -> str:
    """One prose line for a measurement dict; numbers stay exact."""
    if not isinstance(measurement, dict):
        return str(measurement)
    bits: list[str] = []
    if measurement.get("node_id"):
        bits.append(f"node {measurement['node_id']}")
    if measurement.get("verdict"):
        bits.append(f"verdict {measurement['verdict']}")
    if measurement.get("exit_code") is not None:
        bits.append(f"exit {measurement['exit_code']}")
    if measurement.get("duration_s") is not None:
        bits.append(f"{measurement['duration_s']}s")
    if measurement.get("verdict") in ("FAIL", "UNMEASURABLE"):
        bits.append(measurement_failed_detail(measurement))
    return "; ".join(bits) if bits else "no measurement recorded"


def _describe_memory_record(record: Any) -> str:
    """One prose line for an experiment-memory record — never its JSON.

    The record's keys (run_id, goal_key, node_id, approach, ...) are a
    copyable JSON object at temperature 0: in the /health retry #2 the
    replan returned one verbatim as the nodes array. Prose carries the
    same facts (what was tried, what happened, the lesson) with nothing
    to copy. Parameter values are described by kind, never quoted: a
    failed command handed over verbatim is copied back as a node (retry #4).
    """
    if not isinstance(record, dict):
        return str(record)
    approach = record.get("approach") or {}
    if not isinstance(approach, dict):
        approach = {}
    capability = approach.get("capability", "")
    params = approach.get("key_params") or {}
    param_text = ""
    if isinstance(params, dict) and params:
        param_text = "; ".join(
            _describe_param_value(key, value) for key, value in params.items()
        )
    data_window = approach.get("data_window", "")
    bits = [
        f"Past experiment in run {record.get('run_id', '')} "
        f"({record.get('ts', '')}): node {record.get('node_id', '')} "
        f"tried {capability}"
    ]
    if param_text:
        bits.append(f"with {param_text}")
    if data_window:
        bits.append(f"data window {data_window}")
    bits.append(f"— outcome: {_describe_measurement(record.get('measurement') or {})}")
    if record.get("decision"):
        bits.append(f"Decision: {record['decision']}.")
    if record.get("hypothesis"):
        bits.append(f"Hypothesis: {record['hypothesis']}.")
    if record.get("lesson"):
        bits.append(f"Lesson: {record['lesson']}")
    return " ".join(bits)