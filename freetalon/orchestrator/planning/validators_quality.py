"""Prose bounds, repetition steering, and placeholder/stub/anti-fake validators."""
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


_PROSE_FIELD_CAPS: dict[str, int] = {
    "objective": 400,
    "hypothesis": 400,
}


_ACCEPTANCE_ENTRY_CAP = 400


def _prose_caps_contract_text() -> str:
    """The prose field caps as one contract sentence fragment.

    Derived from _PROSE_FIELD_CAPS / _ACCEPTANCE_ENTRY_CAP so the
    prompt text and the validator can never drift apart: the caps
    the prompts state are exactly the caps parse judges
    (the r2-02 skeleton call at e231ec8 died in part because the
    caps existed only in the validator and in no prompt).
    """
    return (
        f"\"objective\" at most {_PROSE_FIELD_CAPS['objective']} "
        f"characters and \"hypothesis\" at most "
        f"{_PROSE_FIELD_CAPS['hypothesis']} characters — one short "
        f"sentence each — and every \"acceptance\" entry at most "
        f"{_ACCEPTANCE_ENTRY_CAP} characters"
    )


def _field_length_steering_block(error_codes) -> str:
    """The repair block after a field_too_long rejection.

    r2-02 at e231ec8 (2026-12-12): the skeleton repair loop
    answered field-length rejections by writing LONGER — the
    prompt grew 22,028 -> 33,140 chars across six attempts while
    the model's fields stayed over their caps, until a reply
    filled the whole window and truncated mid-string. The
    rejection messages name each over-long field, but nothing in
    the repair prompt states the direction of the fix. This block
    states it: the caps, numerically, and that the excess text is
    DELETED — not rephrased at the same length, and not moved
    into another field or node.
    """
    if "field_too_long" not in error_codes:
        return ""
    return (
        "FIELD LENGTH — the rejection above is a LENGTH rejection: "
        "the fix is SHORTER fields, not fuller ones. Hard limits: "
        + _prose_caps_contract_text()
        + ". Cut every over-long field down to its limit — delete "
        "the excess text; do not rephrase it at the same length "
        "and do not move it into another field or another node. "
        "In a skeleton, everything past the short statement "
        "belongs to the payload fill phases, which are requested "
        "separately.\n"
    )


_LOOP_MIN_CHARS = 200


_LOOP_MIN_REPEATS = 5


_LOOP_NGRAM = 6


def _repetition_loop_detail(text: str) -> str | None:
    """Describe the repetition loop in ``text``, or None if sound.

    Deterministic and cheap: clause frequency over ';' splits plus
    word n-gram frequency — the assessment's two detectors, which
    between them flagged every observed degeneration and nothing
    else. Returns a short description of the worst offender for the
    rejection text.
    """
    if len(text) <= _LOOP_MIN_CHARS:
        return None
    clauses = [part.strip() for part in text.split(";")]
    clauses = [part for part in clauses if part]
    if clauses:
        clause, count = Counter(clauses).most_common(1)[0]
        if count >= _LOOP_MIN_REPEATS and len(clause) <= 60:
            return f"clause {clause!r} repeats {count} times"
    words = text.split()
    if len(words) >= _LOOP_NGRAM * _LOOP_MIN_REPEATS:
        grams = Counter(
            " ".join(words[i : i + _LOOP_NGRAM])
            for i in range(len(words) - _LOOP_NGRAM + 1)
        )
        gram, count = grams.most_common(1)[0]
        if count >= _LOOP_MIN_REPEATS:
            return f"word sequence {gram!r} repeats {count} times"
    return None


def _node_prose_fields(node: PlanNode) -> list[tuple[str, str, int]]:
    """A node's model-emitted prose as (field label, value, cap)."""
    fields: list[tuple[str, str, int]] = [
        (
            "objective",
            getattr(node, "objective", "") or "",
            _PROSE_FIELD_CAPS["objective"],
        ),
        (
            "hypothesis",
            getattr(node, "hypothesis", "") or "",
            _PROSE_FIELD_CAPS["hypothesis"],
        ),
    ]
    fields.extend(
        (f"acceptance[{index}]", entry, _ACCEPTANCE_ENTRY_CAP)
        for index, entry in enumerate(getattr(node, "acceptance", None) or [])
        if isinstance(entry, str)
    )
    return fields


