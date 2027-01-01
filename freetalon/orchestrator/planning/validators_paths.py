"""Bash/shell target parsing and filesystem/path validators."""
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


def _delta_verify_command_errors(nodes: list[PlanNode]) -> list[str]:
    """String view of _delta_verify_command_error_items."""
    return [message for _node_id, message in _delta_verify_command_error_items(nodes)]


def _delta_verify_command_error_records(nodes: list[PlanNode]) -> list[PlanError]:
    """verify_command records carrying node_id from the validator.

    Attribution fix (2026-12-18): the validator knows exactly
    which node each message belongs to (it built the message from
    that node), so the record carries node.id directly instead of
    re-parsing it out of the message text -- the parse is what
    failed at f9ec625 (the messages open ``node '<id>'``, the
    extractor required ``Planner node '<id>'``). Callers gate
    this behind FREETALON_LOCALIZED_RECOVERY_ENABLED; flag-off
    keeps the historical _error_records shape.
    """
    return [
        PlanError(code="verify_command", message=message, node_id=node_id)
        for node_id, message in _delta_verify_command_error_items(nodes)
    ]


def _sibling_implemented_clauses(
    nodes: list[PlanNode], node: PlanNode
) -> set[str]:
    """Clauses implemented by OTHER nodes in the same plan (#152).

    The plan-level ownership fact the node-level #149 Fix B could
    not see: which clauses a sibling node in the same accepted
    plan declares under "implements". Malformed sibling
    declarations contribute nothing (their own declaration error
    rejects the plan separately).
    """
    implemented: set[str] = set()
    for other in nodes:
        if other is node:
            continue
        imp, _ver, err = node_clause_declaration(other)
        if err is None:
            implemented.update(imp)
    return implemented


def _stamp_test_suspect_repair_notes(
    nodes: list[PlanNode],
    test_suspect_files: dict[str, str],
) -> list[dict[str, Any]]:
    """Stamp the system's repair note on test-suspect-confined nodes.

    BACKLOG #156 (verification 3 at 65e6feb, run 1): the #155
    waiver binds to a system repair note (differs_by) "which the
    planner cannot mint" -- and at 65e6feb no system path minted
    one either. The test-suspect machinery (#146/#148,
    _test_suspect_evidence) judged the run's one failing generated
    test defective and told the planner to fix the test; every
    re-plan the planner proposed was a test-only delta confined to
    that file, and the #155 validator correctly rejected each one
    for want of the note. The run died 22/22 judge-inconclusive.

    This is the missing system side of the seam. The caller
    (replan_from_brief) derives ``test_suspect_files`` from the
    suspect map _replan_diagnostics computed for THIS brief --
    {repo-relative test path: the determination's recorded
    reason} for entries carrying test_suspect -- so the
    determination is the system's own, computed from the run's
    measurements and the files on disk, never from model text
    (parse has already stripped any model-emitted differs_by by
    the time this runs). A node is stamped only when its written
    paths are non-empty, ALL of them are test files, and EVERY
    one is a recorded test-suspect file: the note authorizes
    exactly the repair the determination named, nothing wider.
    The stamped note carries the determination's evidence (the
    reason string), and the stamp is recorded for the parse
    metadata under TEST_SUSPECT_REPAIR_NOTES_METADATA_KEY. With
    the note present, the standing #149/#152/#155 waiver limbs
    exempt the node at planner and judge exactly as they exempt
    the local-repair splice's notes.
    """
    suspects: dict[str, str] = {}
    for path, reason in test_suspect_files.items():
        key = str(path).replace("\\", "/").lstrip("./")
        if key:
            suspects[key] = str(reason)

    def _match(path: str) -> str | None:
        normalized = path.replace("\\", "/").lstrip("./")
        if normalized in suspects:
            return normalized
        for key in suspects:
            if normalized.endswith("/" + key) or key.endswith(
                "/" + normalized
            ):
                return key
        return None

    stamped: list[dict[str, Any]] = []
    for node in nodes:
        written = _node_written_paths(node)
        if not written:
            continue
        if any(not _is_test_file_path(path) for path in written):
            continue
        matched: dict[str, str] = {}
        for path in sorted(written):
            key = _match(path)
            if key is None:
                matched = {}
                break
            matched[key] = suspects[key]
        if not matched:
            continue
        reasons = sorted(set(matched.values()))
        note = (
            "system repair note (BACKLOG #156): test-only repair "
            f"of {', '.join(sorted(matched))} authorized by the "
            "system's test-suspect determination -- the generated "
            "test was judged defective by the system's own "
            "test-suspect machinery: " + "; ".join(reasons)
        )
        node.differs_by = (
            f"{node.differs_by}; {note}" if node.differs_by else note
        )
        stamped.append(
            {
                "node": node.id,
                "paths": sorted(matched),
                "test_suspect_reasons": reasons,
            }
        )
    return stamped


def _delta_suspect_binding_errors(
    nodes: list[PlanNode],
    test_suspect_files: dict[str, str] | None,
) -> list[str]:
    """BACKLOG #164 (A-3): a standing test-suspect determination
    binds the repair aim to the test (planner-side limb; the
    judge's acceptance gate carries the backstop of the same
    name).

    The determinations are the system's own, computed by
    _replan_diagnostics from this run's measurements and handed
    to the parse by replan_from_brief: a file judged test-suspect
    is a generated test the system believes is itself defective,
    and the #156 note channel exists to authorize its repair.
    Verification #7 run 17 spent ~15 attempts editing the
    exercised implementation against the same defect shape
    another run's determination had judged test-suspect -- the
    determination, when made, was advisory text the planner
    could walk past. This limb binds it at the parse: a delta
    that writes implementation files but does NOT write any
    recorded suspect test file is rejected. A delta including a
    suspect file (with or without implementation writes) is the
    determined repair and passes; a delta writing no
    implementation file is the other limbs' case.

    Expiry / overturn, stated plainly: the determination is
    recomputed fresh for every brief from the run's newest
    measurements -- evidence that clears the test (its suspect
    entry disappears) ends the binding at the next brief. Within
    a brief there is no override; that is what binding means.
    This is a binding of EXISTING determinations only -- no new
    classifier is introduced here.
    """
    if not test_suspect_files:
        return []
    targets: set[str] = set()
    for node in nodes:
        targets.update(_node_written_paths(node))

    def _matches(target: str, suspect: str) -> bool:
        normalized = target.replace("\\", "/").removeprefix("./")
        key = suspect.replace("\\", "/").removeprefix("./")
        return (
            normalized == key
            or normalized.endswith("/" + key)
            or key.endswith("/" + normalized)
        )

    if any(
        _matches(target, suspect)
        for target in targets
        for suspect in test_suspect_files
    ):
        return []
    impl_targets = sorted(
        target for target in targets if not _is_test_file_path(target)
    )
    if not impl_targets:
        return []
    files = ", ".join(sorted(test_suspect_files))
    reasons = "; ".join(
        sorted({reason for reason in test_suspect_files.values() if reason})
    )
    return [
        "re-plan delta writes implementation file(s) "
        + ", ".join(impl_targets)
        + f" but does not write {files}, which the standing "
        "test-suspect determination names as the repair target"
        + (f" ({reasons})" if reasons else "")
        + " -- the determination binds the repair aim to the "
        "test: include the suspect test file's repair in the "
        "delta, or leave the implementation alone "
        "(suspect_determination_binding, #164); the determination "
        "is recomputed from the run's newest measurements on the "
        "next brief, and evidence that clears the test ends the "
        "binding there"
    ]


def _delta_test_write_errors(
    nodes: list[PlanNode], repo_root: str | Path | None = None
) -> list[str]:
    """Reject verify-labelled test-file writes a delta does not own.

    #149 Fix B (existing files): a verify-labelled node rewriting
    an EXISTING test file in a delta is a plan error
    (test_write_in_delta) -- the node must declare the repair
    under "implements" or carry a system repair note (differs_by).

    #152 (new files, plan-level ownership rule, keeper-adjudicated
    form of diagnosis check 3): a verify-labelled
    (implements=[]) node may write a NEW test file ONLY IF at
    least one sibling node in the same plan implements at least
    one of the clauses that test verifies -- the campaign
    authoring shape (build 7/9/11: tests are authored alongside
    the implementation they verify). A verify-labelled new-test
    write with NO implementing sibling is a plan error under the
    same code, regardless of the brief shape: at 34121c8 run 1 a
    verify-labelled node authored tests/test_logstream_server_
    fast.py, no sibling implemented the verified clauses, and the
    run COMPLETED on that test-only diff. At node level the legal
    and violation shapes are identical; the sibling fact is what
    separates them, so the rule lives at plan level.
    """
    errors: list[str] = []
    for node in nodes:
        all_targets = sorted(
            path
            for path in _node_written_paths(node)
            if _is_test_file_path(path)
        )
        if not all_targets:
            continue
        implements, verifies, declaration_error = node_clause_declaration(node)
        if declaration_error is None and implements:
            continue
        if getattr(node, "differs_by", ""):
            continue
        existing = [
            path for path in all_targets
            if _path_exists_on_disk(path, repo_root)
        ]
        if existing:
            errors.append(
                f"node '{node.id}' writes existing test file(s) "
                f"{', '.join(existing)} in a re-plan delta while "
                "declaring no \"implements\" clauses -- a "
                "verify-labelled node may not rewrite an existing "
                "test file in a delta (test_write_in_delta); declare "
                "the test repair under \"implements\" (inputs.clauses) "
                "so the plan owns the measurement change, or leave "
                "standing test files to a system repair note"
            )
        new_targets = [path for path in all_targets if path not in existing]
        # Scope: the #152 limb adjudicates verify-LABELLED nodes --
        # a node declaring a non-empty "verifies" list. An
        # unlabelled node (no verifies declaration) is outside
        # check 3's scope: in a clause-ful delta its missing
        # declaration is rejected by the clause rules, and in a
        # contract-less delta there is no clause universe for a
        # sibling to implement against.
        if new_targets and verifies:
            sibling_implements = _sibling_implemented_clauses(nodes, node)
            if not (set(verifies) & sibling_implements):
                errors.append(
                    f"node '{node.id}' writes new test file(s) "
                    f"{', '.join(new_targets)} in a re-plan delta while "
                    "declaring no \"implements\" clauses, and no "
                    "sibling node in the same plan implements any of "
                    f"the clause(s) it verifies {sorted(verifies)} -- a "
                    "verify-labelled node may author a new test file "
                    "only alongside a sibling implementing the "
                    "verified clause(s) (test_write_in_delta, #152 "
                    "plan-level ownership); add the implementing "
                    "sibling to the plan or declare the test work "
                    "under \"implements\" (inputs.clauses)"
                )
    return errors


def _derivable_implements_annotations(
    nodes: list[PlanNode],
    repo_root: str | Path | None,
    clauses: Any,
    clause_required: Any = None,
) -> list[tuple[PlanNode, list[str]]] | None:
    """BACKLOG #164 (A-4): the mechanically derivable missing
    "implements" declarations in a delta, or None.

    Mirrors _delta_test_write_errors' offender predicate exactly:
    a node that limb would flag -- a verify-labelled test write
    (an EXISTING test target, or a NEW one whose verified clauses
    no sibling implements) with no "implements" declaration and
    no system repair note. The missing declaration is derivable
    when the plan itself owns the fact the label would state:
    the node's own "verifies" names clauses that are at once
    frozen contract clauses, members of the brief's uncovered
    (open) set, and already implemented by a sibling node in
    the same delta (run 23's shape exactly: the test node
    verified C05-windows, an open clause its store.py sibling
    implemented) -- implements := those clauses. Any leg
    missing -- no contract, no open set, a clause nobody
    implements -- and nothing is derivable: the lone
    verify-labelled rewrite (the #149 shape) and the bare
    contract-less parse (the #156 fixture) keep today's
    rejection.

    Returns the (node, derived ids) pairs when at least one
    offender exists and EVERY offender is derivable; None when
    there is nothing to repair or any offender is underivable --
    the rejection then stands exactly as today.
    """
    if not clauses:
        # No contract was supplied to this parse: there is no
        # clause universe to derive against, so no omission in
        # it is mechanically derivable.
        return None
    frozen_ids = {
        str(clause.get("id"))
        for clause in clauses
        if isinstance(clause, dict) and clause.get("id")
    }
    # The brief's uncovered clauses (clause_required, the open
    # set this delta must address): the diagnosis names them as
    # the annotation's source. No open set -- a bare parse, an
    # authored plan -- derives nothing (the #156 fixture's
    # clause_required=[] parse keeps today's rejection).
    required_ids = {str(clause_id) for clause_id in clause_required or ()}
    if not required_ids:
        return None
    annotations: list[tuple[PlanNode, list[str]]] = []
    for node in nodes:
        all_targets = sorted(
            path
            for path in _node_written_paths(node)
            if _is_test_file_path(path)
        )
        if not all_targets:
            continue
        implements, verifies, declaration_error = node_clause_declaration(node)
        if declaration_error is None and implements:
            continue
        if getattr(node, "differs_by", ""):
            continue
        existing = [
            path for path in all_targets if _path_exists_on_disk(path, repo_root)
        ]
        new_targets = [path for path in all_targets if path not in existing]
        offender = bool(existing)
        if new_targets and verifies:
            sibling_implements = _sibling_implemented_clauses(nodes, node)
            if not (set(verifies) & sibling_implements):
                offender = True
        if not offender:
            continue
        # The derivation: implements := the node's verified
        # clauses that a SIBLING node in this same delta already
        # implements -- the plan owns the implementation work
        # for those clauses, so the test node's missing label
        # is paperwork (run 23: the store.py sibling implemented
        # C05-windows, the clause the test node verified). A
        # verified clause nobody implements derives nothing --
        # the lone verify-labelled rewrite (the #149 shape)
        # stays rejected.
        sibling_implements = _sibling_implemented_clauses(nodes, node)
        derived = [
            clause_id
            for clause_id in verifies
            if clause_id in frozen_ids
            and clause_id in required_ids
            and clause_id in sibling_implements
        ]
        if not derived:
            return None
        annotations.append((node, derived))
    return annotations or None


def _apply_implements_annotations(
    nodes: list[PlanNode],
    id_labels: dict[str, str],
    annotations: list[tuple[PlanNode, list[str]]],
) -> list[dict[str, Any]]:
    """Annotate derived "implements" declarations onto the REAL
    nodes (BACKLOG #164, A-4).

    The derivation judged the relabeled copies parse validates
    (original model ids); the annotations belong on the returned
    nodes (normalized ids), mapped back through id_labels. The
    records name the ORIGINAL ids, like every other parse record.
    """
    inverse = {original: normalized for normalized, original in id_labels.items()}
    by_id = {node.id: node for node in nodes}
    records: list[dict[str, Any]] = []
    for relabeled_node, derived in annotations:
        real = by_id.get(inverse.get(relabeled_node.id, relabeled_node.id))
        if real is None:
            continue
        inputs = dict(real.inputs or {})
        declaration = dict(inputs.get("clauses") or {})
        declaration["implements"] = sorted(
            {str(item) for item in declaration.get("implements") or []}
            | set(derived)
        )
        inputs["clauses"] = declaration
        real.inputs = inputs
        records.append(
            {
                "node": relabeled_node.id,
                "implements_added": list(derived),
                "derived_from": "verifies",
            }
        )
    return records


def _delta_declared_implements_errors(
    nodes: list[PlanNode],
    clause_facts: Any = None,
) -> list[str]:
    """Reject a delta whose implements declarations write no implementation.

    BACKLOG #155 (keeper adjudication of #154 piece (d), ex-#153
    diagnosis thread 3): declarations were never checked against
    written paths -- a node declaring "implements" was exempt from
    the #149/#152 test-write rules by declaration alone, so the
    run-1 v004 shape (one implements-declaring node writing ONLY
    tests/test_logstream_server.py, no implementation file
    anywhere in the plan) was legal at every gate and the run
    COMPLETED on a test-only diff. The rule is plan-level (the
    diagnosis's recommended form): when at least one node declares
    implements, the union of written paths over the declaring
    nodes must contain a non-test file.

    Waiver (the adjudication's seam): a declaring node carrying a
    system repair note (differs_by) is the system's own splice,
    not a planner declaration -- parse strips any model-emitted
    differs_by (see parse_planner_response), and the field is
    written only by the repair path when it splices a measured
    fix into a copied node, so a note present here is
    system-stamped by construction and can never be
    planner-minted. Such nodes are excluded from the declaring
    set (the standing exemption in the #149/#152 limbs): a
    test-only delta whose declaring nodes all carry the note --
    the #149 owned test repair arriving through the system's
    repair channel -- stays legal. A test-only delta with NO
    note (run-1 v004) is rejected.
    """
    declaring: list[PlanNode] = []
    landed_clauses = landed_clause_ids(clause_facts)
    # QUEUE W4 Slice A1 (2026-12-30, Task B regression diagnosis
    # section 2): the written-path union is computed over ALL
    # implements-declaring nodes BEFORE the landed-clause
    # exclusion below. The exclusion may excuse a node from owing
    # a fresh write; it must not erase a write the delta actually
    # contains. Pre-fix, run 236 attempt 2 / run 240 call 2 were
    # rejected here: step_1 created freetalon/notes/__main__.py
    # declaring landed C06 (excluded), step_2 (bash, no written
    # paths) declared C02, the union read empty, and an honest
    # verifier-repair delta carrying a real implementation write
    # was rejected as declared_implements_no_impl_write.
    all_declaring_written: set[str] = set()
    for node in nodes:
        implements, _verifies, declaration_error = node_clause_declaration(node)
        if declaration_error is None and implements:
            all_declaring_written.update(_node_written_paths(node))
            if getattr(node, "differs_by", ""):
                continue
            if landed_clauses and set(implements) <= landed_clauses:
                # Delta legality (2026-12-21): every clause this
                # node declares already landed and PASSed in an
                # earlier version (clause_system_facts), so the
                # node is satisfied / verify-only -- it does not
                # owe a fresh implementation write. This is the
                # planner-side mirror of the judge's #155 limb;
                # without it the run-60 shape (test-only writes
                # for landed clauses) oscillates between the two
                # gates into the policy switch and the run-scoped
                # ledger block.
                continue
            declaring.append(node)
    if not declaring:
        return []
    written: set[str] = set()
    for node in declaring:
        written.update(_node_written_paths(node))
    if any(not _is_test_file_path(path) for path in written):
        return []
    if any(not _is_test_file_path(path) for path in all_declaring_written):
        # A1: a declaring node the landed exclusion excused still
        # wrote an implementation file in this delta -- the delta
        # DOES write implementation, so the #155 rejection does
        # not fire.
        return []
    if (
        len(declaring) == 1
        and (declaring[0].assigned_claw or "") in ("bash", "shell_exec")
        and not _node_written_paths(declaring[0])
    ):
        # QUEUE W4 Slice A2: the sole declaring node is a
        # non-writing verifier (the run 236/240 step_2 shape: a
        # bash node whose inputs are only a command) and another
        # node in the same delta writes a non-test file -- the
        # declaration is attributed to the writing node instead of
        # rejecting. Counter-shapes keep their teeth: a bash-only
        # declaration with NO writing node anywhere (run 240's
        # distilled counter-shape) and a sibling writing only a
        # test file both still reject below.
        for node in nodes:
            if node is declaring[0]:
                continue
            if any(
                not _is_test_file_path(path)
                for path in _node_written_paths(node)
            ):
                return []
    ids = ", ".join(sorted(node.id for node in declaring))
    paths = ", ".join(sorted(written)) or "no written paths"
    return [
        "re-plan delta declares \"implements\" clauses on node(s) "
        f"{ids} but the written paths of every "
        f"implements-declaring node are test-only or empty "
        f"({paths}) -- a delta that claims implementation must "
        "write at least one non-test (implementation) file "
        "(declared_implements_no_impl_write, #155); a genuine "
        "test-only repair is legal only through the system's own "
        "repair note (differs_by), which the planner cannot mint"
    ]


def _validate_bash_command(
    node: PlanNode, repo_root: str | Path | None = None
) -> list[str]:
    """Return every error in a bash/shell_exec node's command (fix 2).

    Checks: the command is a non-empty string; it tokenizes
    (shlex.split — unbalanced quotes fail); it is not words glued together
    (the failed /health run produced ``python3-munittestdiscover-s/...``
    and ``curl-shttp://localhost:8000/health``); any localhost port it
    addresses is a known service (FreeTalon API, Ollama); its
    interpreter/binary exists (retry #23: `./venv/bin/python` and bare
    `python` both died with exit 127 at execution time). All problems are
    collected, not just the first, so one repair round can fix them all.
    The glued-word checks are heuristics for the observed failure shapes,
    not a shell parser: a single token jamming a program, flags, and a
    path/URL together cannot be a valid invocation.
    """
    errors: list[str] = []
    cmd = node.inputs.get("command") or node.inputs.get("cmd")
    if not isinstance(cmd, str) or not cmd.strip():
        return ["bash node needs a non-empty 'command' string"]
    # A heredoc body is file content, not shell: strip it before the
    # shlex / port checks, or a URL inside the file is flagged as glued
    # words (retry #3). The shell around the heredoc is still validated.
    shell = _strip_heredoc_bodies(cmd)
    prose_error = _prose_command_error(shell)
    if prose_error is not None:
        errors.append(prose_error)
    tokens: list[str] = []
    try:
        tokens = shlex.split(shell)
    except ValueError as exc:
        errors.append(f"bash command does not parse as a shell command: {exc}")
    if tokens:
        first = tokens[0]
        if not first.startswith(("/", "./", "../")):
            if "://" in first and not first.startswith(("http://", "https://")):
                errors.append(
                    f"bash command looks like words glued together (missing spaces): {shell!r}.{_GLUED_WORD_GUIDANCE}"
                )
            elif "/" in first and first.split("/", 1)[0].count("-") >= 2:
                errors.append(
                    f"bash command looks like words glued together (missing spaces): {shell!r}.{_GLUED_WORD_GUIDANCE}"
                )
        for token in tokens[1:]:
            if _FLAG_PATH_RE.match(token):
                errors.append(
                    f"bash command looks like a flag and a path glued together: "
                    f"{token!r} in {shell!r}"
                )
            if "://" in token and not token.startswith(("http://", "https://")):
                errors.append(
                    f"bash command looks like words glued together (missing spaces): {shell!r}.{_GLUED_WORD_GUIDANCE}"
                )
    elif not errors:
        errors.append("bash node needs a non-empty 'command' string")
    for match in _PORT_RE.finditer(shell):
        port = int(match.group(1))
        if port in _KNOWN_SERVICE_PORTS:
            continue
        path = match.group(2) or ""
        segment = path.strip("/").split("/", 1)[0] if path else ""
        if segment in _API_ROUTE_NAMES:
            errors.append(
                f"bash command addresses localhost:{port}, but the FreeTalon API "
                f"runs on port 8765, not {port} — use http://localhost:8765{path}"
            )
        else:
            errors.append(
                f"bash command addresses unknown service port localhost:{port} — "
                "known services are the FreeTalon API on 8765 and Ollama on 11434"
            )
    errors.extend(_bash_interpreter_errors(shell, repo_root))
    return errors


def _sed_scan_delimited(text: str, index: int) -> tuple[str | None, int]:
    """Scan a delimited pattern starting at text[index] (the delimiter).

    Returns (pattern, index just past the closing delimiter), or
    (None, len(text)) when unterminated. Backslash-escaped delimiters
    do not close the pattern.
    """
    delim = text[index]
    start = index + 1
    cursor = start
    while cursor < len(text):
        char = text[cursor]
        if char == "\\":
            cursor += 2
            continue
        if char == delim:
            return text[start:cursor], cursor + 1
        cursor += 1
    return None, len(text)


def _sed_script_patterns(script: str) -> list[str]:
    """The search patterns of a sed script, or [] when it has none to judge.

    Handles `s<delim>pattern<delim>replacement<delim>[flags]` (any
    delimiter, escaped delimiters skipped) and `/pattern/<command>`
    addresses (delete, print, ...), including an address in front of an
    `s` command (`/addr/s/pat/rep/` yields both patterns). Line-number
    addresses (`10s/a/b/`, `1,5d`) carry no pattern of their own. A
    script whose pattern cannot be parsed (unterminated) yields [] —
    the command would fail at runtime, not silently, so there is
    nothing to judge here.
    """
    text = script.strip()
    patterns: list[str] = []
    if text.startswith("/"):
        pattern, after = _sed_scan_delimited(text, 0)
        if pattern is None:
            return []
        patterns.append(pattern)
        text = text[after:]
    else:
        match = re.match(r"\d+(?:,\d+)?", text)
        if match:
            text = text[match.end():]
    if text.startswith("s") and len(text) >= 2:
        pattern, _after = _sed_scan_delimited(text, 1)
        if pattern is not None:
            patterns.append(pattern)
    return patterns


def _sed_script_replacements(script: str) -> list[str]:
    """The replacement texts of a sed script's s/// commands.

    Same script shapes as _sed_script_patterns: an optional address
    (/pattern/ or a line range) in front of one s command, any
    delimiter. Returns [] when the script has no parseable
    substitution — the command would fail at runtime, not silently,
    so there is nothing to judge here.
    """
    text = script.strip()
    if text.startswith("/"):
        _pattern, after = _sed_scan_delimited(text, 0)
        if _pattern is None:
            return []
        text = text[after:]
    else:
        match = re.match(r"\d+(?:,\d+)?", text)
        if match:
            text = text[match.end():]
    if not (text.startswith("s") and len(text) >= 2):
        return []
    pattern, after = _sed_scan_delimited(text, 1)
    if pattern is None:
        return []
    replacement, _end = _sed_scan_delimited(text, after - 1)
    if replacement is None:
        return []
    results = [replacement]
    # The replacement itself may contain the delimiter inside a
    # quoted string (retry #25 attempt 3: "gpu_temp": "N/A" — the /
    # in "N/A" closes the strict scan early, truncating the payload
    # before the fabricated values). The text the model wrote still
    # carries the full payload, so also offer the tolerant remainder:
    # everything after the search pattern, minus a trailing delimiter
    # and flags.
    remainder = text[after:]
    trimmed = re.sub(re.escape(text[1]) + r"[a-zA-Z0-9]*$", "", remainder)
    if trimmed != replacement and trimmed.strip():
        results.append(trimmed)
    return results


def _sed_pattern_matches(pattern: str, text: str) -> bool:
    """True when sed would find the pattern: literal text or a regex match.

    sed's default regex is BRE, where ( ) { } + ? | are literal and
    \\( \\) are groups — the opposite of Python's re. Checking both the
    literal string and the Python-regex match covers both dialects: a
    pattern that matches either way is one sed would act on.
    """
    if pattern in text:
        return True
    try:
        return re.search(pattern, text) is not None
    except re.error:
        return False


def _sed_in_place_edits(shell: str) -> list[tuple[str, str]]:
    """(script, file) pairs for `sed -i` in-place edits in a shell string.

    Tokenizes with shlex (heredoc bodies already stripped by the
    caller). A `sed` token at a command position (start of the shell, or
    after && / || / ; / | / sudo) starts an invocation; `-i`,
    `-iSUFFIX`, `--in-place[=SUFFIX]`, and bundles containing `i` mark
    an in-place edit; `-e SCRIPT` (attached or separate) collects a
    script; `-f` is skipped. The first non-flag token is the script
    when no `-e` was given; the rest are files, up to a command
    separator or a redirect. Returns [] when the shell does not
    tokenize or the edit is not in place. A `sed` inside a quoted
    argument (echoed, not run) is not a command position and is skipped;
    a `sed` run through xargs/find -exec is not seen either — both
    noted, not covered.
    """
    try:
        tokens = shlex.split(shell)
    except ValueError:
        return []
    edits: list[tuple[str, str]] = []
    index = 0
    at_command_start = True
    while index < len(tokens):
        token = tokens[index]
        if token in ("&&", "||", ";", "|"):
            at_command_start = True
            index += 1
            continue
        if token == "sudo":
            index += 1
            continue
        if not at_command_start or (token != "sed" and not token.endswith("/sed")):
            at_command_start = False
            index += 1
            continue
        index += 1
        in_place = False
        scripts: list[str] = []
        files: list[str] = []
        while index < len(tokens):
            arg = tokens[index]
            if arg in ("&&", "||", ";", "|") or re.fullmatch(
                r"\d*[<>]+", arg
            ):
                break
            if arg.startswith("-") and arg != "-":
                if arg == "-e":
                    if index + 1 < len(tokens):
                        scripts.append(tokens[index + 1])
                        index += 2
                    else:
                        index += 1
                    continue
                if arg.startswith("-e"):
                    scripts.append(arg[2:])
                    index += 1
                    continue
                if arg.startswith("-f"):
                    index += 1 if len(arg) > 2 else 2
                    continue
                if arg == "--in-place" or arg.startswith("--in-place="):
                    in_place = True
                    index += 1
                    continue
                if arg.startswith("--"):
                    index += 1
                    continue
                if "i" in arg[1:]:
                    in_place = True
                index += 1
                continue
            if not scripts:
                scripts.append(arg)
            else:
                files.append(arg)
            index += 1
        if in_place:
            for script in scripts:
                for target in files:
                    edits.append((script, target))
        at_command_start = True
    return edits


def _sed_noop_errors(
    nodes: list[PlanNode],
    repo_root: str | Path | None,
    goal_text: str | None = None,
    index: Any | None = None,
    modules: _ModuleSourceCache | None = None,
) -> list[str]:
    """Reject sed -i edits whose search pattern never occurs in the file.

    Retry #18 attempt 3 step 1 ran `sed -i 's/def health(self):/.../'`
    on freetalon/api.py, but api.py has no `def health(self):` — sed -i
    with a non-matching pattern is a silent no-op: exit 0, file
    unchanged, and the plan proceeds as if the endpoint were added.
    General: when a bash node uses sed -i (in-place) against a file
    that exists on disk at plan time, the search pattern must occur in
    that file (as literal text or as a regex match); otherwise the edit
    is rejected by name with the grounded move. Scoped to existing
    files whose contents are readable at plan time — an edit to a file
    the plan itself creates is not judged, and a pattern that cannot be
    parsed is skipped (the command would fail at runtime, not
    silently). `perl -pi -e` and other in-place editors are not covered.
    """
    if modules is None:
        modules = _ModuleSourceCache()
    errors: list[str] = []
    root = index.root if index is not None else resolve_repo_root(repo_root)
    grounded = _grounded_move_text(index, goal_text)
    for node in nodes:
        if (node.assigned_claw or "") not in ("bash", "shell_exec"):
            continue
        command = node.inputs.get("command") or node.inputs.get("cmd")
        if not isinstance(command, str) or not command:
            continue
        shell = _strip_heredoc_bodies(command)
        for script, target in _sed_in_place_edits(shell):
            path = _resolve_plan_target(target, root)
            text = modules.source(path)
            if text is None:
                continue
            patterns = _sed_script_patterns(script)
            if not patterns:
                continue
            missing = [p for p in patterns if not _sed_pattern_matches(p, text)]
            if not missing:
                continue
            errors.append(
                f"Planner node '{node.id}' runs sed -i on {target!r}, but "
                f"the search pattern {missing[0]!r} does not occur in the "
                f"file — sed -i with a non-matching pattern changes "
                f"nothing (exit 0, file unchanged). Check the file's real "
                f"contents and edit what is actually there.{grounded}"
            )
            break
    return errors