def _prose_length_errors(nodes: list[PlanNode]) -> list[str]:
    """Prose fields over their hard caps, one message per defect."""
    errors: list[str] = []
    for node in nodes:
        for field, value, cap in _node_prose_fields(node):
            if len(value) > cap:
                errors.append(
                    f"Planner node '{node.id}' field '{field}' is "
                    f"{len(value)} chars, over the {cap}-char cap for "
                    f"planner prose — state the work in one short "
                    f"passage; extended justification is not part of "
                    f"the plan contract."
                )
    return errors


_DEGENERATE_RESPONSE_CODES = frozenset(
    {"response_truncated", "response_repetitive"}
)


def _repetition_steering_block(response_text: str) -> str:
    """The repair block after a response_repetitive rejection.

    The compact-retry prescription is build #31's (the caller
    empties the growth blocks, exactly as for a truncation); what
    differs is the named cause — the reply was not merely cut off
    for length, it looped — and the standing instruction not to
    restate or pad.
    """
    return (
        "REPETITION — READ THIS FIRST: your previous reply was not "
        "rejected for its content. It degenerated into repetition "
        "— the same text stated over and over — until it was cut "
        "off. Do not restate, re-explain, or pad: state each thing "
        "ONCE.\n"
        "Emit the SAME plan in a much more compact form:\n"
        "- Merge read/inspect steps into the node that uses them, "
        "or into a single inspection node — do not give every file "
        "its own node.\n"
        "- One short sentence per objective; the shortest command "
        "that does the job; no repeated explanation anywhere.\n"
        "- Keep EVERY required node field and every clause "
        "declaration (inputs.clauses) — compactness must come from "
        "prose and node count, never from dropping declarations.\n"
        "- The skeleton rules are unchanged: no file contents in "
        "the skeleton; payloads are filled separately, one node at "
        "a time.\n"
        "Keep the WHOLE reply under 4,000 characters.\n"
    )


def _repetition_loop_errors(nodes: list[PlanNode]) -> list[str]:
    """Prose fields degenerated into repetition loops, per node."""
    errors: list[str] = []
    for node in nodes:
        for field, value, _cap in _node_prose_fields(node):
            detail = _repetition_loop_detail(value)
            if detail is not None:
                errors.append(
                    f"Planner node '{node.id}' field '{field}' "
                    f"degenerates into a repetition loop ({detail}) "
                    f"— the generation repeated itself instead of "
                    f"stating the work; write the field once, plainly."
                )
    return errors


CONTRACT_METADATA_KEY = "module_contract"


CONTRACT_REASK_METADATA_KEY = "contract_reask"


SPEC_CONTEXT_METADATA_KEY = "spec_context"


_CONTRACT_UNSUPPLIED: Any = object()


_CLAUSES_UNSUPPLIED: Any = object()


_CONTRACT_MODULE_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_./-]*\.py$")


_CONTRACT_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


_STATE_KEYS = ("state", "status")


def _normalize_contract(
    raw: Any,
) -> tuple[list[dict[str, Any]] | None, list[str]]:
    """Validate and normalize a raw module contract.

    Returns (entries, errors). ``entries`` is None when no usable
    contract exists — either the value was absent (errors empty:
    no contract declared) or it was malformed (errors names why).
    Entries are normalized — repo-relative module paths, defines /
    statuses deduplicated in declared order, entries sorted by
    module — so two spellings of the same contract compare equal.
    """
    if raw is None:
        return None, []
    if not isinstance(raw, list):
        return None, ['the plan\'s "contract" must be an array of module entries']
    errors: list[str] = []
    entries: list[dict[str, Any]] = []
    seen: set[str] = set()
    for position, item in enumerate(raw, start=1):
        if not isinstance(item, dict):
            errors.append(f"contract entry {position} is not an object")
            continue
        module = item.get("module")
        if isinstance(module, str):
            module = module.strip().replace("\\", "/")
            if module.startswith("./"):
                module = module[2:]
        if not isinstance(module, str) or not _CONTRACT_MODULE_RE.match(module):
            errors.append(
                f"contract entry {position}: \"module\" must be a "
                "repo-relative .py path (e.g. freetalon/pairing/store.py)"
            )
            continue
        if module in seen:
            errors.append(f"contract declares module '{module}' twice")
            continue
        seen.add(module)
        defines = item.get("defines")
        if (
            not isinstance(defines, list)
            or not defines
            or any(
                not isinstance(name, str) or not _CONTRACT_NAME_RE.match(name)
                for name in defines
            )
        ):
            errors.append(
                f"contract entry for '{module}': \"defines\" must be a "
                "non-empty array of public names (classes, functions, "
                "exceptions, and the methods other files rely on)"
            )
            continue
        statuses = item.get("statuses") or []
        if not isinstance(statuses, list) or any(
            not isinstance(value, str) or not value for value in statuses
        ):
            errors.append(
                f"contract entry for '{module}': \"statuses\" must be "
                "an array of status strings"
            )
            continue
        entries.append(
            {
                "module": module,
                "defines": list(dict.fromkeys(defines)),
                "statuses": list(dict.fromkeys(statuses)),
            }
        )
    if errors:
        return None, errors
    entries.sort(key=lambda entry: entry["module"])
    return entries, []