def _sed_ban_errors(
    nodes: list[PlanNode],
    goal_text: str | None = None,
    index: Any | None = None,
) -> list[str]:
    """Hard-reject sed -i edits of Python files, whatever the pattern.

    Reversal of the retry-#18 pin (approved by Pat 2026-11-19).
    Retry #18 judged sed -i edits case by case: a search pattern
    that occurs in the file passed, and _sed_noop_errors still
    rejects the ones that do not. But a judged-and-passed sed -i is
    still an ungrounded rewrite — it bypasses the anchored-edit
    machinery, its result is never checked against the file's real
    contents before it lands, and sed-shaped edits have clobbered
    modules in the campaign record. So the rule is now categorical:
    any in-place sed (an -i flag, a bundle containing i, -iSUFFIX,
    or --in-place) whose target path ends in .py is rejected by
    name. The ban does not consult the disk — a .py the plan itself
    creates is covered — and it does not reach sed without -i or
    sed -i on non-.py files; those keep their previous behavior,
    the no-op judgment included.
    """
    errors: list[str] = []
    grounded = _grounded_move_text(index, goal_text)
    for node in nodes:
        if (node.assigned_claw or "") not in ("bash", "shell_exec"):
            continue
        command = node.inputs.get("command") or node.inputs.get("cmd")
        if not isinstance(command, str) or not command:
            continue
        shell = _strip_heredoc_bodies(command)
        for _script, target in _sed_in_place_edits(shell):
            if Path(target).suffix.lower() != ".py":
                continue
            errors.append(
                f"Planner node '{node.id}' runs sed -i on {target!r}: "
                f"in-place sed edits of Python files are banned — the "
                f"edit bypasses the anchored-edit machinery, so nothing "
                f"checks it against the file's real contents before it "
                f"lands. Write the code with the scaffold claw, or a "
                f"bash heredoc carrying the full intended content."
                f"{grounded}"
            )
            break
    return errors


def _claw_error(node: PlanNode) -> str | None:
    """Return an error if the node's assigned_claw is not a registered claw."""
    claw = node.assigned_claw or ""
    if claw not in KNOWN_CLAW_NAMES:
        allowed = ", ".join(sorted(KNOWN_CLAW_NAMES))
        return (
            f"Planner node '{node.id}' uses unknown claw {claw!r}. "
            f"assigned_claw must be one of: {allowed}."
        )
    return None


def _criteria_errors(
    node: PlanNode,
    repo_root: str | Path | None = None,
    plan_written: set[str] | None = None,
) -> list[str]:
    """Return every unusable-criterion error for one node."""
    errors: list[str] = []
    criteria = list(node.criteria or [])
    if not criteria:
        return [
            f"Planner node '{node.id}' has no 'criteria': every node needs "
            "at least one measurable criterion (exit_code, file_exists, "
            f"file_matches, metric, or tests_pass). {_CRITERION_SHAPE_EXAMPLE}."
        ]
    for criterion in criteria:
        error = _usable_criterion_error(
            criterion, node, repo_root, plan_written=plan_written
        )
        if error is not None:
            errors.append(
                f"Planner node '{node.id}' has an unusable criterion: {error}."
            )
    return errors


def _suite_criterion_command_errors(nodes: list[PlanNode]) -> list[str]:
    """Reject a test-suite run attached to an exit_code criterion's command.

    Cycle 12 (re-run #8): qwen2.5-coder:14b's accepted plans attached
    the full suite (~477s) as an exit_code criterion's own "command"
    in both arms (on the test-writing node in Arm 1, on the edit node
    in Arm 3). A criterion command is run by the measurement step
    under CRITERION_COMMAND_TIMEOUT_S (measure._eval_exit_code), so a
    suite run there can only time out — and a measurement timeout is
    judged RETRY (the timeout path never re-plans), so both runs
    repeated the timeout and escalated with the suite never
    completing a run anywhere. The suite has two sound placements
    and the error names both: as the node's OWN command (where the
    executor's suite floor gives it room), measured by an exit_code
    criterion carrying no command of its own; or as a tests_pass
    criterion, the type built for suites.

    Detection is the executor's own suite definition,
    _command_runs_full_suite — the same judgment that raises a suite
    node's timeout floor — so "suite run" means one thing in the
    codebase: unittest discovery, a bare unittest run, or an
    unscoped pytest run. A scoped run (one test module, one test
    file, one node id) is a quick probe and is untouched, as are the
    recorded probe commands (curl, grep, nvidia-smi). The rejection
    is cheap (registered in _collect_plan_error_records): moving the
    suite from the criterion onto the node's own command is a
    mechanical relocation, the placeholder_value rationale.
    """
    budget = (
        f"{int(CRITERION_COMMAND_TIMEOUT_S)}s"
        if float(CRITERION_COMMAND_TIMEOUT_S).is_integer()
        else f"{CRITERION_COMMAND_TIMEOUT_S}s"
    )
    errors: list[str] = []
    for node in nodes:
        for criterion in node.criteria or []:
            if not isinstance(criterion, dict):
                continue
            if criterion.get("type") != CRITERION_EXIT_CODE:
                continue
            command = criterion.get("command")
            if not isinstance(command, str) or not command.strip():
                continue
            if not _command_runs_full_suite(command):
                continue
            errors.append(
                f"Planner node '{node.id}' has an unusable criterion: "
                f"its exit_code criterion command {command!r} runs the "
                "full test suite — a criterion command is run by the "
                f"measurement step under a {budget} timeout, so a suite "
                "run attached to a criterion can only time out, and a "
                "measurement timeout is retried rather than re-planned. "
                "Run the suite as the node's own command instead and "
                "measure it with an exit_code criterion carrying NO "
                "command of its own, or use a tests_pass criterion "
                "naming the suite this node runs."
            )
    return errors


def _command_errors(
    node: PlanNode, repo_root: str | Path | None = None
) -> list[str]:
    """Return every malformed-command error for a bash/shell_exec node."""
    if node.assigned_claw not in ("bash", "shell_exec"):
        return []
    return [
        f"Planner node '{node.id}' has an invalid bash command: {error}."
        for error in _validate_bash_command(node, repo_root)
    ]


def _grounding_error(
    node: PlanNode, index: Any, plan_written: Collection[str] | None = None
) -> str | None:
    """Return an error if a scaffold node duplicates existing code (fix 1)."""
    if node.assigned_claw not in ("scaffold", "file_writer"):
        return None
    target = (
        node.inputs.get("file_path")
        or node.inputs.get("path")
        or (node.outputs[0] if node.outputs else "")
    )
    if not isinstance(target, str) or not target:
        return None
    error = duplicate_scaffold_error(target, index)
    if error is not None:
        # Campaign build #20: a module-stem rejection is waived for
        # a create inside a package the plan itself creates (see
        # _duplicate_code_new_package_exempt). The standing-tree
        # check is unchanged; the waiver reads the plan, which is
        # the only place the new package's existence is a fact at
        # plan time.
        if plan_written and _duplicate_code_new_package_exempt(
            target, index, plan_written
        ):
            return None
        return f"Planner node '{node.id}' duplicates existing code: {error}."
    return None


def _duplicate_code_new_package_exempt(
    target: str, index: Any, plan_written: Collection[str]
) -> bool:
    """True when a duplicate_code module-stem rejection names a new package's own module.

    Campaign build #20. The held-out screening set measured the
    validator rejecting freetalon/jobqueue/store.py and server.py
    as duplicates of freetalon/pairing/store.py / server.py — the
    contract-correct plan for a SECOND service package failed
    planning terminally in both baseline runs (held-out task A
    0/24, no code written). The rejection is waived only when
    every one of these holds:

    - the stem is an existing module stem but NOT a route name —
      route collisions are never waived (api/health.py duplicating
      GET /health is the original fix-1 case);
    - the target's directory is not already a package in the
      standing tree (no __init__.py there on disk);
    - the plan itself writes that directory's __init__.py — the
      plan creates the package, the same fact the dunder exemption
      in duplicate_scaffold_error rests on (every package directory
      carries its OWN __init__.py);
    - no existing module of the same stem lives in the target's
      package lineage (the same package tree, either nesting
      direction): a create nested inside the existing module's own
      package tree, or in its parent package, keeps the rejection.
      Every stem of the top-level freetalon package is an ancestor
      of everything under freetalon/, so the /health dodge (a new
      file re-implementing a core module instead of extending it)
      stays closed.
    """
    candidate = Path(target)
    stem = candidate.stem
    if not stem or stem not in index.modules:
        return False
    if stem in index.route_names():
        return False
    try:
        inside_repo = candidate.is_absolute() and candidate.is_relative_to(index.root)
    except AttributeError:  # pragma: no cover - Python < 3.9
        inside_repo = False
    if not inside_repo:
        return False
    rel = candidate.relative_to(index.root)
    candidate_dir = rel.parent
    if not candidate_dir.parts:
        return False
    if (index.root / candidate_dir / "__init__.py").exists():
        return False
    init_rel = (candidate_dir / "__init__.py").as_posix()
    written_rel: set[str] = set()
    for written in plan_written:
        path = Path(written)
        if path.is_absolute():
            try:
                written_rel.add(path.relative_to(index.root).as_posix())
            except ValueError:
                continue
        else:
            written_rel.add(path.as_posix())
    if init_rel not in written_rel:
        return False
    return not any(
        package_lineage_overlap(Path(existing).parent.parts, candidate_dir.parts)
        for existing in index.modules[stem]
    )


def _tmp_write_errors(
    nodes: list[PlanNode], index: Any, goal_text: str | None
) -> list[str]:
    """Reject route-goal plans that write their deliverable to /tmp.

    When the goal names an existing API route, the work belongs in the
    serving module or the workspace — a /tmp scratch file is a stand-in,
    not the deliverable. (Retry #6 attempt 2 wrote a Flask app to
    /tmp/freetalon/api.py instead of extending freetalon/api.py, and it
    passed route engagement because the /tmp path contains the module
    name as a substring.) General: any write node targeting /tmp on a
    route goal is flagged, naming the serving module(s).

    Every write counts, not only a command that IS a single literal
    write: retry #18 attempt 2 step 3 ran `curl ... | jq . >
    /tmp/health_response.json` inside a compound command, and the old
    check — which only recognized a command that is one echo/printf
    write or one heredoc — never saw the redirect. The written paths
    come from _node_written_paths (scaffold target, heredoc targets,
    and every redirect in the shell, heredoc bodies and quoted
    segments stripped first), so a redirect in any segment of a piped
    or &&-chained command is flagged. (Cycle 10: tee targets are in
    the written set too, so a tee write to /tmp is flagged like a
    redirect.)
    """
    if not goal_text:
        return []
    named = _routes_named_in_goal(goal_text, index)
    if not named:
        return []
    modules = ", ".join(sorted({module for _, module in named}))
    errors: list[str] = []
    for node in nodes:
        for target in sorted(_node_written_paths(node)):
            if target == "/tmp" or target.startswith("/tmp/"):
                errors.append(
                    f"Planner node '{node.id}' writes to {target!r} — for a "
                    f"route goal the work belongs in the serving module "
                    f"({modules}) or the workspace, not a /tmp scratch file. "
                    f"Extend {modules} instead."
                )
                break
    return errors


def _heredoc_bodies(command: str) -> list[str]:
    """The bodies of every heredoc in a bash command (file content, not shell)."""
    bodies: list[str] = []
    rest = command
    while True:
        match = _STRIP_HEREDOC_RE.search(rest)
        if not match:
            return bodies
        tail = rest[match.end() :]
        lines = tail.splitlines(keepends=True)
        marker = match.group("marker")
        marker_idx = next(
            (i for i, line in enumerate(lines) if line.strip() == marker), None
        )
        if marker_idx is None:
            # Unterminated heredoc: the shell reads to EOF (with a warning)
            # and writes what it got, so the rest of the command IS the
            # body. (Retry #15 attempt 2: the Flask heredoc had no closing
            # EOF line, so the old code returned no body and the framework
            # rule never saw the Flask app.)
            bodies.append("".join(lines[1:]))
            return bodies
        bodies.append("".join(lines[1:marker_idx]))
        rest = "".join(lines[marker_idx + 1 :])


def _framework_errors(
    nodes: list[PlanNode], index: Any, goal_text: str | None
) -> list[str]:
    """Reject route-goal plans that write a different web framework.

    When the goal names an existing API route, the serving module's
    framework is the stack: a node that writes a Flask app for a route
    served by an http.server module is inventing a stack the repo does
    not use (retry #7 attempts 2-3 wrote a Flask app for /health,
    which freetalon/api.py serves with stdlib http.server). General:
    any written content (scaffold content, or a heredoc body) that
    imports OR uses a web framework different from the serving
    module's. Use counts as well as imports: retry #18 attempt 2's
    heredoc wrote @app.route + jsonify with no import statement, so
    the import-only check never saw the Flask app.
    """
    if not goal_text:
        return []
    named = _routes_named_in_goal(goal_text, index)
    if not named:
        return []
    serving: dict[str, str] = {}
    for route, module in named:
        serving.setdefault(module, route)
    errors: list[str] = []
    for module, route in sorted(serving.items()):
        serving_framework = index.frameworks.get(module)
        if not serving_framework:
            continue
        # Retry #13: the rejection named http.server but the model
        # treated "write a Flask app" as the grounded move and elaborated
        # it across repair rounds. Name the grounded move concretely --
        # extend the serving module in place, adding a branch to the
        # handler that already serves the route -- the way the anti-fake
        # rejection names the grounded move (retry #5).
        grounded = _grounded_move_sentence(
            route,
            str(index.root / module),
            index.api_port,
            index.route_handlers.get(route),
        )
        for node in nodes:
            written: list[str] = []
            if node.assigned_claw in ("scaffold", "file_writer"):
                content = node.inputs.get("content")
                if isinstance(content, str):
                    written.append(content)
            elif node.assigned_claw in ("bash", "shell_exec"):
                command = node.inputs.get("command") or node.inputs.get("cmd")
                if isinstance(command, str):
                    written.extend(_heredoc_bodies(command))
            for content in written:
                found = framework_in_text(content)
                if found is not None and found != serving_framework:
                    errors.append(
                        f"Planner node '{node.id}' writes a {found} app — do "
                        f"NOT write a {found} app. {grounded} {route} is "
                        f"served by {module}, which is built on "
                        f"{serving_framework}. Do not rewrite it in a "
                        f"different web framework."
                    )
                    break
    return errors


_ABS_PATH_RE = re.compile(r"/[^\s\"';&|]+")


def _wrong_location_errors(
    nodes: list[PlanNode], index: Any, workspace: str | None
) -> list[str]:
    """Reject repo module/test paths named under the workspace root.

    The planner prompt names the workspace (from the TaskIntent
    constraints), and the model sometimes uses it as the repo root:
    retry #9 node-1 ran head/grep against
    /home/seeker/freetalon-workspace/freetalon/api.py — a path that does
    not exist — because the workspace was the only directory it had been
    told. The workspace holds run outputs and generated files, not code:
    a path under the workspace that runs inside a repo tree
    (``freetalon/...`` or ``tests/...``) is a wrong-location hit,
    rejected by name with the repo root as the correct location.
    Genuine generated files (test_health.py, health.json, squares.py)
    are not flagged — they sit at the workspace root, not inside a repo
    tree — and a workspace path that actually exists on disk is not
    flagged either: only a nonexistent workspace copy of a repo-tree
    path counts. Heredoc bodies are stripped before scanning a bash
    command: a path inside file content the node is writing is data,
    not a file the node reads. (Retry #9 node-2 named
    freetalon/tests/test_api.py under the workspace; the repo has no
    freetalon/tests/ — its tests live at repo-root tests/ — but the
    path is still a repo-tree path under the workspace, so it is
    flagged the same way.)
    """
    if not workspace:
        return []
    ws = str(workspace).rstrip("/")
    errors: list[str] = []
    for node in nodes:
        candidates: list[str] = []
        claw = node.assigned_claw or ""
        if claw in ("scaffold", "file_writer"):
            target = (
                node.inputs.get("file_path")
                or node.inputs.get("path")
                or (node.outputs[0] if node.outputs else "")
            )
            if isinstance(target, str) and target:
                candidates.append(target)
        elif claw in ("bash", "shell_exec"):
            command = node.inputs.get("command") or node.inputs.get("cmd")
            if isinstance(command, str) and command:
                candidates.append(_strip_heredoc_bodies(command))
        candidates.extend(str(item) for item in node.outputs)
        for criterion in node.criteria or []:
            if isinstance(criterion, dict) and isinstance(
                criterion.get("path"), str
            ):
                candidates.append(criterion["path"])
        seen: set[str] = set()
        for text in candidates:
            for match in _ABS_PATH_RE.finditer(text):
                path = match.group(0).rstrip("),.")
                if path in seen:
                    continue
                seen.add(path)
                if not (path == ws or path.startswith(ws + "/")):
                    continue
                rel = path[len(ws) + 1 :] if path != ws else ""
                first = rel.split("/", 1)[0] if rel else ""
                if first not in ("freetalon", "tests"):
                    continue
                if Path(path).exists():
                    continue
                counterpart = index.root / rel
                errors.append(
                    f"Planner node '{node.id}' names {path!r} — a repo "
                    f"module/test path under the workspace. The workspace "
                    f"({ws}) holds run outputs and generated files, not "
                    f"code: the repo root is {index.root}, so the code path "
                    f"is {counterpart}. Use the repo path, not the "
                    f"workspace path."
                )
    return errors


_MKDIR_ARGS_RE = re.compile(r"\bmkdir\b(?P<args>[^;&|\n]*)")


def _mkdir_created_targets(command: str) -> set[str]:
    """Literal directory paths a bash command creates with mkdir.

    Heredoc bodies and quoted strings are stripped first: a mkdir
    inside file content or an echo string is data, not a command.
    Only literal targets count — a path carrying shell expansion
    ($, backtick, glob) expands to a name the validator cannot
    know, so it is not credited (the same rule _node_written_paths
    applies to write targets).
    """
    shell = _strip_heredoc_bodies(command)
    unquoted = re.sub(r"'[^']*'|\"[^\"]*\"", "", shell)
    created: set[str] = set()
    for match in _MKDIR_ARGS_RE.finditer(unquoted):
        for token in match.group("args").split():
            if token.startswith("-"):
                continue
            if any(char in token for char in "$`*?[]"):
                continue
            created.add(token)
    return created


def _plan_created_directories(
    nodes: list[PlanNode], root: Path
) -> dict[str, set[str]]:
    """Map node id -> repo-relative directories that node creates.

    Only bash/shell_exec nodes can create a directory (a mkdir in
    their command). Directories outside the repo tree are irrelevant
    to the missing-directory check and are dropped.
    """
    created: dict[str, set[str]] = {}
    for node in nodes:
        if getattr(node, "assigned_claw", "") not in ("bash", "shell_exec"):
            continue
        inputs = getattr(node, "inputs", None) or {}
        command = inputs.get("command") or inputs.get("cmd")
        if not isinstance(command, str) or not command:
            continue
        dirs = {
            rel
            for target in _mkdir_created_targets(command)
            if (rel := _repo_relative_target(target, root)) is not None
        }
        if dirs:
            created[node.id] = dirs
    return created


def _ancestor_node_ids(nodes: list[PlanNode]) -> dict[str, set[str]]:
    """Map node id -> the ids it transitively depends on."""
    by_id = {node.id: node for node in nodes}
    ancestors: dict[str, set[str]] = {}

    def collect(node_id: str, seen: set[str]) -> set[str]:
        found: set[str] = set()
        node = by_id.get(node_id)
        if node is None:
            return found
        # Lenient node views (the duplicate-keys path) carry no
        # depends_on: they get no ancestors, hence no mkdir credit —
        # that path only enriches an already-certain rejection.
        for dep in getattr(node, "depends_on", None) or []:
            if dep in by_id and dep not in seen:
                found.add(dep)
                found |= collect(dep, seen | {dep})
        return found

    for node in nodes:
        ancestors[node.id] = collect(node.id, {node.id})
    return ancestors


def _directory_is_created(parent_rel: str, created: set[str]) -> bool:
    """True if a credited mkdir creates ``parent_rel``.

    ``mkdir -p D`` creates D and every ancestor of D (but not D's
    children), so a write is covered when its parent directory is
    a created directory or an ancestor of one.
    """
    return any(
        parent_rel == directory or directory.startswith(parent_rel + "/")
        for directory in created
    )


def _missing_directory_errors(
    nodes: list[PlanNode],
    repo_root: str | Path | None,
    index: Any | None = None,
) -> list[str]:
    """Reject writes to a repo-tree directory that does not exist.

    Retry #18 attempts 2-3 both wrote their test file to
    freetalon/tests/test_api.py — a directory that does not exist (repo
    tests live at repo-root tests/), and nothing named it: the
    wrong-location rule only flags paths under the workspace, and the
    code-append parse check only names the file's syntax. A write whose
    parent directory is missing can never land: the heredoc fails at
    execution, or the file is created somewhere the suite never looks.
    General: any write node (scaffold file_path, bash heredoc or
    redirect) targeting a path under a repo tree (freetalon/ or tests/)
    whose parent directory does not exist on disk is rejected by name,
    with the correct location. Genuine generated files at the workspace
    root and paths that actually exist on disk are not flagged.

    Disk-independent: the target is resolved to its repo-relative form
    first (an absolute fixture path outside this checkout reads this
    checkout's copy), so the check answers the same on seeker7 and in
    CI.

    Executor alignment (2026-11-19, the pairing proof arm): the two
    write claws differ, so the check does too. The scaffold claw
    creates parent directories itself (tool_registry's scaffold
    handler runs parent.mkdir(parents=True, exist_ok=True) before
    writing), so a scaffold write into a new directory LANDS — it is
    not rejected for a missing parent, except freetalon/tests/ below,
    which is not merely missing but the wrong location. The bash claw
    runs a real shell, where a heredoc/redirect into a missing
    directory fails outright — those writes stay rejected UNLESS the
    plan itself creates the directory: a mkdir in a step the write
    transitively depends on (or earlier in the write's own command)
    is credited, because the executor runs dependencies first. The
    proof arm's model did exactly that (step_1 mkdir -p, every write
    depending on it) and was still rejected three times running —
    the check's own hint said "create the directory first" but the
    directory the plan created was never credited.
    """
    root = index.root if index is not None else resolve_repo_root(repo_root)
    created_by = _plan_created_directories(nodes, root)
    ancestors = _ancestor_node_ids(nodes)
    errors: list[str] = []
    for node in nodes:
        credited: set[str] = set()
        for ancestor in ancestors.get(node.id, set()):
            credited |= created_by.get(ancestor, set())
        credited |= created_by.get(node.id, set())
        for target in sorted(_node_written_paths(node)):
            rel = _repo_relative_target(target, root)
            if rel is None:
                continue
            parent = root / Path(rel).parent
            if parent.exists():
                continue
            if _directory_is_created(Path(rel).parent.as_posix(), credited):
                continue
            if rel.startswith("freetalon/tests/"):
                test_name = rel[len("freetalon/tests/"):]
                hint = (
                    f"Repo tests live at {root}/tests/, not freetalon/tests/ — "
                    f"write the test file to {root}/tests/{test_name}."
                )
            elif node.assigned_claw in ("scaffold", "file_writer"):
                # The scaffold claw creates the parent directory at
                # execution (see docstring), so this write lands.
                continue
            else:
                hint = (
                    f"Create the directory first — a bash step running "
                    f"mkdir -p that this step depends on — or write under "
                    f"an existing directory in the repo (repo root {root})."
                )
            errors.append(
                f"Planner node '{node.id}' writes to {target!r}, but its "
                f"directory {str(parent)!r} does not exist in the repo. {hint}"
            )
            break
    return errors


_REDIRECT_RE = re.compile(r"(?:^|[\s;&|])(?:\d+)?>>?\s*(?P<target>[^\s;&|]+)")


_DOWNLOAD_TARGET_RE = re.compile(
    r"(?:-o|-O|--output|--output-document)[=\s]+"
    r"(\"[^\"]+\"|'[^']+'|[^\s;|&]+)"
)


_DD_TARGET_RE = re.compile(r"\bof=(\"[^\"]+\"|'[^']+'|[^\s;|&]+)")


_TEE_WRITTEN_RE = re.compile(r"\btee\s+(?:-\w+\s+)*(\"[^\"]+\"|'[^']+'|[^\s;|&]+)")


_WRITE_SEGMENT_SPLIT_RE = re.compile(r"&&|\|\||;|\|")


_EXPANSION_CHARS = "$`"


def _unquote_shell_target(token: str) -> str:
    if len(token) >= 2 and token[0] == token[-1] and token[0] in "\"'":
        return token[1:-1]
    return token


def _bash_extra_write_targets(command: str) -> set[str]:
    """Write targets of a bash command beyond redirects/heredocs.

    Download targets are credited only in a segment whose program is
    curl or wget — a bare -o on some other program takes no file
    argument (unzip -o names no output), so crediting it would invent
    a write. Tee targets are scanned on the heredoc-stripped shell,
    so a 'tee' inside file content is not a command. cp/mv credit
    only the destination (the last token of the segment); touch
    credits its file argument.
    """
    targets: set[str] = set()

    def _add(token: str) -> None:
        target = _unquote_shell_target(token.strip())
        if (
            target
            and not target.startswith("/dev/")
            and not any(char in target for char in _EXPANSION_CHARS)
            and "*" not in target
            and "?" not in target
        ):
            targets.add(target)

    stripped = _strip_heredoc_bodies(command)
    for match in _TEE_WRITTEN_RE.finditer(stripped):
        _add(match.group(1))
    for match in _DD_TARGET_RE.finditer(stripped):
        _add(match.group(1))
    for segment in _WRITE_SEGMENT_SPLIT_RE.split(stripped):
        tokens = segment.split()
        while tokens and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tokens[0]):
            tokens = tokens[1:]
        if not tokens:
            continue
        program = tokens[0].rsplit("/", 1)[-1]
        if program in ("curl", "wget"):
            for match in _DOWNLOAD_TARGET_RE.finditer(segment):
                _add(match.group(1))
        elif program in ("cp", "mv") and len(tokens) >= 3:
            _add(tokens[-1])
        elif program == "touch" and len(tokens) >= 2:
            for token in tokens[1:]:
                if not token.startswith("-"):
                    _add(token)
    return targets


def _node_written_paths(node: PlanNode) -> set[str]:
    """Paths a node writes: scaffold target, bash redirect/heredoc targets.

    A node's "outputs" list is NOT evidence — it is a claim about what
    the node produces, and a fake plan lists a file there without ever
    creating it (retry #8: node-1 listed health.json in outputs while
    echoing its answer to stdout). Only a real write counts: the scaffold
    claw's file_path, a redirect, or a heredoc target. Cycle 10: the
    bash branch also credits the shell's other deterministic write
    forms (download targets, tee, dd of=, cp/mv, touch — see
    _bash_extra_write_targets), mirroring what the executor's shell
    actually performs.
    """
    written: set[str] = set()
    claw = node.assigned_claw or ""
    if claw in ("scaffold", "file_writer"):
        target = (
            node.inputs.get("file_path")
            or node.inputs.get("path")
            or (node.outputs[0] if node.outputs else "")
        )
        if isinstance(target, str) and target:
            written.add(target)
    elif claw in ("bash", "shell_exec"):
        command = node.inputs.get("command") or node.inputs.get("cmd")
        if isinstance(command, str) and command:
            for match in _STRIP_HEREDOC_RE.finditer(command):
                written.add(match.group("target"))
            stripped = _strip_heredoc_bodies(command)
            unquoted = re.sub(r"'[^']*'|\"[^\"]*\"", "", stripped)
            for match in _REDIRECT_RE.finditer(unquoted):
                target = match.group("target")
                if target and not target.startswith("/dev/"):
                    written.add(target)
            written.update(_bash_extra_write_targets(command))
    return written


def _node_command_mentions_path(node: PlanNode, path: str) -> bool:
    """True if a bash node's command names the path — it runs or reads the file.

    Heredoc bodies are stripped first: a path inside file content the node
    is writing is data, not a file the node runs.
    """
    if node.assigned_claw not in ("bash", "shell_exec"):
        return False
    command = node.inputs.get("command") or node.inputs.get("cmd")
    if not isinstance(command, str):
        return False
    shell = _strip_heredoc_bodies(command)
    return path in shell or shell.endswith("/" + path)


def _path_exists_on_disk(path: str, repo_root: str | Path | None) -> bool:
    """True if the path already exists on disk at plan time.

    Absolute paths are checked as-is; relative paths resolve against the
    repo root (the checkout holding this package when repo_root is None).
    """
    candidate = Path(path)
    if candidate.is_absolute():
        return candidate.exists()
    return (resolve_repo_root(repo_root) / candidate).exists() or candidate.exists()