def _contract_from_metadata(
    metadata: dict[str, Any] | None,
) -> list[dict[str, Any]] | None:
    """The pinned contract in a plan's metadata, or None.

    Parse wrote the value (system-owned key, already normalized);
    normalize again defensively — a hand-built plan's metadata is
    caller input, and an unusable value means no pin, never a crash.
    """
    if not isinstance(metadata, dict):
        return None
    entries, errors = _normalize_contract(metadata.get(CONTRACT_METADATA_KEY))
    if errors or not entries:
        return None
    return entries


def _contracts_equal(
    left: list[dict[str, Any]], right: list[dict[str, Any]]
) -> bool:
    """Set-wise equality of two normalized contracts."""

    def key(
        entries: list[dict[str, Any]],
    ) -> dict[str, tuple[set[str], set[str]]]:
        return {
            entry["module"]: (set(entry["defines"]), set(entry["statuses"]))
            for entry in entries
        }

    return key(left) == key(right)


def _contract_diff_summary(
    declared: list[dict[str, Any]], pinned: list[dict[str, Any]]
) -> str:
    """One line naming how a declared contract differs from the pin."""
    mine = {entry["module"]: entry for entry in declared}
    theirs = {entry["module"]: entry for entry in pinned}
    parts: list[str] = []
    for module in sorted(set(mine) | set(theirs)):
        if module not in theirs:
            parts.append(f"{module} is not in the pinned contract")
        elif module not in mine:
            parts.append(f"{module} is missing")
        else:
            if set(mine[module]["defines"]) != set(theirs[module]["defines"]):
                parts.append(f"{module} declares different defines")
            if set(mine[module]["statuses"]) != set(theirs[module]["statuses"]):
                parts.append(f"{module} declares different statuses")
    return "; ".join(parts) or "the entries differ"


def _render_contract_block(
    contract: list[dict[str, Any]], *, pinned: bool
) -> str:
    """The contract as prompt prose — one line per module.

    Rendered into the re-plan brief and the repair prompts. Prose,
    never JSON, for the brief-echo reason _format_brief_for_prompt
    documents: at temperature 0 the model copies JSON it last saw.
    """
    if pinned:
        lines = [
            "MODULE CONTRACT — PINNED from the accepted plan version. "
            "These interfaces are fixed for the rest of this run: conform "
            "every module and test you write to them EXACTLY — same public "
            "names, same status strings, same return shapes. Do not rename "
            "a name, do not invent a status string, and do not emit a "
            "different contract."
        ]
    else:
        lines = ["MODULE CONTRACT (binding):"]
    for entry in contract:
        line = f"- {entry['module']}: defines {', '.join(entry['defines'])}"
        if entry["statuses"]:
            line += f"; statuses: {', '.join(entry['statuses'])}"
        lines.append(line)
    return "\n".join(lines)


def _content_defined_names(source: str) -> set[str]:
    """Every name a module's content binds.

    Defs and classes at any depth, top-level assignment targets, and
    imported names (an __init__ that re-exports a name binds it for
    its importers). Empty for unparseable content — the syntax
    validators own that failure; this check judges names, not syntax.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return set()
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                names.add((alias.asname or alias.name).split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name != "*":
                    names.add(alias.asname or alias.name)
    for node in tree.body:
        targets: list[ast.expr] = []
        if isinstance(node, ast.Assign):
            targets = list(node.targets)
        elif isinstance(node, ast.AnnAssign):
            targets = [node.target]
        for target in targets:
            for sub in ast.walk(target):
                if isinstance(sub, ast.Name):
                    names.add(sub.id)
    return names


def _content_top_level_public_names(source: str) -> set[str]:
    """The public names a module's own content defines at top level.

    AST ground truth for the contract augmentation below: top-level
    defs and classes, and top-level assignment targets. Imported
    names do NOT count — a re-export is not the module's own
    interface, and counting imports would stuff a module's defines
    with its dependencies' names. Names starting with "_" are
    private and excluded. Empty for unparseable content — the
    syntax validators own that failure; this helper judges names,
    not syntax.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return set()
    names: set[str] = set()
    for node in tree.body:
        if isinstance(
            node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
        ):
            if not node.name.startswith("_"):
                names.add(node.name)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                for sub in ast.walk(target):
                    if isinstance(sub, ast.Name) and not sub.id.startswith("_"):
                        names.add(sub.id)
        elif isinstance(node, ast.AnnAssign):
            for sub in ast.walk(node.target):
                if isinstance(sub, ast.Name) and not sub.id.startswith("_"):
                    names.add(sub.id)
    return names


def _augment_contract_defines_from_modules(
    nodes: list[PlanNode],
    contract: list[dict[str, Any]] | None,
    repo_root: str | Path | None,
) -> list[dict[str, Any]] | None:
    """Union each contract entry's defines with the module's real names.

    Contract ground-truth augmentation (2026-12-13, r2-02 run 5):
    a defines list formed from clause metadata and the reliance
    set at pin time names only what earlier files already import.
    A name the module defines but nobody has imported YET is
    omitted — server.py's ``main`` in run 5: the prose contract
    required ``server.main()``, the module defined it, and the
    pinned contract said defines = ["make_server"], so the
    re-plan that finally wrote ``__main__.py`` importing ``main``
    was rejected at assembly and the correct fix never executed.

    The rule here is one-directional: declared defines are
    requirements and are never removed (metadata may add promises
    — a name the module is yet to grow, a method relied on by
    attribute access), but a contracted module's own top-level
    public names, read from its effective content (the plan's
    write when the plan writes it, else the file on disk), are
    ground truth and always join the set. Assembly then cannot
    reject an import of a name the module truly defines. Returns
    the input unchanged when nothing needed adding.
    """
    if not contract:
        return contract
    root = resolve_repo_root(repo_root)
    contents = _plan_written_python_contents(nodes, root)
    entries: list[dict[str, Any]] = []
    augmented = False
    for entry in contract:
        content = _contract_module_content(entry["module"], contents, root)
        if content is None:
            entries.append(entry)
            continue
        extra = sorted(
            name
            for name in _content_top_level_public_names(content)
            if name not in entry["defines"]
        )
        if not extra:
            entries.append(entry)
            continue
        entries.append(
            {**entry, "defines": [*entry["defines"], *extra]}
        )
        augmented = True
    if not augmented:
        return contract
    merged, errors = _normalize_contract(entries)
    if errors or merged is None:
        return contract
    return merged


def _dotted_module_candidates(dotted: str) -> list[str]:
    """Repo-relative .py paths a dotted module name may mean."""
    base = dotted.replace(".", "/")
    return [f"{base}.py", f"{base}/__init__.py"]