def _unwritten_file_errors(
    nodes: list[PlanNode], repo_root: str | Path | None
) -> list[str]:
    """Reject file_exists criteria on paths the plan never produces.

    A file_exists criterion on a path no node writes is unmeasurable by
    construction — the measurement can only ever report "does not exist".
    (Retry #8: node-1 echoed a JSON answer to STDOUT and claimed
    file_exists on health.json, a file the command never writes; the
    static stand-in rule did not fire because there was no redirect, and
    only execution caught it as UNMEASURABLE.) The criterion path must be
    written by some node in the plan (scaffold file_path, bash redirect,
    or heredoc target — the check looks at the whole plan's writes, so a
    later node may check a file an earlier node wrote), named in a node's
    bash command (the node runs or reads the file), or already exist on
    disk at plan time. Listing the path in a node's "outputs" alone does
    not count — outputs is a claim, not a write. Nodes with an unknown
    claw are skipped: the claw error already rejects them, and they
    cannot write anything.
    """
    written: set[str] = set()
    for node in nodes:
        written.update(_node_written_paths(node))
    errors: list[str] = []
    for node in nodes:
        if (node.assigned_claw or "") not in KNOWN_CLAW_NAMES:
            continue
        for criterion in node.criteria or []:
            if not isinstance(criterion, dict):
                continue
            if criterion.get("type") != CRITERION_FILE_EXISTS:
                continue
            path = criterion.get("path")
            if not isinstance(path, str) or not path:
                continue  # _usable_criterion_error already flags this
            if any(_same_path(path, target) for target in written):
                continue
            if any(_node_command_mentions_path(other, path) for other in nodes):
                continue
            if _path_exists_on_disk(path, repo_root):
                continue
            errors.append(
                f"Planner node '{node.id}' has a file_exists criterion on "
                f"{path!r}, but no node in the plan writes that file and it "
                "does not exist on disk — the file would be unmeasurable. A "
                f"file_exists criterion must {_FILE_CRITERION_GUIDANCE}. "
                "Listing the path in 'outputs' does not "
                "count: echoing an answer to stdout does not create the file."
            )
    return errors


def _unwritten_file_matches_errors(
    nodes: list[PlanNode], repo_root: str | Path | None
) -> list[str]:
    """Reject file_matches criteria on paths the plan never produces.

    The file_matches twin of _unwritten_file_errors (cycle 10).
    file_exists has had the plan-level check since retry #8;
    file_matches never did, so a file_matches path carried only by a
    node's "outputs" claim passed validation although nothing in the
    plan writes the file and the measurement could only ever report
    "does not exist" (the outputs-only hole: re-run #7's Qwen verify
    nodes named a workspace health_response.json that no node's
    command writes — a bare `curl` to stdout creates no file). The
    crediting rule is the same as file_exists': written by some node
    in the plan (the extended _node_written_paths set), named in a
    node's bash command, or already on disk. An outputs listing alone
    does not count.
    """
    written: set[str] = set()
    for node in nodes:
        written.update(_node_written_paths(node))
    errors: list[str] = []
    for node in nodes:
        if (node.assigned_claw or "") not in KNOWN_CLAW_NAMES:
            continue
        for criterion in node.criteria or []:
            if not isinstance(criterion, dict):
                continue
            if criterion.get("type") != CRITERION_FILE_MATCHES:
                continue
            path = criterion.get("path")
            if not isinstance(path, str) or not path:
                continue  # _usable_criterion_error already flags this
            if (
                "sha256" not in criterion
                and "json_keys" not in criterion
                and "pattern" not in criterion
            ):
                continue  # _usable_criterion_error already flags this
            if any(_same_path(path, target) for target in written):
                continue
            if any(_node_command_mentions_path(other, path) for other in nodes):
                continue
            if _path_exists_on_disk(path, repo_root):
                continue
            errors.append(
                f"Planner node '{node.id}' has a file_matches criterion on "
                f"{path!r}, but no node in the plan writes that file and it "
                "does not exist on disk — the file would be unmeasurable. A "
                f"file_matches criterion must {_FILE_CRITERION_GUIDANCE}. "
                "Listing the path in 'outputs' does not "
                "count: echoing an answer to stdout does not create the file."
            )
    return errors


_PLACEHOLDER_MARKER_RE = re.compile(r"placeholder", re.IGNORECASE)


_PLACEHOLDER_REPLACE_RE = re.compile(
    r"replace|todo|implement|fill in|actual implementation", re.IGNORECASE
)


def _is_placeholder_stub(content: str) -> bool:
    """True when content is a placeholder marker plus a trivial code stub.

    Retry #23 replan output 3 step-1 scaffolded api.py with a
    "placeholder, replace with actual implementation" comment plus a
    two-line `def health(): return {...}` stub. The placeholder guard
    only fires on comment/docstring-only content, so a stub the model
    itself labels as a placeholder sailed through. A write that (a)
    carries a comment saying it is a placeholder to be replaced and
    (b) contains at most three lines of real code is the same defect:
    the author admits the implementation is not there. A real
    implementation that merely mentions "placeholder" in a comment is
    not flagged — it has more than three lines of code.
    """
    has_placeholder_word = False
    has_replace_word = False
    code_lines = 0
    for line in content.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith(("#", "//")):
            if _PLACEHOLDER_MARKER_RE.search(stripped):
                has_placeholder_word = True
            if _PLACEHOLDER_REPLACE_RE.search(stripped):
                has_replace_word = True
            continue
        code_lines += 1
    return has_placeholder_word and has_replace_word and code_lines <= 3


def _placeholder_scaffold_errors(
    nodes: list[PlanNode],
    repo_root: str | Path | None,
    index: Any | None = None,
    goal_text: str | None = None,
) -> list[str]:
    """Reject scaffolds that overwrite an existing code file with placeholder content.

    String view of _placeholder_scaffold_error_records (kept for the
    callers that compose message lists); the records carry the codes
    (placeholder_scaffold vs placeholder_stub — the repair loop treats
    them differently, see _call_llm_with_repair).
    """
    return [
        record.message
        for record in _placeholder_scaffold_error_records(
            nodes, repo_root, index=index, goal_text=goal_text
        )
    ]


def _placeholder_scaffold_error_records(
    nodes: list[PlanNode],
    repo_root: str | Path | None,
    index: Any | None = None,
    goal_text: str | None = None,
) -> list[PlanError]:
    """Reject scaffolds that overwrite an existing code file with placeholder content.

    A scaffold whose content is comments and/or a docstring — no code —
    must never overwrite a module that already exists: retry #14's v3
    replan scaffolded freetalon/api.py with "# Placeholder for health
    endpoint logic." (219 lines -> 1 line) and the loop never noticed,
    because scaffold nodes reported no exit code. The error names the
    file and the fact that the content is a placeholder. A scaffold
    creating a NEW file with a comment stub is still allowed — that is
    how scaffolding starts — so the rule fires only when the target
    already exists in the repo the plan targets. Existence is resolved
    repo-relatively (the _resolve_plan_target rule), never from a raw
    absolute path, so the same plan is judged identically on any
    machine. General: any code file, any route goal.
    When the goal names an existing route, the error also names the
    grounded move (extend the serving module, write real tests, curl
    the live API port), like the stand-in rejection does: the repair
    round is pointed TOWARD the real work, not just away from the
    placeholder.
    """
    records: list[PlanError] = []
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
        if node.assigned_claw not in ("scaffold", "file_writer"):
            continue
        target = (
            node.inputs.get("file_path")
            or node.inputs.get("path")
            or (node.outputs[0] if node.outputs else "")
        )
        content = node.inputs.get("content")
        if not isinstance(target, str) or not target:
            continue
        if not isinstance(content, str):
            continue
        if not is_code_path(target):
            continue
        stub = False
        if not is_placeholder_content(content):
            # Retry #23: a stub the model itself labels as a placeholder
            # (marker comment + a trivial function) is the same defect
            # as a comment-only stub — the implementation is not there.
            if not _is_placeholder_stub(content):
                continue
            stub = True
        # Existence is judged against the repo the plan targets, not
        # the raw path: an absolute target naming a repo file resolves
        # repo-relatively (the _resolve_plan_target rule), so the same
        # plan validates identically on any machine. The raw-path check
        # fired on seeker7 but not in CI for the retry-#23 output-3
        # fixture, whose absolute /home/seeker/... target does not
        # exist on a GitHub runner (hosted run 44140283101 rejected
        # output 3 with 2 errors; seeker7 rejected it with 3).
        if not _resolve_plan_target(target, resolve_repo_root(repo_root)).exists():
            continue
        if stub:
            records.append(
                PlanError(
                    code="placeholder_stub",
                    message=(
                        f"Planner node '{node.id}' scaffolds {target!r} with a "
                        "placeholder stub (a 'placeholder' comment saying to "
                        "replace it, plus only a trivial stub function — no real "
                        "implementation) — that would overwrite the existing "
                        "module with a stub instead of implementing it. Write "
                        "real code in the module (scaffold claw with real code, "
                        "or a bash heredoc) and verify it by running the tests "
                        f"and curling the live service.{grounded}"
                    ),
                    node_id=node.id,
                )
            )
            continue
        records.append(
            PlanError(
                code="placeholder_scaffold",
                message=(
                    f"Planner node '{node.id}' scaffolds {target!r} with placeholder "
                    "content only (comments and/or a docstring, no code) — that would "
                    "overwrite the existing module with a comment stub instead of "
                    "implementing it. Write real code in the module (scaffold claw "
                    "with real code, or a bash heredoc) and verify it by running the "
                    f"tests and curling the live service.{grounded}"
                ),
                node_id=node.id,
            )
        )
    return records


_ECHO_ESCAPES = {
    "n": "\n",
    "t": "\t",
    "r": "\r",
    "\\": "\\",
    '"': '"',
    "'": "'",
}


_ECHO_BODY_PATTERN = r"(?:'[^']*'|\"(?:\\.|[^\"\\])*\"|[^>\"'])*?"


_ECHO_WRITE_RE = re.compile(
    r"(?:^|[;&|]\s*)(?:echo|printf)\s+(?P<body>" + _ECHO_BODY_PATTERN + r")\s*(?P<op>>{1,2})\s*(?P<target>[^\s;&|]+)",
    re.DOTALL,
)


_TEST_RUN_RE = re.compile(
    r"python3?\s+(?:-m\s+unittest|\S*test_\w+\.py)|pytest\b"
)


def _interpret_echo_escapes(text: str) -> str:
    """Interpret backslash escapes the way the executor's shell echo does.

    Bash commands run under /bin/sh (dash), whose echo interprets \\n,
    \\t, \\\\, and friends. Retry #16 node-2 echoed 'def health():\\nreturn
    "OK"' and the file received two lines, not one literal backslash-n —
    so plan-time validation must decode the escapes the same way, or it
    validates a different file than execution produces.
    """
    out: list[str] = []
    index = 0
    while index < len(text):
        char = text[index]
        if char == "\\" and index + 1 < len(text) and text[index + 1] in _ECHO_ESCAPES:
            out.append(_ECHO_ESCAPES[text[index + 1]])
            index += 2
        else:
            out.append(char)
            index += 1
    return "".join(out)


_TEE_TARGET_RE = re.compile(r"\btee\s+(?P<append>-a\s+)?(?P<target>[^\s;|&<>]+)")


_HEREDOC_START_RE = re.compile(
    r"<<-?\s*['\"]?(?P<marker>[A-Za-z_][A-Za-z0-9_]*)['\"]?"
)


def _heredoc_body_for_marker(command: str, marker: str, start: int) -> str | None:
    """The body of the heredoc whose head ends at ``start``.

    Lines after the head line, up to the line that is exactly the
    marker; an unterminated heredoc's body is the rest of the command
    (the shell reads to EOF — the same rule _heredoc_bodies uses).
    None when there is no line after the head at all.
    """
    head_end = command.find("\n", start)
    if head_end == -1:
        return None
    lines = command[head_end + 1 :].splitlines(keepends=True)
    for idx, line in enumerate(lines):
        if line.strip() == marker:
            return "".join(lines[:idx])
    return "".join(lines)


def _bash_code_writes(command: str) -> list[tuple[str, str, bool]]:
    """Every (target, content, is_append) code write in a bash command.

    Heredocs (body verbatim — a quoted marker means no escape
    interpretation) and echo/printf redirects (quoted segments only,
    with dash-echo escapes interpreted — the same rule _literal_write
    uses for a single write). Unquoted echo bodies are not extracted:
    they may hold variables or globs, not a literal the model wrote.
    Returns [] when the command writes nothing extractable.

    Tee writes are extracted too (A/B refactor, defect 3): in
    ``tee TARGET <<M`` and ``cat <<M | tee TARGET`` the heredoc body
    lands in TARGET with no ``cat > TARGET`` head for the pairing
    below to see, so the write used to be invisible to every consumer
    of this function — the payload parse check, the placeholder check,
    and the stand-in check all missed it (the /tmp rule noted the same
    blind spot for redirect scans). A tee match inside a cat-heredoc
    body is file content, not a command, and is ignored.
    """
    writes: list[tuple[str, str, bool]] = []
    bodies = _heredoc_bodies(command)
    for position, match in enumerate(_STRIP_HEREDOC_RE.finditer(command)):
        if position >= len(bodies):
            break
        head = match.group(0).split("<<", 1)[0]
        writes.append((match.group("target"), bodies[position], ">>" in head))
    body_spans = _heredoc_body_spans(command)
    for match in _TEE_TARGET_RE.finditer(command):
        if any(start <= match.start() < end for start, end in body_spans):
            continue  # 'tee' inside a heredoc body is file content
        target = match.group("target").strip("'\"")
        is_append = bool(match.group("append"))
        body: str | None = None
        tail = command[match.end() :]
        head_line_end = tail.find("\n")
        head_line = tail if head_line_end == -1 else tail[:head_line_end]
        start_match = _HEREDOC_START_RE.search(head_line)
        if start_match is not None:
            # Shape 1: tee TARGET <<M — tee itself carries the heredoc.
            body = _heredoc_body_for_marker(
                command, start_match.group("marker"), match.end() + start_match.end()
            )
        else:
            # Shape 2: <<M ... | tee TARGET — the heredoc head line
            # ends at this tee; the start is earlier on the same line.
            line_start = command.rfind("\n", 0, match.start()) + 1
            head_line = command[line_start : match.start()]
            start_match = _HEREDOC_START_RE.search(head_line)
            if start_match is not None:
                body = _heredoc_body_for_marker(
                    command,
                    start_match.group("marker"),
                    line_start + start_match.end(),
                )
        if body is not None:
            writes.append((target, body, is_append))
    shell = _strip_heredoc_bodies(command)
    for match in _ECHO_WRITE_RE.finditer(shell):
        segments = _quoted_segments(match.group("body"))
        if not segments:
            continue
        content = _interpret_echo_escapes(" ".join(segments))
        writes.append((match.group("target"), content, match.group("op") == ">>"))
    return writes


def _plan_measures_validity(nodes: list[PlanNode], path: str) -> bool:
    """True when some node in the plan measures that a file still works.

    A tests_pass criterion runs the suite; a test-suite run (unittest /
    pytest / a test file) measures the repo's code; a py_compile on the
    file itself measures that file. The escape hatch for writes the
    planner cannot parse at plan time (a non-Python code file).
    """
    for node in nodes:
        for criterion in node.criteria or []:
            if isinstance(criterion, dict) and criterion.get("type") == CRITERION_TESTS_PASS:
                return True
        if (node.assigned_claw or "") not in ("bash", "shell_exec"):
            continue
        command = node.inputs.get("command") or node.inputs.get("cmd")
        if not isinstance(command, str):
            continue
        shell = _strip_heredoc_bodies(command)
        if "py_compile" in shell and path in shell:
            return True
        if _TEST_RUN_RE.search(shell):
            return True
    return False


def _grounded_move_text(index: Any | None, goal_text: str | None) -> str:
    """The grounded-move sentence(s) for a route goal, or "".

    The same sentence _static_standin_errors appends: extend the serving
    module in place, write real tests, curl the live API port. Shared so
    every rejection that steers toward the grounded move names it the
    same way.
    """
    if index is None or not goal_text:
        return ""
    named = _routes_named_in_goal(goal_text, index)
    if not named:
        return ""
    return " " + " ".join(
        _grounded_move_sentence(
            route,
            str(index.root / module),
            index.api_port,
            index.route_handlers.get(route),
        )
        for route, module in named
    )


def _resolve_target_path(path: str, repo_root: str | Path | None) -> Path:
    """The on-disk path a plan target names (same resolution as _path_exists_on_disk)."""
    candidate = Path(path)
    if candidate.is_absolute():
        return candidate
    rooted = resolve_repo_root(repo_root) / candidate
    return rooted if rooted.exists() else candidate


_REPO_TREE_ROOTS = ("freetalon", "tests")


def _repo_relative_target(target: str, root: Path) -> str | None:
    """The repo-relative form of a write/edit target, or None.

    A target is a repo-tree path when its first component (after
    resolving to the repo) is freetalon/ or tests/. Relative targets
    are repo-relative already; absolute targets under the checkout root
    resolve against it; absolute targets elsewhere (a fixture's absolute
    seeker7 path read in CI) resolve from the first freetalon/ or
    tests/ component, so a check built on this answers the same on
    seeker7 and in CI. Anything else (workspace files, /tmp, /etc) is
    not a repo-tree path and returns None.
    """
    candidate = Path(target)
    if candidate.is_absolute():
        try:
            rel = str(candidate.relative_to(root))
        except ValueError:
            parts = candidate.parts
            for position, part in enumerate(parts):
                if part in _REPO_TREE_ROOTS:
                    rel = "/".join(parts[position:])
                    break
            else:
                return None
    else:
        rel = target
    first = rel.split("/", 1)[0]
    if first not in _REPO_TREE_ROOTS:
        return None
    return rel


def _resolve_plan_target(target: str, root: Path) -> Path:
    """The on-disk path a plan target names, resolved against the repo root.

    Absolute repo-tree paths resolve via their repo-relative form, so a
    fixture's absolute seeker7 path reads this checkout's copy in CI
    (disk-independent, like _repo_relative_target); other absolute paths
    read as-is; relative paths resolve against the repo root.

    One exception, fleet gate 2026-12-02: an absolute target that
    EXISTS on disk as-is is honored as-is, never transplanted into
    ``root``. An exam target lives in the exam worktree (a different
    checkout from the repo root the grounding was configured with —
    on a fleet host, the node's profile repo); transplanting it by
    its repo-relative tail grounded every read of the target on the
    wrong tree (the profile repo, which may not even carry the
    target's package). The transplant survives only for paths that
    do not exist as-is — the CI fixture case above, where the named
    checkout is absent by construction.
    """
    candidate = Path(target)
    if candidate.is_absolute() and candidate.exists():
        return candidate
    rel = _repo_relative_target(target, root)
    if rel is not None:
        return root / rel
    candidate = Path(target)
    if candidate.is_absolute():
        return candidate
    return root / candidate


def _syntax_error_detail(exc: SyntaxError) -> str:
    """One-line syntax-error detail: message + the error line.

    The parser's message may already end with the line where the
    construct starts ("expected an indented block after function
    definition on line 220") while exc.lineno is the line where the
    error was detected (221) — strip the trailing reference so the
    detail reads "… on line 221", not "… on line 220 on line 221".
    """
    msg = re.sub(r" on line \d+$", "", exc.msg)
    if exc.lineno is not None:
        return f"{msg} on line {exc.lineno}"
    return msg


def _heredoc_python_parse_errors(
    nodes: list[PlanNode],
    repo_root: str | Path | None,
    goal_text: str | None = None,
    index: Any | None = None,
    modules: _ModuleSourceCache | None = None,
) -> list[str]:
    """String view of _heredoc_python_parse_error_records."""
    return [
        record.message
        for record in _heredoc_python_parse_error_records(
            nodes, repo_root, goal_text, index, modules=modules
        )
    ]


def _heredoc_python_parse_error_records(
    nodes: list[PlanNode],
    repo_root: str | Path | None,
    goal_text: str | None = None,
    index: Any | None = None,
    modules: _ModuleSourceCache | None = None,
) -> list[PlanError]:
    """Parse-check every Python payload a bash node writes, at plan time.

    A/B refactor (defect 3): this check used to live inside
    _code_append_errors as its .py branch — the payload parse was
    incidental to an append-corruption rule, and it only ever saw the
    writes _bash_code_writes could extract. It is now a first-class
    validator (code 'heredoc_parse'): every extracted bash write to a
    .py file — heredoc, echo/printf redirect, or tee — is simulated
    (append to the file on disk, or the content alone for a new file)
    and parsed with ast.parse, so the __main__-guard indentation class
    from retry #33 output 3 (unittest.main() at column 0 under its
    if __name__ guard — the file the node claimed as its test suite
    could not even be imported) is named at validation, not discovered
    when the test node runs. Echo escapes are interpreted the way dash
    echo does, so the simulated file is the file execution produces.

    Skipped when the written literal is already a hardcoded answer: the
    stand-in rule owns that defect (retry #12). Skipped when the
    existing file itself no longer parses — it is already broken, and
    this rule cannot judge the write. A scaffold write is NOT
    parse-checked here — that is _scaffold_parse_errors' job.
    """
    if modules is None:
        modules = _ModuleSourceCache()
    records: list[PlanError] = []
    grounded = _grounded_move_text(index, goal_text)
    for node in nodes:
        if (node.assigned_claw or "") not in ("bash", "shell_exec"):
            continue
        command = node.inputs.get("command") or node.inputs.get("cmd")
        if not isinstance(command, str) or not command:
            continue
        for target, content, is_append in _bash_code_writes(command):
            if not is_code_path(target):
                continue
            if _literal_is_answer(content):
                continue
            if Path(target).suffix.lower() != ".py":
                continue
            exists = _path_exists_on_disk(target, repo_root)
            if exists:
                existing = modules.source(
                    _resolve_target_path(target, repo_root)
                )
                if existing is None:
                    continue
                try:
                    ast.parse(existing)
                except SyntaxError:
                    continue
                if is_append:
                    simulated = existing
                    if not simulated.endswith("\n"):
                        simulated += "\n"
                    simulated += content
                    if not simulated.endswith("\n"):
                        simulated += "\n"
                else:
                    simulated = content
                try:
                    ast.parse(simulated)
                except SyntaxError as exc:
                    records.append(
                        PlanError(
                            code="heredoc_parse",
                            message=(
                                f"Planner node '{node.id}' writes code into "
                                f"{target!r} that would break the module: after "
                                f"this write the file no longer parses as Python "
                                f"({_syntax_error_detail(exc)}). A bash append "
                                "or heredoc must not corrupt an existing code "
                                "file — write the edit with real code (scaffold "
                                "claw, or a bash heredoc) and verify the file "
                                "still parses (python -m py_compile "
                                f"{target}) and the tests pass.{grounded}"
                            ),
                            node_id=node.id,
                        )
                    )
            else:
                try:
                    ast.parse(content)
                except SyntaxError as exc:
                    records.append(
                        PlanError(
                            code="heredoc_parse",
                            message=(
                                f"Planner node '{node.id}' writes {target!r} "
                                "with code that does not parse as Python "
                                f"({_syntax_error_detail(exc)}) — write valid "
                                f"code.{grounded}"
                            ),
                            node_id=node.id,
                        )
                    )
    return records


def _code_append_errors(
    nodes: list[PlanNode],
    repo_root: str | Path | None,
    goal_text: str | None = None,
    index: Any | None = None,
) -> list[str]:
    """Reject bash writes into existing non-Python code files nobody verifies.

    Retry #16: node-1 and node-2 echoed two lines into freetalon/api.py
    (a comment, then 'def health():\\nreturn "OK"') with only exit_code
    criteria — both measured PASS while the module broke (IndentationError
    on line 221; the suite fell to 608 tests, 18 failures + 2 errors).
    The placeholder guard covers scaffold only, and the stand-in rule
    fires only on JSON literals, so an echo-append of broken code was
    unguarded. Two mechanisms, by language:

    - Python (.py): the payload parse check — now its own validator,
      _heredoc_python_parse_errors (A/B refactor, defect 3).
    - Other code files (.js, .sh, ...): no parser is available, so the
      write is rejected unless some node in the plan measures the file
      still working (a tests_pass criterion, a test-suite run, or a
      py_compile on the file). That branch is what remains here.

    Skipped when the written literal is already a hardcoded answer: the
    stand-in rule owns that defect (retry #12: a JSON literal echoed
    over api.py).
    """
    errors: list[str] = []
    grounded = _grounded_move_text(index, goal_text)
    for node in nodes:
        if (node.assigned_claw or "") not in ("bash", "shell_exec"):
            continue
        command = node.inputs.get("command") or node.inputs.get("cmd")
        if not isinstance(command, str) or not command:
            continue
        for target, content, is_append in _bash_code_writes(command):
            if not is_code_path(target):
                continue
            if _literal_is_answer(content):
                continue
            if Path(target).suffix.lower() == ".py":
                continue  # _heredoc_python_parse_errors owns .py payloads
            exists = _path_exists_on_disk(target, repo_root)
            if exists and not _plan_measures_validity(nodes, target):
                errors.append(
                    f"Planner node '{node.id}' writes into {target!r}, an "
                    "existing code file, but no node in the plan measures "
                    "that the file still works — add a node that runs the "
                    f"tests or otherwise verifies {target!r} still parses "
                    f"and works.{grounded}"
                )
    return errors


def _scaffold_parse_errors(
    nodes: list[PlanNode],
    repo_root: str | Path | None,
    goal_text: str | None = None,
    index: Any | None = None,
) -> list[str]:
    """Reject scaffold writes of unparseable Python to a code file.

    Retry #23: v1's accepted plan scaffolded freetalon/api.py with a
    whole new BaseHTTPRequestHandler module whose content does not
    parse (IndentationError — `def handle_health(self):` followed by
    a top-level `try:` with no body), and the loop executed it: the
    module broke, and the framework guard then disarmed itself on the
    clobbered file. The code-append parse check covers bash heredoc
    writes only — a scaffold write was never parse-checked (retry #13
    attempt 4's unparseable Flask scaffold was a known unobserved
    hole). A scaffold overwrites the whole file, so its content must
    parse as Python on its own — for an existing file and for a new
    one. Skipped when the content is already a hardcoded answer: the
    stand-in rule owns that defect. Non-Python code files are not
    parse-checked (no parser available), like the bash rule.
    """
    errors: list[str] = []
    grounded = _grounded_move_text(index, goal_text)
    for node in nodes:
        if (node.assigned_claw or "") not in ("scaffold", "file_writer"):
            continue
        target = (
            node.inputs.get("file_path")
            or node.inputs.get("path")
            or (node.outputs[0] if node.outputs else "")
        )
        content = node.inputs.get("content")
        if not isinstance(target, str) or not target:
            continue
        if not isinstance(content, str):
            continue
        if not is_code_path(target):
            continue
        if Path(target).suffix.lower() != ".py":
            continue
        if _literal_is_answer(content):
            continue
        try:
            ast.parse(content)
        except SyntaxError as exc:
            errors.append(
                f"Planner node '{node.id}' scaffolds {target!r} with code "
                "that does not parse as Python "
                f"({_syntax_error_detail(exc)}) — a scaffold overwrites "
                "the whole file, so unparseable content would break the "
                "module. Write valid code (extend the module in place "
                "with real code) and verify it parses (python -m "
                f"py_compile {target}) and the tests pass.{grounded}"
            )
    return errors


def _scaffold_unparseable_binding_errors(
    nodes: list[PlanNode],
    goal_text: str | None = None,
    index: Any | None = None,
) -> list[str]:
    """Name fabricated measurements inside scaffold content that does not parse.

    Retry #24 attempt 2: the scaffold content carried hardcoded
    stand-in values (gpu_temperature 25, ollama_reachable True) inside
    code that did not parse, and the rejection named only the parse
    error — the parse failure masked the stand-in detection, so the
    repair round fixed the syntax and kept the fabrication. The
    bindings scan (_hardcoded_measured_bindings) is textual, so it
    runs on unparseable content exactly as on parseable text; this
    check applies it to scaffold writes whose content fails the
    Python parse (the parse error itself is _scaffold_parse_errors'
    to name). Parseable content is untouched: a constant inside
    working code is the execution layer's judgment (the critic), and
    expected-value fixtures bind measured keys legitimately. A
    whole-literal content is skipped — shape 2 owns that defect.
    """
    errors: list[str] = []
    grounded = _grounded_move_text(index, goal_text)
    for node in nodes:
        if (node.assigned_claw or "") not in ("scaffold", "file_writer"):
            continue
        target = (
            node.inputs.get("file_path")
            or node.inputs.get("path")
            or (node.outputs[0] if node.outputs else "")
        )
        content = node.inputs.get("content")
        if not isinstance(target, str) or not target:
            continue
        if not isinstance(content, str):
            continue
        if not is_code_path(target):
            continue
        if Path(target).suffix.lower() != ".py":
            continue
        if _literal_is_answer(content):
            continue
        try:
            ast.parse(content)
            continue
        except SyntaxError:
            pass
        bindings = _hardcoded_measured_bindings(content)
        if not bindings:
            continue
        errors.append(
            f"Planner node '{node.id}' scaffolds {target!r} with code "
            f"that binds measured fields to constants "
            f"({', '.join(bindings)}) instead of measuring them — "
            f"whether a service is reachable and what a sensor reads "
            f"exist only by probing (call the service, run "
            f"nvidia-smi), so a constant is a fabricated measurement, "
            f"and the parse error on the same content does not hide "
            f"it. Write real code that measures the values it "
            f"reports.{grounded}"
        )
    return errors


_ELISION_RE = re.compile(
    r"^\s*(?:#+|//+|--)?\s*\.\.\.\s*(?:existing|remaining|rest of|unchanged|original|same as|other)\b"
    r"|^\s*(?:#+|//+|--)\s*\.\.\.\s*$"
    r"|^\s*\.\.\.\s*(?:#.*)?$",
    re.MULTILINE,
)