def _content_imports(
    source: str, importer_rel: str, known_modules: set[str]
) -> list[tuple[str, list[str]]]:
    """Imports in a content that resolve to a known module.

    Returns (module repo-relative path, imported names) pairs; an
    empty names list is a bare module import (``import a.b``, or
    ``from a import b`` where b is itself a module). Relative
    imports resolve against the importing file's package. Imports
    resolving outside known_modules (the stdlib, existing repo
    modules) are not returned — existing grounding owns those.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    importer_parts = importer_rel.split("/")[:-1]
    results: list[tuple[str, list[str]]] = []

    def resolve(dotted: str) -> str | None:
        for candidate in _dotted_module_candidates(dotted):
            if candidate in known_modules:
                return candidate
        return None

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                target = resolve(alias.name)
                if target is not None:
                    results.append((target, []))
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                keep = len(importer_parts) - (node.level - 1)
                if keep < 0:
                    continue
                base_parts = importer_parts[:keep]
                tail = node.module.split(".") if node.module else []
                dotted = ".".join(base_parts + tail)
            else:
                dotted = node.module or ""
            if not dotted:
                continue
            names: list[str] = []
            for alias in node.names:
                if alias.name == "*":
                    continue
                sub = resolve(f"{dotted}.{alias.name}")
                if sub is not None:
                    results.append((sub, []))
                else:
                    names.append(alias.name)
            if names:
                target = resolve(dotted)
                if target is not None:
                    results.append((target, names))
    return results


def _is_state_expr(node: ast.expr) -> bool:
    """A subscript or attribute that reads a record's state."""
    if isinstance(node, ast.Subscript):
        return (
            isinstance(node.slice, ast.Constant)
            and node.slice.value in _STATE_KEYS
        )
    if isinstance(node, ast.Attribute):
        return node.attr in _STATE_KEYS
    return False


def _status_literals(source: str) -> list[str]:
    """The status strings a content uses as state values.

    Two shapes: dict-literal values under a "state"/"status" key
    ({"state": "pending", ...} — the shape the failed pairing store
    returned), and string literals compared ==/!= against a
    state/status subscript or attribute (result["status"] == "gone"
    — the shape its tests asserted). Assignments and bare literals
    are not state uses and are not collected.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values):
                if (
                    isinstance(key, ast.Constant)
                    and key.value in _STATE_KEYS
                    and isinstance(value, ast.Constant)
                    and isinstance(value.value, str)
                ):
                    found.append(value.value)
        elif isinstance(node, ast.Compare):
            operands = [node.left, *node.comparators]
            for position, op in enumerate(node.ops):
                if not isinstance(op, (ast.Eq, ast.NotEq)):
                    continue
                left, right = operands[position], operands[position + 1]
                for expr, other in ((left, right), (right, left)):
                    if (
                        isinstance(other, ast.Constant)
                        and isinstance(other.value, str)
                        and _is_state_expr(expr)
                    ):
                        found.append(other.value)
    return found


def _plan_written_python_contents(
    nodes: list[PlanNode], root: Path
) -> dict[str, tuple[str, str]]:
    """Repo-relative path -> (content, node id) for the Python files
    this plan authors in full: scaffold/file_writer contents and
    bash heredoc/echo code writes (full writes only — an append
    authors a fragment, not a module's interface). Only .py targets
    under the repo tree; anything else is not a module this check
    can judge."""
    contents: dict[str, tuple[str, str]] = {}
    for node in nodes:
        claw = node.assigned_claw or ""
        if claw in ("scaffold", "file_writer"):
            target = node.inputs.get("file_path") or node.inputs.get("path")
            content = node.inputs.get("content")
            if isinstance(target, str) and isinstance(content, str):
                rel = _repo_relative_target(target, root)
                if rel and rel.endswith(".py"):
                    contents[rel] = (content, node.id)
        elif claw in ("bash", "shell_exec"):
            command = node.inputs.get("command") or node.inputs.get("cmd")
            if isinstance(command, str) and command:
                for target, content, is_append in _bash_code_writes(command):
                    if is_append:
                        continue
                    rel = _repo_relative_target(target, root)
                    if rel and rel.endswith(".py"):
                        contents[rel] = (content, node.id)
    return contents


def _contract_module_content(
    module: str,
    contents: dict[str, tuple[str, str]],
    root: Path,
) -> str | None:
    """A contracted module's effective content: the plan's own write
    when the plan writes it, else the file on disk (a delta plan
    that leaves a module alone is judged against what is actually
    there), else None."""
    if module in contents:
        return contents[module][0]
    path = _resolve_plan_target(module, root)
    try:
        if path.is_file():
            return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        pass
    return None


def _contract_error_records(
    nodes: list[PlanNode],
    contract: list[dict[str, Any]] | None,
    repo_root: str | Path | None,
) -> list[PlanError]:
    """Cross-module coherence against the plan's module contract.

    Three checks, all deterministic (AST over the plan's own
    contents — no model judgment):

    - contract_missing: a plan-written file imports from a
      plan-written NEW module (target not on disk) that has no
      contract entry. The import is the coupling that makes the
      contract required; a plan with no coupled new modules never
      sees this check fire.
    - declared-but-undefined: every name in an entry's "defines"
      must be defined by the module's effective content.
    - undeclared imports: every name a plan-written file imports
      from a contracted module must be in that module's "defines"
      (being defined in the content is checked once, at the module
      level, above).
    - status vocabulary: when any entry declares "statuses", the
      state/status literals used by the coupled files (contracted
      modules the plan writes, and files importing one) must come
      from the declared union — one vocabulary for the whole plan.
    """
    root = resolve_repo_root(repo_root)
    contents = _plan_written_python_contents(nodes, root)
    if not contents:
        return []
    known = set(contents)
    imports_by_file = {
        rel: _content_imports(content, rel, known)
        for rel, (content, _node_id) in contents.items()
    }
    imported_targets = {
        target for pairs in imports_by_file.values() for target, _names in pairs
    }
    new_modules = {
        rel for rel in contents if not _path_exists_on_disk(rel, root)
    }
    entries = {entry["module"]: entry for entry in contract or []}
    records: list[PlanError] = []

    for target in sorted(imported_targets & new_modules):
        if target in entries:
            continue
        importers = sorted(
            rel
            for rel, pairs in imports_by_file.items()
            if any(candidate == target for candidate, _names in pairs)
        )
        first = importers[0] if importers else target
        records.append(
            PlanError(
                code="contract_missing",
                message=(
                    f"Planner node '{contents[first][1]}': this plan "
                    f"writes new module '{target}' and other files in "
                    "the plan import from it, but the plan declares "
                    "no \"contract\" entry for it. Declare the module "
                    "contract FIRST — a top-level \"contract\" array "
                    "in the plan object, before \"nodes\": one entry "
                    "per new module another file imports from, "
                    "{\"module\": \"<repo-relative path>\", \"defines\": "
                    "[<every public name another file relies on>], "
                    "\"statuses\": [<the exact status strings>]}. The "
                    "contract is what keeps the implementation and "
                    "its tests describing the same interface."
                ),
                node_id=contents[first][1],
            )
        )
    if not entries:
        return records

    defined_by_module: dict[str, set[str]] = {}
    for module in sorted(entries):
        entry = entries[module]
        content = _contract_module_content(module, contents, root)
        if content is None:
            records.append(
                PlanError(
                    code="contract_incoherence",
                    message=(
                        f"The module contract declares '{module}', but "
                        "the plan does not write it and it does not "
                        "exist in the repo — a contract entry must name "
                        "a module this plan writes (or one already on "
                        "disk)."
                    ),
                )
            )
            continue
        defined = _content_defined_names(content)
        defined_by_module[module] = defined
        missing = [name for name in entry["defines"] if name not in defined]
        if missing:
            if module in contents:
                prefix = f"Planner node '{contents[module][1]}'"
                node_id: str | None = contents[module][1]
            else:
                prefix = f"Module '{module}'"
                node_id = None
            records.append(
                PlanError(
                    code="contract_incoherence",
                    message=(
                        f"{prefix}: the module contract for '{module}' "
                        f"declares defines {missing}, but the module's "
                        "content does not define them. The contract is "
                        "binding: define every name it promises, or "
                        "correct the contract — never let the two "
                        "describe different interfaces."
                    ),
                    node_id=node_id,
                )
            )

    # BACKLOG #124C: an undeclared import that already stands in
    # the importing file on disk (planted by an earlier unvalidated
    # path) is pre-existing poison, not this plan's authorship --
    # collecting it here fatally rejected a re-plan for a violation
    # its nodes did not author (r2-02). Such names are skipped as
    # hard records; they surface instead as a named repair
    # obligation via _preexisting_contract_violations. A name the
    # plan INTRODUCES is judged exactly as before.
    standing_imports: dict[str, set[str]] = {}
    for rel in sorted(imports_by_file):
        try:
            disk = _resolve_plan_target(rel, root).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if disk != contents[rel][0]:
            standing_imports[rel] = {
                name
                for _t, names in _content_imports(disk, rel, known)
                for name in names
            }
    for rel in sorted(imports_by_file):
        for target, names in imports_by_file[rel]:
            entry = entries.get(target)
            if entry is None:
                continue
            for name in names:
                if name in standing_imports.get(rel, set()):
                    continue
                if name not in entry["defines"]:
                    records.append(
                        PlanError(
                            code="contract_incoherence",
                            message=(
                                f"Planner node '{contents[rel][1]}': "
                                f"this file imports '{name}' from "
                                f"'{target}', but the module contract "
                                "for that module does not declare it "
                                f"(declares: {', '.join(entry['defines'])}). "
                                "Every name another file relies on must "
                                "be in the contract's defines — and "
                                "defined by the module — before any "
                                "file may import it."
                            ),
                            node_id=contents[rel][1],
                        )
                    )

    vocabulary: set[str] = set()
    for entry in entries.values():
        vocabulary.update(entry["statuses"])
    if vocabulary:
        coupled = {module for module in entries if module in contents}
        for rel, pairs in imports_by_file.items():
            if any(target in entries for target, _names in pairs):
                coupled.add(rel)
        for rel in sorted(coupled):
            content, node_id = contents[rel]
            for literal in sorted(set(_status_literals(content))):
                if literal not in vocabulary:
                    records.append(
                        PlanError(
                            code="contract_incoherence",
                            message=(
                                f"Planner node '{node_id}': this file "
                                f"uses status \"{literal}\", which is "
                                "not in the module contract's status "
                                f"vocabulary ({', '.join(sorted(vocabulary))}). "
                                "One vocabulary for the whole plan: use "
                                "only the status strings the contract "
                                "declares — they come from the goal's "
                                "own words."
                            ),
                            node_id=node_id,
                        )
                    )
    return records


def _preexisting_contract_violations(
    nodes: list[PlanNode], contract: list[dict[str, Any]] | None, repo_root: str | Path | None
) -> list[str]:
    """Named repair obligations for standing contract poison (#124C).

    Returns one sentence per undeclared import that stands on disk
    in a file the plan also writes -- the brief/lineage name for a
    violation the current plan did not author, so it can be tasked
    as a repair instead of rejecting the delta that merely
    inherited it.
    """
    if not contract:
        return []
    root = resolve_repo_root(repo_root)
    contents = _plan_written_python_contents(nodes, root)
    entries = {e["module"]: e for e in contract}
    out: list[str] = []
    for rel in sorted(contents):
        try:
            disk = _resolve_plan_target(rel, root).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if disk == contents[rel][0]:
            continue
        for target, names in _content_imports(disk, rel, set(contents)):
            entry = entries.get(target)
            if entry is None:
                continue
            for name in names:
                if name not in entry["defines"]:
                    out.append(
                        f"pre-existing contract violation in {rel}: it imports "
                        f"'{name}' from '{target}', which the module contract "
                        f"does not declare (declares: {', '.join(entry['defines'])})"
                    )
    return out


def _contract_parse_stage(
    payload: dict[str, Any],
    pinned_contract: list[dict[str, Any]] | None,
) -> tuple[list[PlanError], list[dict[str, Any]] | None]:
    """The contract half of one parse: (records, effective contract).

    The effective contract is the pin when the caller supplies one
    (a re-plan: the pin governs, and a payload contract that differs
    from it is a contract_changed rejection); otherwise the
    payload's own declared contract, shape-validated. Shape errors
    are contract_shape records and leave no effective contract —
    the rejection speaks for itself.
    """
    records: list[PlanError] = []
    declared, shape_errors = _normalize_contract(payload.get("contract"))
    for message in shape_errors:
        records.append(PlanError(code="contract_shape", message=message))
    if pinned_contract is not None:
        if declared is not None and not _contracts_equal(declared, pinned_contract):
            records.append(
                PlanError(
                    code="contract_changed",
                    message=(
                        "The plan declares a module contract that "
                        "differs from this run's PINNED contract ("
                        + _contract_diff_summary(declared, pinned_contract)
                        + "). The pinned contract is binding — conform "
                        "to it exactly; do not re-invent it.\n"
                        + _render_contract_block(pinned_contract, pinned=True)
                    ),
                )
            )
        return records, pinned_contract
    if shape_errors:
        return records, None
    return records, declared


def _derive_contract_entries(
    nodes: list[PlanNode],
    declared: list[dict[str, Any]] | None,
    repo_root: str | Path | None,
) -> list[dict[str, Any]] | None:
    """System-derived contract entries for coupled NEW modules.

    Contract derivation (2026-11-23): the declaration requirement
    measured as a capability failure, not a prompt failure — the
    MODULE CONTRACT section and a worked example were already in
    the system prompt, the key was already in the envelope schema,
    and the repair feedback already spelled out the exact shape,
    yet qwen3.8:27b emitted the array zero times across three
    candidate plans (exam re-arm #2, 2026-11-22) and the 7B did
    the same in arm 88C. The differs_by precedent (2026-11-19)
    takes a field the model emits unreliably out of the model's
    hands; the contract's skeleton is the same case, because
    every part of it is already determined by the plan itself:

    - module: the contract_missing trigger set — plan-written NEW
      modules another plan file imports from;
    - defines: the names plan files actually import from the
      module (the reliance set the undeclared-import check
      judges). A name in it that the module never defines still
      fails, as contract_incoherence naming the name — the
      proof-arm-3 failure class, now reachable instead of masked
      behind an unfixable contract_missing. When a module is
      only ever bare-imported, its content's public defined
      names stand in.
    - statuses: the module's OWN status literals, so the
      vocabulary check keeps its direction — implementation
      modules set the vocabulary, importing files (the tests)
      must draw from it.

    A model-declared contract still governs: derivation fills
    only the entries the declaration omitted, and a declared
    entry is never rewritten (it can promise names imports do
    not show — methods relied on by attribute access). Returns
    the declared contract unchanged when nothing needed filling.
    """
    root = resolve_repo_root(repo_root)
    contents = _plan_written_python_contents(nodes, root)
    if not contents:
        return declared
    known = set(contents)
    imports_by_file = {
        rel: _content_imports(content, rel, known)
        for rel, (content, _node_id) in contents.items()
    }
    imported_targets = {
        target
        for pairs in imports_by_file.values()
        for target, _names in pairs
    }
    new_modules = {
        rel for rel in contents if not _path_exists_on_disk(rel, root)
    }
    entries = {entry["module"]: entry for entry in declared or []}
    filled = False
    for module in sorted(imported_targets & new_modules):
        if module in entries:
            continue
        defines = {
            name
            for pairs in imports_by_file.values()
            for target, names in pairs
            if target == module
            for name in names
        }
        if not defines:
            defines = {
                name
                for name in _content_defined_names(contents[module][0])
                if not name.startswith("_")
            }
        if not defines:
            # Nothing importable can be named for this module —
            # leave it entry-less; contract_missing remains the
            # honest rejection for it.
            continue
        entries[module] = {
            "module": module,
            "defines": sorted(defines),
            "statuses": sorted(
                set(_status_literals(contents[module][0]))
            ),
        }
        filled = True
    if not filled:
        return declared
    merged, errors = _normalize_contract(
        [entries[module] for module in sorted(entries)]
    )
    if errors or merged is None:
        return declared
    return merged


def _contract_omitted_modules(
    nodes: list[PlanNode],
    response_text: str,
    repo_root: str | Path | None,
) -> list[str]:
    """Coupled NEW modules the payload's own contract omitted.

    The L1 trigger (2026-11-23): the set derivation can fill —
    every coupled new module, computed with no declared entries
    at all — minus the modules the payload actually declared.
    Empty when the plan couples no new modules or the
    declaration covered the coupling. Best-effort by design:
    any failure to re-read the payload reads as no omission,
    because the accepted plan already carries the derived
    contract — the re-ask this feeds is an improvement attempt,
    never a gate on planning.
    """
    try:
        derivable = _derive_contract_entries(nodes, None, repo_root)
        if not derivable:
            return []
        payload = parse_json_object(sanitize_llm_output(response_text))
        declared_entries, _errors = _normalize_contract(
            payload.get("contract") if isinstance(payload, dict) else None
        )
        declared = {entry["module"] for entry in declared_entries or []}
        return sorted(
            entry["module"]
            for entry in derivable
            if entry["module"] not in declared
        )
    except Exception:
        return []