def _elision_errors(
    nodes: list[PlanNode],
    repo_root: str | Path | None,
    goal_text: str | None = None,
    index: Any | None = None,
    modules: _ModuleSourceCache | None = None,
) -> list[str]:
    """Reject scaffold writes that elide an existing module's code.

    A/B refactor (defect 1): retry #33's fourth output — the first
    accepted plan in 33 retries — scaffolded freetalon/api.py with a
    five-line fragment whose body was two elision comments
    ('# ... existing code ...', '# ... remaining code ...') around a
    single /health branch. It parsed; it was not a placeholder (it
    carried a real def and a real branch); and the overwrite guard
    exempted it as fragment-scale. It executed and clobbered api.py
    (219 lines -> 5) before the run failed elsewhere. The offline
    corpus replay then showed the same shape accepted in retries
    #28/#29 and the llama3 sanity run: every plan the old planner
    accepted was an unsound fragment.

    An elision marker is the defect stated plainly — the content
    itself says the code is not there — so it is a named rejection
    independent of definition counts. The retention guard cannot see
    this defect class at all: a scaffold can keep every definition
    NAME while eliding the bodies, so the two rules are
    complementary. Fires only when the target is an existing Python
    module (a new file has nothing to elide). Content another rule
    owns is skipped, with the guard's skip list: unparseable content
    (the parse check), placeholder content and stubs (the placeholder
    check), hardcoded literal answers (the stand-in check).
    """
    if modules is None:
        modules = _ModuleSourceCache()
    errors: list[str] = []
    grounded = _grounded_move_text(index, goal_text)
    root = index.root if index is not None else resolve_repo_root(repo_root)
    for node in nodes:
        if (node.assigned_claw or "") not in ("scaffold", "file_writer"):
            continue
        target = (
            node.inputs.get("file_path")
            or node.inputs.get("path")
            or (node.outputs[0] if node.outputs else "")
        )
        content = node.inputs.get("content")
        if not isinstance(target, str) or not target:
            continue
        if not isinstance(content, str):
            continue
        if not is_code_path(target):
            continue
        if Path(target).suffix.lower() != ".py":
            continue
        if _literal_is_answer(content):
            continue
        if is_placeholder_content(content) or _is_placeholder_stub(content):
            continue
        try:
            ast.parse(content)
        except SyntaxError:
            continue  # _scaffold_parse_errors owns unparseable content
        if modules.source(_resolve_plan_target(target, root)) is None:
            continue  # a new file: nothing exists to elide
        if not _ELISION_RE.search(content):
            continue
        errors.append(
            f"Planner node '{node.id}' scaffolds {target!r} with content "
            "that elides the existing module — it carries elision markers "
            "(comments standing in for code the plan does not write, like "
            "'... existing code ...') in place of the module's real code. "
            "A scaffold overwrites the whole file, so the elided code "
            "would be deleted, and a file_exists criterion cannot see the "
            "loss. Scaffold the FULL updated module (every existing "
            "definition with its real body, plus the new code) or extend "
            "the module in place with an anchored edit (anchor + position "
            "+ only the new code), which preserves the untouched code by "
            f"construction.{grounded}"
        )
    return errors


_ANCHORED_ELISION_KEYWORDS = (
    "existing",
    "remaining",
    "rest of",
    "unchanged",
    "original",
    "same as",
)


def _anchored_elision_marker(content: str) -> str | None:
    """The elision-marker line in an anchored 'replace' body, or None.

    Cycle 12 (re-run #8 Arm 1): the accepted plan's anchored do_GET
    replacement ended with the standalone comment '# Existing
    code...' — the /health branch written out, every sibling GET
    route promised to a comment (executed diff +14/-70). Definition-
    level retention cannot see the loss (do_GET survives by name;
    its branches do not), and _ELISION_RE cannot either: its
    alternatives are dots-first ('... existing code ...'), a bare
    '...', or '# ...' alone, so the keyword-first form ('# Existing
    code...') evades it, as does a parenthetical after the dots
    ('# ... (rest of the original method) ...', the 27B's scaffold
    form in the same run). This check runs on the DELTA at the
    materialize seam — the only place the replacement body is
    visible as a body, before the splice dissolves it into the
    module — and fires on either shape: a line matching _ELISION_RE,
    or a standalone comment line carrying '...' together with an
    elision keyword. Both recorded must-accepts are clean under it:
    Arm 3's complete delta, and the canonical grounded delta (the
    verbatim current do_GET; its one comment names the M4 gates
    section — no dots, no keyword). A comment naming existing code
    WITHOUT the ellipsis does not fire: the dots are the marker's
    signature — the comment claims the code is elsewhere, not shown.
    """
    for line in content.splitlines():
        if _ELISION_RE.search(line):
            return line.strip()
        stripped = line.strip()
        if not stripped.startswith(("#", "//")):
            continue
        text = stripped.lstrip("#/ ").lower()
        if "..." in text and any(
            keyword in text for keyword in _ANCHORED_ELISION_KEYWORDS
        ):
            return stripped
    return None


_ELLIPSIS_STUB_DECORATORS = frozenset({"overload", "abstractmethod"})


def _dotted_name_tail(node: ast.AST) -> str:
    """The last component of a dotted name (``typing.Protocol`` -> ``Protocol``)."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def _ellipsis_value_assignments(source: str) -> list[tuple[str, str]]:
    """(scope, target) pairs for bare Ellipsis assigned as a whole value.

    The AST walk behind _placeholder_value_errors: an assignment
    (plain, annotated, or augmented) or a return whose ENTIRE value
    is the bare ``...`` literal. Scope is the qualified definition
    path ("" at module level; nested definitions — a handler class
    defined inside a method — produce dotted scopes like
    ``Server.start.Handler.do_GET``), and the target is the
    assignment target's own source text (``ast.unparse``), so
    ``payload["ollama_reachable"] = ...`` is recorded as
    (``...do_GET``, ``payload['ollama_reachable']``) and a bare
    ``return ...`` as (scope, ``return``). Pairs are de-duplicated,
    first occurrence wins.

    Only the bare whole-value form is recorded — the value must BE
    the Ellipsis, not merely contain it:

    - a signature default (``def f(x=...)``) is an argument default,
      not an assignment, and never appears here;
    - ``...`` inside a string or a comment is not an Ellipsis value
      (a string constant is a str; comments never reach the AST);
    - a ``...`` expression statement (a stub body — the form
      freetalon/mesh/recon.py uses) is not an assignment;
    - a container literal holding an Ellipsis (``{"a": ...}``)
      assigns the container, not the Ellipsis.

    Stub-shaped scopes are exempt: a function decorated @overload or
    @abstractmethod, and any member of a Protocol class — their
    bodies are declarations, not implementations. Unparseable source
    yields no pairs (the parse checks own that defect).
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    found: list[tuple[str, str]] = []

    def is_ellipsis(node: ast.AST | None) -> bool:
        return isinstance(node, ast.Constant) and node.value is Ellipsis

    def visit(node: ast.AST, scope: str, exempt: bool) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            child_scope = f"{scope}.{node.name}" if scope else node.name
            child_exempt = exempt or any(
                _dotted_name_tail(decorator) in _ELLIPSIS_STUB_DECORATORS
                for decorator in node.decorator_list
            )
            for child in node.body:
                visit(child, child_scope, child_exempt)
            return
        if isinstance(node, ast.ClassDef):
            child_scope = f"{scope}.{node.name}" if scope else node.name
            child_exempt = exempt or any(
                _dotted_name_tail(base) == "Protocol" for base in node.bases
            )
            for child in node.body:
                visit(child, child_scope, child_exempt)
            return
        if not exempt:
            if isinstance(node, ast.Return):
                if is_ellipsis(node.value):
                    found.append((scope, "return"))
            else:
                value: ast.AST | None = None
                targets: list[ast.AST] = []
                if isinstance(node, ast.Assign):
                    value, targets = node.value, list(node.targets)
                elif isinstance(node, ast.AnnAssign) and node.value is not None:
                    value, targets = node.value, [node.target]
                elif isinstance(node, ast.AugAssign):
                    value, targets = node.value, [node.target]
                if is_ellipsis(value):
                    for target in targets:
                        found.append((scope, ast.unparse(target)))
        for child in ast.iter_child_nodes(node):
            visit(child, scope, exempt)

    for statement in tree.body:
        visit(statement, "", False)
    seen: set[tuple[str, str]] = set()
    pairs: list[tuple[str, str]] = []
    for pair in found:
        if pair not in seen:
            seen.add(pair)
            pairs.append(pair)
    return pairs


def _placeholder_value_errors(
    nodes: list[PlanNode],
    repo_root: str | Path | None,
    goal_text: str | None = None,
    index: Any | None = None,
    modules: _ModuleSourceCache | None = None,
) -> list[str]:
    """Reject scaffold writes that assign the bare Ellipsis as a value.

    Cycle 6: across five live runs the accepted /health plan's step-1
    assigned literal ... to the response fields (payload[...] = ...
    inside the extended do_GET). The write is structurally complete
    — a real module, a real branch, every definition retained — so
    every existing content rule passed it: it is not placeholder
    content (the file is full of code), not a placeholder stub (no
    self-labeling comment), not an elision (no markers), not a
    stand-in (no hardcoded literal answer). Only the plan's own test
    caught it, at execution: "AssertionError: 'Ellipsis' is not an
    instance of bool". Cycle 5 put that assertion in the re-plan
    brief verbatim, and the model re-emitted the same delta anyway —
    so the defect becomes a planning-stage rejection the repair loop
    iterates on before execution, like every layer before it.

    The shape has a teacher: the harness's own grounded skeleton
    (_anchored_delta_sketch) sketches a route branch with
    payload["<field>"] = ... lines whose "..." values are open slots
    the surrounding steering tells the model to replace with real
    computations, and the model copies the sketch verbatim, slots
    and all. The error therefore says plainly that a "..." shown in
    a skeleton or example marks the slot a value belongs in — it is
    not code to copy.

    Scope (the boundary is the point; _ellipsis_value_assignments
    carries the AST half): scaffold/file_writer content for a
    NON-test Python implementation file. .pyi stubs never reach the
    check (their suffix is not .py — "x: int = ..." is the stub
    idiom), and test files are exempt via _is_test_file_path: a test
    may use Ellipsis as a sentinel or expected value, while the
    implementation is what must be real. An assignment the target
    file ALREADY carries (same scope, same target, judged from the
    module's current source through the shared cache) is not an
    offense — the rule names what the write INTRODUCES, so a
    faithful full-module scaffold is never rejected for a
    placeholder the module already had, and an anchored edit (whose
    content reaches this stage materialized into the full module)
    is judged on its own contribution. Content another rule owns is
    skipped, with the neighbors' skip list: a hardcoded literal
    answer (the stand-in check), placeholder content and placeholder
    stubs (the placeholder check), unparseable content (the parse
    check).
    """
    if modules is None:
        modules = _ModuleSourceCache()
    errors: list[str] = []
    root = index.root if index is not None else resolve_repo_root(repo_root)
    for node in nodes:
        if (node.assigned_claw or "") not in ("scaffold", "file_writer"):
            continue
        target = (
            node.inputs.get("file_path")
            or node.inputs.get("path")
            or (node.outputs[0] if node.outputs else "")
        )
        content = node.inputs.get("content")
        if not isinstance(target, str) or not target:
            continue
        if not isinstance(content, str):
            continue
        if not is_code_path(target):
            continue
        if Path(target).suffix.lower() != ".py":
            continue
        if _is_test_file_path(target):
            continue
        if _literal_is_answer(content):
            continue
        if is_placeholder_content(content) or _is_placeholder_stub(content):
            continue
        try:
            ast.parse(content)
        except SyntaxError:
            continue  # _scaffold_parse_errors owns unparseable content
        existing = modules.source(_resolve_plan_target(target, root))
        existing_keys = (
            set(_ellipsis_value_assignments(existing))
            if existing is not None
            else set()
        )
        introduced = [
            pair
            for pair in _ellipsis_value_assignments(content)
            if pair not in existing_keys
        ]
        if not introduced:
            continue
        by_scope: dict[str, list[str]] = {}
        for scope, target_name in introduced:
            by_scope.setdefault(scope, []).append(target_name)
        groups = []
        for scope, target_names in by_scope.items():
            shown = ", ".join(target_names[:8])
            if len(target_names) > 8:
                shown += f", ... ({len(target_names) - 8} more)"
            where = f"in {scope}" if scope else "at module level"
            groups.append(f"{where}: {shown}")
        errors.append(
            f"Planner node '{node.id}' scaffolds {target!r} with "
            "placeholder values — the bare Ellipsis '...' assigned as "
            f"a value ({'; '.join(groups)}). '...' is not a value the "
            "code can use: at runtime the target holds the Ellipsis "
            "object itself, not the data the assignment must produce, "
            "so the write is a placeholder wearing a real assignment's "
            "shape. Assign each named target the real expression that "
            "computes its value (a call, a lookup, a parse of command "
            "output, or a literal of the right type). Where a plan "
            "skeleton or example shows '...' as a value, it marks the "
            "slot the value belongs in — replace it with the "
            "computation, never copy it as code."
        )
    return errors


def _is_not_implemented_stub_body(body: list[ast.stmt]) -> bool:
    """True when a definition body is a docstring plus exactly one
    ``raise NotImplementedError`` statement — the stub shape."""
    statements = list(body)
    if (
        statements
        and isinstance(statements[0], ast.Expr)
        and isinstance(statements[0].value, ast.Constant)
        and isinstance(statements[0].value.value, str)
    ):
        statements = statements[1:]
    if len(statements) != 1:
        return False
    statement = statements[0]
    if not isinstance(statement, ast.Raise) or statement.exc is None:
        return False
    exc = statement.exc
    if isinstance(exc, ast.Call):
        exc = exc.func
    return isinstance(exc, ast.Name) and exc.id == "NotImplementedError"


def _is_constant_expr(node: ast.AST) -> bool:
    """A literal or a container of literals (``__all__ = [...]`` is
    declarative module furniture, not implementation)."""
    if isinstance(node, ast.Constant):
        return True
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return all(_is_constant_expr(elt) for elt in node.elts)
    if isinstance(node, ast.Dict):
        return all(
            (key is None or _is_constant_expr(key))
            and _is_constant_expr(value)
            for key, value in zip(node.keys, node.values)
        )
    return False


def _stub_only_module(source: str) -> bool:
    """True when a module's every definition is a NotImplementedError stub.

    The exam re-arm #4 shape (2026-11-23): a new module whose
    classes and functions carry real-looking signatures over bodies
    that only ``raise NotImplementedError("Implement per
    CONTRACT.md")`` — a scaffold deferring the implementation to a
    synthesis step that does not exist in the plan. Declarations
    are exempt, mirroring _ellipsis_value_assignments: @overload /
    @abstractmethod definitions and Protocol members are interface
    declarations, not implementations, and a module of only those
    is a typing surface, not a stub scaffold. The rule is strict
    about "solely": one real definition, or module-level code
    beyond docstring / imports / constant assignments, disqualifies
    — partial scaffolds are the critic's judgment call, not this
    rule's. Unparseable source yields False (the parse checks own
    that defect).
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return False
    saw_impl_def = False
    saw_real = False

    def visit_def(
        node: ast.FunctionDef | ast.AsyncFunctionDef, exempt: bool
    ) -> None:
        nonlocal saw_impl_def, saw_real
        if exempt or any(
            _dotted_name_tail(decorator) in _ELLIPSIS_STUB_DECORATORS
            for decorator in node.decorator_list
        ):
            return
        saw_impl_def = True
        if not _is_not_implemented_stub_body(node.body):
            saw_real = True

    def visit_class(node: ast.ClassDef, exempt: bool) -> None:
        nonlocal saw_real
        inner_exempt = exempt or any(
            _dotted_name_tail(base) == "Protocol" for base in node.bases
        )
        for child in node.body:
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                visit_def(child, inner_exempt)
            elif isinstance(child, ast.ClassDef):
                visit_class(child, inner_exempt)
            elif (
                isinstance(child, ast.Expr)
                and isinstance(child.value, ast.Constant)
                and isinstance(child.value.value, str)
            ):
                continue  # class docstring
            elif isinstance(child, (ast.Assign, ast.AnnAssign)):
                if child.value is not None and not _is_constant_expr(
                    child.value
                ):
                    saw_real = True
            else:
                saw_real = True

    for statement in tree.body:
        if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)):
            visit_def(statement, False)
        elif isinstance(statement, ast.ClassDef):
            visit_class(statement, False)
        elif isinstance(statement, (ast.Import, ast.ImportFrom)):
            continue
        elif (
            isinstance(statement, ast.Expr)
            and isinstance(statement.value, ast.Constant)
            and isinstance(statement.value.value, str)
        ):
            continue  # module docstring
        elif isinstance(statement, (ast.Assign, ast.AnnAssign)):
            if statement.value is not None and not _is_constant_expr(
                statement.value
            ):
                saw_real = True
        else:
            saw_real = True
    return saw_impl_def and not saw_real


def _stub_only_module_errors(
    nodes: list[PlanNode],
    repo_root: str | Path | None,
    goal_text: str | None = None,
    index: Any | None = None,
) -> list[str]:
    """Reject a NEW module whose every definition is a stub.

    Exam re-arm #4 (2026-11-23): the accepted plan scaffolded the
    pairing package as NotImplementedError stubs ("Implement per
    CONTRACT.md") and deferred the implementation to a later
    synthesis step; parse passed it, execution spent three nodes
    writing it, and only the critic's hollow review stopped the
    writes. The shape is deterministic — an AST fact about the
    content, like placeholder_value — so it becomes a planning-stage
    rejection the repair loop iterates on before execution.

    Scope (the boundary is the point, as in _placeholder_value_errors):
    scaffold/file_writer content for a NON-test Python implementation
    file that does NOT exist yet. An existing file's rewrite is the
    overwrite / anchored-edit checks' territory (and a faithful
    rewrite of a stub module that already exists introduces nothing
    this rule owns); package scaffolding files (__init__.py,
    __main__.py) are exempt — a new package's dunder files are
    legitimately near-empty; content another rule owns is skipped
    (placeholder content and labeled placeholder stubs — the
    placeholder check; unparseable content — the parse check).
    """
    errors: list[str] = []
    root = index.root if index is not None else resolve_repo_root(repo_root)
    for node in nodes:
        if (node.assigned_claw or "") not in ("scaffold", "file_writer"):
            continue
        target = (
            node.inputs.get("file_path")
            or node.inputs.get("path")
            or (node.outputs[0] if node.outputs else "")
        )
        content = node.inputs.get("content")
        if not isinstance(target, str) or not target:
            continue
        if not isinstance(content, str):
            continue
        if not is_code_path(target):
            continue
        if Path(target).suffix.lower() != ".py":
            continue
        if _is_test_file_path(target):
            continue
        if Path(target).name in ("__init__.py", "__main__.py"):
            continue
        if is_placeholder_content(content) or _is_placeholder_stub(content):
            continue
        if _resolve_plan_target(target, root).exists():
            continue
        if _stub_only_module(content):
            errors.append(
                f"Planner node '{node.id}' scaffolds {target!r} as a "
                "module whose every definition only raises "
                "NotImplementedError — a scaffold that defers the "
                "implementation to a step that does not exist in the "
                "plan. Write the real implementation the goal "
                "requires, in this node: where the goal names a spec "
                "file, its text is in this prompt — implement what "
                "it pins, with real bodies that compute and return "
                "the specified values."
            )
    return errors


def _scaffold_overwrite_errors(
    nodes: list[PlanNode],
    repo_root: str | Path | None,
    goal_text: str | None = None,
    index: Any | None = None,
    modules: _ModuleSourceCache | None = None,
) -> list[str]:
    """Reject scaffold writes that delete most of an existing module.

    Retry #26: the accepted plan's node-1 scaffold replaced
    freetalon/api.py wholesale (219 lines -> 37) with a small handler
    module and passed on a file_exists criterion — the real
    HiveAPIServer (start/stop, the Handler class defined inside
    start, every route branch), the auth check, and
    _ThreadingHTTPServer were silently deleted, and only the next
    node's exit 127 revealed the loss; api.py had to be restored from
    git. The parse check (retry #23) rejects content that does not
    parse, but a parseable fragment that omits most of the module was
    unguarded.

    General: a scaffold overwrites the whole file, so when it targets
    an EXISTING Python module, every definition it omits is a
    deletion. Compare the qualified def/class names (every nesting
    depth — a same-named replacement class that drops the original's
    methods is still a gutting; the top-level names of api.py are
    only two) of the current file and the scaffold content: when the
    existing module has at least four definitions and the scaffold
    drops at least half of them (and at least three), the write is
    rejected by name, listing what would be lost. A scaffold that
    keeps the module's definitions (the grounded shape: the full
    updated module) passes untouched; new files are exempt (nothing
    exists to delete); tiny modules are exempt (too little structure
    to judge a rewrite); an existing file that itself does not parse
    is skipped (it is already broken, and this rule cannot judge the
    write — the same stance as _code_append_errors). Content another
    rule owns is skipped: unparseable content (the parse check),
    placeholder content and placeholder stubs (the placeholder
    check), hardcoded literal answers (the stand-in check), and
    elision-carrying content (the elision check, A/B refactor).

    A/B refactor (defect 1): the replacement no longer needs to be
    module-scale before its omissions count as deletions. The old
    floor (the scaffold itself needed >= 4 definitions) exempted
    exactly the fragments that did the damage: the corpus replay
    showed retries #28/#29 scaffolding api.py with a three-line
    branch fragment (zero definitions, dropping all 12), retry #33's
    elision fragment (one definition, dropping all 12), and the
    llama3 run replacing tests/test_api.py with two definitions
    (dropping 27) — all accepted, all unsound. A full-content
    scaffold now faces the same retention judgment a materialized
    anchored edit faces by construction: what it omits, it deletes,
    whatever its own size. The judgment is unchanged otherwise —
    same module floor, same drop thresholds.
    """
    if modules is None:
        modules = _ModuleSourceCache()
    errors: list[str] = []
    grounded = _grounded_move_text(index, goal_text)
    root = index.root if index is not None else resolve_repo_root(repo_root)
    for node in nodes:
        if (node.assigned_claw or "") not in ("scaffold", "file_writer"):
            continue
        target = (
            node.inputs.get("file_path")
            or node.inputs.get("path")
            or (node.outputs[0] if node.outputs else "")
        )
        content = node.inputs.get("content")
        if not isinstance(target, str) or not target:
            continue
        if not isinstance(content, str):
            continue
        if not is_code_path(target):
            continue
        if Path(target).suffix.lower() != ".py":
            continue
        if _literal_is_answer(content):
            continue
        if is_placeholder_content(content) or _is_placeholder_stub(content):
            continue
        if _ELISION_RE.search(content):
            continue  # _elision_errors owns elided content
        try:
            ast.parse(content)
        except SyntaxError:
            continue  # _scaffold_parse_errors owns unparseable content
        path = _resolve_plan_target(target, root)
        existing = modules.source(path)
        if existing is None:
            continue  # a new file: nothing exists to delete
        existing_names = modules.def_names(path)
        if len(existing_names) < 4:
            continue  # tiny module: too little structure to judge
        scaffold_names = qualified_def_names(content)
        kept = set(scaffold_names)
        dropped = [name for name in existing_names if name not in kept]
        if len(dropped) < 3 or len(dropped) * 2 < len(existing_names):
            continue
        shown = ", ".join(dropped[:8])
        if len(dropped) > 8:
            shown += f", ... ({len(dropped) - 8} more)"
        if _is_test_file_path(target):
            # Cycle 11: for an existing test module the generic advice
            # (retype the full module) is the wrong steer — the moves
            # that serve a tests goal are a NEW test file, or an
            # anchored insert into this module (the move Qwen's Arm 3
            # repair made on its own after this rejection in re-run
            # #7). Name both in the rejection itself.
            advice = (
                "This is an existing test module: do not scaffold a "
                "replacement for it. Put the new tests in a NEW test "
                "file (for example tests/test_health.py), or add the "
                "new cases to this module with an anchored insert "
                "(inputs \"anchor\" naming an existing definition in "
                "the module, \"position\": \"after\", and \"content\" "
                "holding only the new test code) instead."
            )
        else:
            advice = (
                "Scaffold the FULL updated module (every existing "
                "definition, plus the new code) or extend the module "
                "in place with a bash heredoc instead."
            )
        errors.append(
            f"Planner node '{node.id}' scaffolds {target!r} with content "
            f"that drops {len(dropped)} of the existing module's "
            f"{len(existing_names)} definitions ({shown}) — a scaffold "
            "overwrites the whole file, so every definition it omits is "
            "deleted, and a file_exists criterion cannot see the loss. "
            f"{advice}{grounded}"
        )
    return errors


def _plan_runs_path_as_test(nodes: list[PlanNode], target: str) -> bool:
    """True when some node runs the target path as a test.

    A bash command that names the target and matches the test-run pattern
    (python3 <test file>, pytest, unittest) executes the file — so a
    comment-only file passed off as a test is a fake the loop would
    measure PASS (a comment-only file exits 0). Heredoc bodies are
    stripped first: a path inside file content being written is data,
    not a file being run.
    """
    for node in nodes:
        if (node.assigned_claw or "") not in ("bash", "shell_exec"):
            continue
        command = node.inputs.get("command") or node.inputs.get("cmd")
        if not isinstance(command, str) or not command:
            continue
        shell = _strip_heredoc_bodies(command)
        if target in shell and _TEST_RUN_RE.search(shell):
            return True
    return False


def _placeholder_bash_errors(
    nodes: list[PlanNode],
    repo_root: str | Path | None,
    index: Any | None = None,
    goal_text: str | None = None,
) -> list[str]:
    """Reject bash heredoc/echo writes of placeholder content that fake a deliverable.

    Retry #20: the accepted v1 plan wrote ``#TODO: replace this comment
    with the real code for /health`` into health.py and test_health.py via
    ``cat>`` heredocs, claimed file_exists on both, and ran the comment-only
    test file — all three nodes measured PASS (a comment-only file exists
    and exits 0) while nothing was implemented. The scaffold placeholder
    guard covers scaffold writes to existing code files only, and the
    code-append check only rejects writes that break parsing — a comment
    parses fine — so the heredoc fake sailed through.

    The rule fires when a bash write (heredoc or echo) of comment-only /
    TODO-only content to a code file is claimed by a file_exists criterion
    anywhere in the plan, or run as a test by some node. A placeholder
    heredoc nobody claims and nobody runs is not a fake deliverable, so
    it is left alone; a heredoc with real code passes untouched. The
    error names the placeholder approach (so the repair prompt forbids
    it) and the grounded move for route goals.
    """
    errors: list[str] = []
    grounded = _grounded_move_text(index, goal_text)
    file_exists_claims = {
        criterion.get("path")
        for node in nodes
        for criterion in node.criteria or []
        if isinstance(criterion, dict)
        and criterion.get("type") == CRITERION_FILE_EXISTS
        and isinstance(criterion.get("path"), str)
    }
    for node in nodes:
        if (node.assigned_claw or "") not in ("bash", "shell_exec"):
            continue
        command = node.inputs.get("command") or node.inputs.get("cmd")
        if not isinstance(command, str) or not command:
            continue
        for target, content, _is_append in _bash_code_writes(command):
            if not is_code_path(target):
                continue
            stub = False
            if not is_placeholder_content(content):
                # Retry #23: the scaffold stub rule applies to heredocs
                # too — a marker comment plus a trivial stub is the same
                # fake deliverable as a comment-only heredoc.
                if not _is_placeholder_stub(content):
                    continue
                stub = True
            claimed = target in file_exists_claims
            run_as_test = _plan_runs_path_as_test(nodes, target)
            if not claimed and not run_as_test:
                continue
            why = (
                "claimed by a file_exists criterion"
                if claimed
                else "run as a test"
            )
            if stub:
                errors.append(
                    f"Planner node '{node.id}' writes {target!r} with a "
                    "placeholder stub (a 'placeholder' comment saying to "
                    "replace it, plus only a trivial stub function — no "
                    f"real implementation) via a bash heredoc/echo, {why} "
                    "— the file has only a stub, so the plan fakes the "
                    "deliverable. Write real code (a heredoc with the "
                    "real implementation, or the scaffold claw with real "
                    "code) and verify it by running the tests and curling "
                    f"the live service.{grounded}"
                )
                continue
            errors.append(
                f"Planner node '{node.id}' writes {target!r} with placeholder "
                "content only (comments and/or a docstring, no code) via a "
                f"bash heredoc/echo, {why} — the file exists but implements "
                "nothing, so the plan fakes the deliverable. Write real code "
                "(a heredoc with the real implementation, or the scaffold "
                "claw with real code) and verify it by running the tests "
                f"and curling the live service.{grounded}"
            )
    return errors


def _command_error_records(
    node: PlanNode, repo_root: str | Path | None = None
) -> list[PlanError]:
    """_command_errors as records: prose commands carry their own code.

    The forbidden-approach steering names prose commands separately
    from other command defects, so the prose error (recomputed with
    the same function _validate_bash_command uses) is tagged
    'prose_command'; every other command error is 'command'.
    """
    messages = _command_errors(node, repo_root)
    if not messages:
        return []
    prose_message: str | None = None
    command = node.inputs.get("command") or node.inputs.get("cmd")
    if isinstance(command, str) and command.strip():
        prose = _prose_command_error(_strip_heredoc_bodies(command))
        if prose is not None:
            prose_message = (
                f"Planner node '{node.id}' has an invalid bash command: {prose}."
            )
    return [
        PlanError(
            code="prose_command" if message == prose_message else "command",
            message=message,
            node_id=node.id,
        )
        for message in messages
    ]


def _missing_target_errors(nodes: list[PlanNode]) -> list[str]:
    """A scaffold/file_writer node whose inputs name no target file.

    Cycle 7 — the narrow floor of the required-inputs question
    cycle 6 deferred. The scaffold claw determines its target in
    exactly one place (tool_registry's scaffold handler): inputs
    "file_path", else "path", else the first inputs "outputs"
    entry — and raises when none of them names one. A node with
    no determinable target can therefore only fail at execution,
    after its plan was accepted (live re-run #4, run 2: a scaffold
    node with empty inputs {} was accepted, and only experiment
    memory stopped it). Mirroring the claw's one expression here
    names the defect at planning instead. This is NOT the full
    required-inputs table cycle 6 deferred: every other input
    keeps the behavior it has today — a node WITH a target and no
    content writes an empty file, which is the claw's defined
    behavior, not this floor's business. The outputs access is
    guarded to list/tuple: the claw itself would crash on an
    exotic outputs value at execution, and a planning rejection
    is the honest name for that too.
    """
    errors: list[str] = []
    for node in nodes:
        if node.assigned_claw not in ("scaffold", "file_writer"):
            continue
        inputs = node.inputs or {}
        target = inputs.get("file_path") or inputs.get("path")
        if not target:
            outputs = inputs.get("outputs")
            if isinstance(outputs, (list, tuple)) and outputs:
                target = outputs[0]
        if isinstance(target, str) and target:
            continue
        errors.append(
            f"Planner node '{node.id}' uses the scaffold claw but "
            "names no target file: its inputs carry no 'file_path', "
            "'path', or 'outputs' entry, so the claw has nothing "
            "to write. Name the file the node writes in "
            "'file_path' and give its full new content in "
            "'content'."
        )
    return errors
