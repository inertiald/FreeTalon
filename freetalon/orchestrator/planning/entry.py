"""Top-level planning entrypoints: build_execution_plan, plan_task_intent (H4-B), replan_from_brief."""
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

from .prompt_formatting import (
    _PLANNER_NUM_CTX,
)


def _no_change_node_ids(filled_dicts: list[dict[str, Any]]) -> list[str]:
    """Ids of filled nodes the fill completed as no-change.

    Campaign build #17: read off the filled dicts (the fill's
    system stamp, _materialized_from="no_change") for the
    plan-emission metadata — the record that a node's content is
    the file as it stands because the model declared no-change
    and the fill verified the declaration, not because the node
    was authored whole.
    """
    return [
        str(raw.get("id"))
        for raw in filled_dicts
        if isinstance(raw, dict)
        and (raw.get("inputs") or {}).get("_materialized_from")
        == "no_change"
    ]


def _restamp_no_change_nodes(
    assembled: list[PlanNode], filled_dicts: list[dict[str, Any]]
) -> None:
    """Restamp the no-change provenance on assembled nodes.

    Campaign build #17: assembly parse strips _materialized_from
    from raw node dicts (only materialization may set it, so a
    model cannot forge an exemption), and a no-change node's
    content was not produced by materialization, so its stamp
    would be lost there. The filled dicts are the system-side
    record: an assembled node whose target and content match a
    no-change filled dict exactly gets the stamp back, so the
    plan record (the run store's plan versions) shows which
    writes are verified no-ops. Content identity is re-verified
    here — a node whose content differs from the filled dict's
    is never stamped.
    """
    declared = [
        raw
        for raw in filled_dicts
        if isinstance(raw, dict)
        and (raw.get("inputs") or {}).get("_materialized_from")
        == "no_change"
    ]
    if not declared:
        return
    for node in assembled:
        inputs = node.inputs or {}
        content = inputs.get("content")
        if not isinstance(content, str):
            continue
        target = _node_write_target(node)
        for raw in declared:
            raw_inputs = raw.get("inputs") or {}
            if raw_inputs.get("content") == content and (
                raw_inputs.get("file_path") or raw_inputs.get("path")
            ) == target:
                inputs["_materialized_from"] = "no_change"
                break


def build_execution_plan(
    intent: TaskIntent,
    nodes: list[PlanNode] | list[dict[str, Any]],
    metadata: dict[str, Any] | None = None,
    *,
    plan_id: str | None = None,
) -> ExecutionPlan:
    """Build a validated ExecutionPlan from an intent and node list."""
    return ExecutionPlan(
        plan_id=plan_id or _plan_id_for_intent(intent),
        intent=intent,
        nodes=normalize_plan_nodes(nodes),
        status=PlanStatus.DRAFT,
        metadata=metadata or {},
    )


PLAN_TASK_INTENT_MAX_REPAIRS = 4


def _record_planning_failure(
    intent: TaskIntent,
    exc: LLMResponseError,
    *,
    plan_id: str | None,
    started: float,
    started_at: str,
    attempt_sink: Callable[[dict[str, Any]], None] | None,
) -> str | None:
    """Write the run record for a terminal planning failure.

    Campaign build #17: the driver flow plans BEFORE any
    LoopRunner exists, so a planning failure there created no
    run record at all — no contract, no planner attempts file,
    no summary, no verdict; the failure existed only as a
    traceback in the driver's log (exam arms #17 and #26). A
    planning failure INSIDE a run is recorded by the loop
    (escalation → _finish_run → the run's summary and attempts
    files); this routes the pre-run failure into the same
    machinery — the same RunStore record shape (contract.json
    via create_run, the buffered attempts drained into
    planner_attempts.jsonl exactly as run_plan drains them, and
    a summary.md in _write_summary's line format) with the
    verdict the loop's vocabulary already has for a plan that
    failed before execution: FAIL, its detail naming the
    planning failure.

    Recording applies only when the attempts have no other
    owner and the record has a home: a caller-supplied
    ``attempt_sink`` (or an outer scope's installed sink) means
    the attempts already flow to a record the caller owns, and
    the intent's ``workspace`` constraint — the fact the drivers
    stamp with the workspace whose runs/ directory their
    LoopRunner reads — names the store. Returns the new run id,
    or None when recording does not apply. Recording is
    observability, never a gate: a failure inside it is noted
    on stdout and the original exception stands.
    """
    if attempt_sink is not None or _ATTEMPT_SINK is not None:
        return None
    workspace = (intent.constraints or {}).get("workspace")
    if not isinstance(workspace, str) or not workspace:
        return None
    base = Path(workspace)
    if not base.is_dir():
        return None
    try:
        store = RunStore(base / "runs")
        run_id = new_run_id()
        _delta_recovery = getattr(exc, "delta_recovery", None)
        effective_plan_id = plan_id or _plan_id_for_intent(intent)
        store.create_run(
            run_id,
            {
                "objective": intent.goal,
                "planning_failure": {
                    "error": str(exc),
                    "error_type": type(exc).__name__,
                    "plan_id": effective_plan_id,
                    "recorded_at": datetime.now(UTC).isoformat(),
                    **(
                        {"delta_recovery": _delta_recovery}
                        if isinstance(_delta_recovery, dict)
                        else {}
                    ),
                },
            },
        )

        def _sink(record: dict[str, Any]) -> None:
            # The loop's own sink split (build #13): seam records
            # to seam_attempts.jsonl, planner records to
            # planner_attempts.jsonl.
            if record.get("kind") == "seam_attempt":
                store.append_seam_attempt(run_id, record)
            else:
                store.append_planner_attempt(run_id, record)

        drain_pending_planner_attempts(_sink)
        elapsed_s = time.monotonic() - started
        lines = [
            f"# Run {run_id}",
            "",
            f"- Started: {started_at}",
            f"- Elapsed: {elapsed_s:.1f}s",
            f"- Goal: {intent.goal}",
            f"- Plan: {effective_plan_id} (status failed, "
            "0 version(s))",
            f"- Goal verdict: **{VERDICT_FAIL}** — planning "
            f"failure: {exc}",
            "",
            "Escalation: planning failed before execution: "
            f"{exc}",
            "",
        ]
        store.write_summary(run_id, "\n".join(lines))
        return run_id
    except Exception as record_exc:  # noqa: BLE001 — observability, not a gate
        print(
            "planning failure recording failed "
            f"({type(record_exc).__name__}: {record_exc}); the "
            "planning failure itself stands in the log only."
        )
        return None


def plan_task_intent(
    intent: TaskIntent,
    settings: LLMSettings | None = None,
    *,
    plan_id: str | None = None,
    max_repairs: int = PLAN_TASK_INTENT_MAX_REPAIRS,
    repo_root: str | Path | None = None,
    attempt_sink: Callable[[dict[str, Any]], None] | None = None,
) -> ExecutionPlan:
    """Generate a validated execution plan DAG for a TaskIntent.

    Rejected output (bad JSON, unknown claw, unmeasurable node) is sent
    back to the model for correction, up to ``max_repairs`` times. The
    prompt carries the repo context (fix 1) so the model plans against
    the code that actually exists. When the goal names an existing route,
    the prompt also carries the grounded ROUTE GOAL shape, so the first
    attempt already has the valid move in front of it instead of having
    to discover it by trial and error.

    Campaign build #9: ``attempt_sink``, when given, is installed
    as the planner attempt sink for this call (see
    planner_attempt_sink) — every skeleton and content-fill
    attempt is recorded to it as well as to stdout. A sink already
    installed by an outer scope (a run's) is restored on exit.

    Campaign build #17: a terminal LLMResponseError (skeleton
    repair exhaustion, content-fill exhaustion, spec grounding)
    is recorded as a run record before anything else happens,
    when the recording applies (see _record_planning_failure).

    Campaign build #26: the recorded failure is then RETURNED,
    not raised — a FAILED plan with zero nodes whose metadata
    carries the ``planning_failure`` stamp {error, error_type,
    run_id}. Build #17's contract rested on callers handling the
    annotated raise; arm #34 measured that no caller does (both
    drivers call this function bare, so the raise killed the
    process with a traceback and the LoopRunner never ran). The
    invariant now: planning failure is a recorded outcome, never
    an uncaught exception — LoopRunner.run_plan finishes a
    stamped plan as the recorded FAIL, with no execution, no
    versions, and no re-plans.
    """
    started = time.monotonic()
    started_at = datetime.now(UTC).isoformat()
    try:
        if attempt_sink is None:
            return _plan_task_intent(
                intent,
                settings,
                plan_id=plan_id,
                max_repairs=max_repairs,
                repo_root=repo_root,
            )
        with planner_attempt_sink(attempt_sink):
            return _plan_task_intent(
                intent,
                settings,
                plan_id=plan_id,
                max_repairs=max_repairs,
                repo_root=repo_root,
            )
    except LLMResponseError as exc:
        run_id = _record_planning_failure(
            intent,
            exc,
            plan_id=plan_id,
            started=started,
            started_at=started_at,
            attempt_sink=attempt_sink,
        )
        # Constructed directly, not via build_execution_plan:
        # that helper normalizes the node list and refuses an
        # empty one (EmptyPlanError) — an empty plan is exactly
        # the shape a planning failure needs.
        failure: dict[str, Any] = {
            "error": str(exc),
            "error_type": type(exc).__name__,
            "run_id": run_id,
        }
        # Delta pass-2 build (2026-12-19) slice 2: the terminal
        # exception's delta_recovery attribute (attach_delta_accounting)
        # is serialized into the planning_failure stamp, so the loop's
        # run_state record and any other metadata consumer can read
        # the counters instead of reconstructing them from prompts.
        delta_recovery = getattr(exc, "delta_recovery", None)
        if isinstance(delta_recovery, dict):
            failure["delta_recovery"] = delta_recovery
        # Observability rider (2026-12-23): the terminal
        # exception's completion counters (attach_completion_
        # accounting) are serialized into the stamp beside
        # delta_recovery, so a failed call's completion
        # engagement reaches run_state instead of being lost
        # with the call.
        for _counter_key in (
            "suite_gate_completions",
            "unittest_module_completions",
        ):
            _counter = getattr(exc, _counter_key, None)
            if isinstance(_counter, dict):
                failure[_counter_key] = _counter
        error_records = getattr(exc, "plan_errors", None)
        if error_records:
            failure["error_codes"] = sorted(
                {record.code for record in error_records}
            )
        return ExecutionPlan(
            plan_id=plan_id or _plan_id_for_intent(intent),
            intent=intent,
            nodes=[],
            status=PlanStatus.FAILED,
            metadata={"planning_failure": failure},
        )


def _plan_task_intent(
    intent: TaskIntent,
    settings: LLMSettings | None = None,
    *,
    plan_id: str | None = None,
    max_repairs: int = PLAN_TASK_INTENT_MAX_REPAIRS,
    repo_root: str | Path | None = None,
) -> ExecutionPlan:
    """plan_task_intent's body (build #9 split it out so the
    public entry can scope the attempt sink)."""
    workspace = (intent.constraints or {}).get("workspace")
    index = build_repo_index(repo_root)
    context = format_repo_context(index, workspace=workspace)
    # Spec grounding (2026-11-23): a spec file the goal names is
    # loaded verbatim into the prompt (goal_named_specs) — the
    # goal's prose alone first carried a restated summary the loop
    # implemented instead of the spec (exam re-arm #3), then,
    # scrubbed, nothing at all (re-arm #4). An oversized or
    # unreadable named spec raises here, before any call: planning
    # fails loudly rather than running ungrounded.
    specs = goal_named_specs(
        intent.goal, resolve_repo_root(repo_root), index
    )
    spec_section = ""
    if specs:
        spec_section = f"\n\n{format_spec_context(specs)}"
    # Contract clauses (campaign build #3): the same specs compile
    # deterministically into the frozen clause list — the prompt
    # carries the IDs the plan must cover, parse validates the
    # coverage declarations against the list, and the accepted
    # plan's metadata carries the list itself (system-owned, below)
    # for the loop's probes, briefs, and verdict gate.
    clauses = clauses_for_specs(specs)
    if specs and not clauses:
        # H4-B freeze-gate warning (2026-12-31): the goal-named
        # spec(s) extract to a zero-length frozen list -- see
        # frozen_clause_preflight_warnings in contract_clauses.
        # Planning continues clause-less (the empty list counts as
        # unsupplied at parse time, below); the warning names the
        # authoring mismatch instead of trapping the draw.
        for _warning in frozen_clause_preflight_warnings(specs):
            print(f"WARNING: {_warning}")
    # Parse-time clause argument: an empty list counts as
    # unsupplied (H4-B), so None -- parse_planner_response's own
    # unsupplied value, which it converts to the sentinel for the
    # collector -- rides instead of []. (The raw sentinel object
    # itself is NOT safe here: _call_llm_with_repair and the fill
    # helpers iterate a truthy clauses argument.)
    parse_clauses = clauses if clauses else None
    clauses_section = ""
    if clauses:
        clauses_section = f"\n\n{format_clauses_block(clauses)}"
    # Existing-file inventory (campaign build #4): the tree's
    # existing files with their definition counts, under the
    # standing rule that existing files are never scaffolded. Arm
    # #13's final attempt scaffolded a 47-test leftover module it
    # was never told existed; the preservation guard caught the
    # loss, but only by spending the last repair.
    inventory_section = _existing_files_section(specs, repo_root)

    shape = _route_goal_shape(intent.goal, repo_root, delta=False)
    shape_block = f"\n\n{shape}" if shape else ""
    # Retry #22: the shape sat at ~70% of the initial prompt (offset
    # 2845 of 4093 chars), ahead of the instruction paragraph. The
    # shape is the decision the model has to make, so it goes last —
    # immediately before "JSON Output:" — instead of ahead of the
    # instruction. Only ~13 chars ("\n\nJSON Output:") follow it.
    user_prompt = (
        f"{context}{spec_section}{clauses_section}{inventory_section}\n\n"
        f"{_format_intent_for_prompt(intent)}\n\n"
        "Produce a NEW execution plan DAG for the goal above. Your output "
        "must be a JSON object with a \"nodes\" array — do NOT repeat the "
        "goal text or any JSON from this prompt.\n"
        "\nSPLIT EMISSION (campaign build #5): emit the plan SKELETON "
        "only. Do NOT include any file \"content\", \"edits\", or "
        "\"anchor\" in any node — file payloads are requested "
        "separately, one node at a time, after the skeleton is "
        "accepted. For each scaffold/file_writer node, declare "
        "inputs \"content_intent\": \"create\" for a NEW file (filled "
        "with its full content), \"edit\" for an EXISTING file "
        "(filled with scoped/anchored edits), or \"whole_file\" for "
        "an existing file that must be rewritten whole (which "
        "requires the overwrite_justification + impact-check pair "
        "the modify rules demand). Keep each node's file_path, "
        "depends_on, criteria, and inputs.clauses declarations "
        "exactly as a full plan would carry them. Bash/command "
        "nodes keep their command in the skeleton as usual.\n"
        "\nFIELD LENGTHS (hard limits, judged exactly): keep each "
        f"node's {_prose_caps_contract_text()}. A field over its "
        "limit rejects the whole skeleton. State only what the node "
        "does — no justification, background, or extended explanation "
        "in skeleton fields; detail belongs to the payload fill "
        "phases, requested separately after the skeleton is "
        "accepted.\n"
        # The NODE SHAPE block rides in the prompt tail, just
        # before the route-goal shape segment: the bare-heading
        # tail is deliberate and test-pinned (the Retry #22
        # arrangement — test_orchestrator_llm asserts the prompt
        # ends with the literal "JSON Output:" and that a route
        # goal's shape is the last content before it). Every
        # sibling prompt carried the node shape — formatter,
        # repair, replan — but the first-attempt skeleton prompt
        # never did, so the model met the shape only inside its
        # first rejection. The envelope schema travels out-of-band
        # (format_schema on the Ollama request) and carries no
        # field caps, so the shape and the caps both have to be
        # in this text.
        f"NODE SHAPE — {_NODE_SHAPE_EXAMPLE}\n\n"
        f"{shape_block}\n\n"
        "JSON Output:"
    )
    nodes, metadata = _call_llm_with_repair(
        planner_system_prompt(),
        user_prompt,
        settings,
        max_repairs=max_repairs,
        goal_text=intent.goal,
        workspace=workspace,
        repo_root=repo_root,
        clauses=parse_clauses,
        formatter=formatter_settings_from_env(),
        skeleton=True,
        attempt_phase="plan_skeleton",
    )
    # Campaign build #5, phase 2 + assembly: fill each content-less
    # write node with its own call, then run the filled plan
    # through the ordinary full parse — the assembled plan is
    # indistinguishable in shape from a single-shot plan, and the
    # contract derivation/pinning the skeleton phase could not
    # judge (it reads node contents) completes there. A plan the
    # model emitted pre-filled needs neither step.
    filled = _fill_plan_contents(
        nodes,
        settings=settings,
        goal_text=intent.goal,
        repo_root=repo_root,
        clauses=clauses,
        spec_section=spec_section,
        inventory_section=inventory_section,
        attempt_phase="content_fill",
    )
    if filled is not None:
        (
            filled_dicts,
            fill_attempts,
            prefilled_ids,
            prefilled_rerouted_ids,
        ) = filled
        assembled_nodes, assembled_metadata = parse_planner_response(
            json.dumps({"nodes": filled_dicts, "metadata": {}}),
            goal_text=intent.goal,
            workspace=workspace,
            repo_root=repo_root,
            clauses=parse_clauses,
            # The skeleton parse's own relocation records: the
            # relocated nodes this parse re-judges regain their
            # system stamp from them (see
            # _restamp_suite_relocations). A skeleton that
            # relocated nothing passes None and this parse is
            # byte-unchanged.
            prior_suite_relocations=(metadata or {}).get(
                SUITE_RELOCATIONS_METADATA_KEY
            ),
        )
        _restamp_no_change_nodes(assembled_nodes, filled_dicts)
        nodes = assembled_nodes
        metadata = dict(metadata or {})
        if assembled_metadata.get(CONTRACT_METADATA_KEY) is not None:
            metadata[CONTRACT_METADATA_KEY] = assembled_metadata[
                CONTRACT_METADATA_KEY
            ]
        emission: dict[str, Any] = {
            "phases": ["skeleton", "content_fill"],
            "content_attempts": fill_attempts,
            "prefilled": prefilled_ids,
        }
        if _chunked_emission_enabled():
            emission["chunked_emission"] = {
                "atomic": True,
                "chunks": sorted(fill_attempts),
            }
        if prefilled_rerouted_ids:
            # Campaign build #31: never non-empty on this path
            # (the reroute requires the re-plan phase); stamped
            # uniformly so both callers' records share one shape.
            emission["prefilled_rerouted"] = prefilled_rerouted_ids
        no_change_ids = _no_change_node_ids(filled_dicts)
        if no_change_ids:
            emission["no_change_nodes"] = no_change_ids
        metadata[PLAN_EMISSION_METADATA_KEY] = emission
    # Cycle 4: record the repo this plan was grounded against in its
    # metadata, so the executor resolves the plan's relative
    # references (./.venv/bin/python, scaffold targets, criterion
    # paths) against the same base the validators above judged them
    # by. Plan metadata is the established channel for planning facts
    # execution needs (cf. rejected_approaches, seeded the same way);
    # the loop's re-plan rebuild copies the metadata dict whole, so
    # the stamp survives into delta plans. This records a fact only —
    # no validation or steering behavior changes.
    metadata = dict(metadata or {})
    metadata.setdefault("repo_root", str(resolve_repo_root(repo_root)))
    # The spec record is system-owned trail, stamped from the
    # loader's result like the contract_reask record in
    # _call_llm_with_repair: cleared first, so a value a model
    # payload carried under the key never survives.
    metadata.pop(SPEC_CONTEXT_METADATA_KEY, None)
    if specs:
        metadata[SPEC_CONTEXT_METADATA_KEY] = [
            spec.record() for spec in specs
        ]
    # The frozen clause list is system-owned trail like the spec
    # record: cleared first (a model payload value under the key
    # never survives), then set from this call's own extraction.
    metadata.pop(CLAUSES_METADATA_KEY, None)
    if clauses:
        metadata[CLAUSES_METADATA_KEY] = clauses
    return build_execution_plan(intent, nodes, metadata, plan_id=plan_id)


_SUSPECT_TEST_CAP = 10


_SUSPECT_METHOD_LINES = 40


_SUSPECT_METHOD_CHARS = 1600


_SUSPECT_SEARCH_FILE_CAP = 400


_SUSPECT_SEARCH_SKIP_DIRS = frozenset(
    {".git", ".venv", "__pycache__", "node_modules", "models"}
)


def _root_relative(path_text: str, root: Path) -> str:
    """A path as a repo-relative posix string, when it is under root."""
    path = Path(path_text)
    if path.is_absolute():
        try:
            return path.relative_to(root).as_posix()
        except ValueError:
            return path.as_posix()
    return path.as_posix()


def _is_test_file_name(path: Path) -> bool:
    name = path.name
    return name.endswith(".py") and (
        name.startswith("test_")
        or name.endswith("_test.py")
        or "tests" in path.parts
    )


def _test_id_candidates(test_id: str, root: Path) -> list[tuple[Path, str]]:
    """(file, method) candidates for a failing test identifier.

    pytest nodeids name the file outright ("tests/test_x.py::C::test_m");
    unittest identifiers are dotted ("pkg.mod.Class.test_m") — the
    method is the last component and the module is a prefix of the
    rest, tried longest-first (the class name is not a module).
    Existence and content are the caller's check.
    """
    if "::" in test_id:
        file_part, _, rest = test_id.partition("::")
        method = rest.split("::")[-1]
        return [(root / file_part, method)] if method else []
    parts = test_id.split(".")
    if len(parts) < 2:
        return []
    method = parts[-1]
    candidates: list[tuple[Path, str]] = []
    for cut in range(len(parts) - 1, 0, -1):
        base = root.joinpath(*parts[:cut])
        candidates.append((base.with_suffix(".py"), method))
        candidates.append((base / "__init__.py", method))
    return candidates


def _test_method_source(path: Path, method: str) -> str | None:
    """The source lines of one test method in a file, bounded.

    AST-located (module level or inside a class), sliced by line
    numbers, then capped by lines and by characters like every
    other excerpt the brief carries. None when the file does not
    parse or defines no such method.
    """
    try:
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source)
    except (OSError, SyntaxError, UnicodeDecodeError, ValueError):
        return None
    for node in ast.walk(tree):
        if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == method
            and node.end_lineno is not None
        ):
            lines = source.splitlines()[node.lineno - 1 : node.end_lineno]
            text = "\n".join(lines[:_SUSPECT_METHOD_LINES])
            if len(text) > _SUSPECT_METHOD_CHARS:
                text = text[: _SUSPECT_METHOD_CHARS - 3] + "..."
            return text
    return None


def _locate_failing_test(
    test_id: str, root: Path
) -> tuple[Path, str] | None:
    """Locate a failing test's (file, method) on disk, or None.

    Direct candidates first (nodeid path / dotted module path); the
    fallback is a bounded search of the repo's test files for a
    definition of the method name, in sorted path order so the
    result is deterministic.
    """
    for candidate, method in _test_id_candidates(test_id, root):
        if candidate.is_file() and _test_method_source(candidate, method):
            return candidate, method
    method = test_id.replace("::", ".").split(".")[-1]
    if not method.startswith("test"):
        return None
    scanned = 0
    for path in sorted(root.rglob("*.py")):
        if any(part in _SUSPECT_SEARCH_SKIP_DIRS for part in path.parts):
            continue
        if not _is_test_file_name(path):
            continue
        scanned += 1
        if scanned > _SUSPECT_SEARCH_FILE_CAP:
            break
        if _test_method_source(path, method):
            return path, method
    return None


def _produced_module_form(rel_path: str) -> str:
    """The dotted module form of a produced .py path."""
    form = rel_path[:-3] if rel_path.endswith(".py") else rel_path
    if form.endswith("/__init__"):
        form = form[: -len("/__init__")]
    return form.replace("/", ".")


def _test_file_exercised_modules(
    test_path: Path, root: Path, produced_files: Collection[str]
) -> list[str]:
    """Produced non-test modules a test file imports or names.

    Import statements are the primary evidence: absolute imports
    match by dotted prefix in either direction, and relative imports
    are resolved against the test file's own package. A produced
    module whose name appears as a word in the source also counts —
    plans name modules in strings (importlib, subprocess commands)
    as well as imports. Produced test files are never exercised
    modules: the suspect is the code under test, not another test.
    """
    try:
        source = test_path.read_text(encoding="utf-8")
        tree = ast.parse(source)
    except (OSError, SyntaxError, UnicodeDecodeError, ValueError):
        return []
    try:
        package_parts = list(test_path.parent.relative_to(root).parts)
    except ValueError:
        package_parts = []
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                keep = len(package_parts) - (node.level - 1)
                base = package_parts[:keep] if keep > 0 else []
                module = ".".join(base + ([node.module] if node.module else []))
            else:
                module = node.module or ""
            if module:
                imported.add(module)
                for alias in node.names:
                    imported.add(f"{module}.{alias.name}")
    exercised: list[str] = []
    for produced in produced_files:
        rel = _root_relative(str(produced), root)
        if not rel.endswith(".py") or _is_test_file_name(Path(rel)):
            continue
        if rel == _root_relative(str(test_path), root):
            continue
        form = _produced_module_form(rel)
        stem = Path(rel).stem
        # An import names the module itself, or something under it
        # ("from pkg.store import CodeConflict"). Importing a parent
        # package alone does not mark every produced submodule as
        # exercised — that access shows up as a name in the source,
        # which by_name below catches.
        by_import = any(
            name == form or name.startswith(form + ".") for name in imported
        )
        by_name = len(stem) >= 3 and (
            re.search(rf"\b{re.escape(stem)}\b", source) is not None
        )
        if by_import or by_name:
            exercised.append(rel)
    return sorted(exercised)


def _test_suspect_evidence(
    brief: dict[str, Any],
    test_path: Path,
    test_rel: str,
    modules: Collection[str],
) -> str | None:
    """Why the failing TEST itself is the suspect, or None (#146).

    Two independent evidence shapes (diagnosis #145, run 3):
    (1) traceback frames in the brief's captured diagnostics live
    in the test file (its helper/assertion path) and NO frame
    lives in any exercised produced module — the failure happened
    inside the test, before the code under test could matter;
    (2) the generated-test safety probe flags the test file (the
    HEAD-body parse: json.loads on a body http.client never
    delivers for HEAD). Either makes the test file a PRIMARY
    suspect target, named before the re-plan, not only inside the
    stagnation gate's terminal rejection.
    """
    try:
        content = test_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        content = ""
    if content:
        for gap in generated_test_safety_gaps(content):
            if "HEAD" in gap:
                return f"generated-test safety probe: {gap}"
    blob_parts: list[str] = []
    for node in brief.get("failed_nodes") or []:
        if isinstance(node, dict):
            for key in (
                "diagnostics",
                "repeated_diagnostic",
                "error",
                "implementation_traceback",
            ):
                value = node.get(key)
                if isinstance(value, str) and value:
                    blob_parts.append(value)
    blob = "\n".join(blob_parts)
    if not blob:
        return None
    frames = re.findall(r'File "([^"]+)", line \d+', blob)
    if not frames:
        return None

    def _norm(path_text: str) -> str:
        return path_text.replace("\\", "/").lstrip("./")

    test_frames = [f for f in frames if _norm(f).endswith(test_rel)]
    if not test_frames:
        return None
    module_set = {str(module) for module in modules}
    module_frames = [
        f for f in frames if any(_norm(f).endswith(m) for m in module_set)
    ]
    if module_frames:
        return None
    # BACKLOG #148: socketserver prints handler exceptions as a
    # separate block ("Exception occurred during processing of
    # request ...") in the same stderr; those frames never appear
    # in the unittest traceback the tail excerpt carries, and at
    # e447e71 they held the exercised server.py frames while this
    # function asserted none existed. Scan those blocks
    # explicitly: an exercised-module frame inside a
    # handler-exception block vetoes the suspect verdict -- the
    # "none of the modules it exercises" premise is false there.
    handler_frames: list[str] = []
    for chunk in blob.split(
        "Exception occurred during processing of request"
    )[1:]:
        handler_frames.extend(
            re.findall(r'File "([^"]+)", line \d+', chunk)
        )
    if any(
        any(_norm(f).endswith(m) for m in module_set)
        for f in handler_frames
    ):
        return None
    return (
        "the failure traceback's frames live in the test file "
        f"({test_rel}) and in none of the modules it exercises "
        f"({', '.join(sorted(module_set)) or 'none'}) — the failure "
        "is inside the test's own helper/assertion path"
    )


def _test_not_suspect_evidence(
    brief: dict[str, Any],
    test_rel: str,
    modules: Collection[str],
) -> str | None:
    """Why the failing TEST is affirmatively NOT suspect, or None.

    BACKLOG #162 (B3, negative-determination steering;
    verification #6 diagnosis B): _test_suspect_evidence returning
    None covers two very different situations -- no evidence at
    all, and affirmative implementation-side evidence: traceback
    frames in a module the test exercises, the same evidence that
    vetoes suspect shape (2) (and rides the #148 handler-exception
    blocks, which are part of the same diagnostics blob). Only
    the second is a determination. Run 30's briefs were silent on
    the point -- the briefs' tracebacks carried frames in
    freetalon/logstream/server.py (do_GET) all along -- and the
    planner filled the silence with edits to the (correct) tests
    in three consecutive versions. This helper names the second
    situation so _replan_diagnostics can state it in the brief:
    steering, not a gate.
    """
    blob_parts: list[str] = []
    for node in brief.get("failed_nodes") or []:
        if isinstance(node, dict):
            for key in (
                "diagnostics",
                "repeated_diagnostic",
                "error",
                "implementation_traceback",
            ):
                value = node.get(key)
                if isinstance(value, str) and value:
                    blob_parts.append(value)
    blob = "\n".join(blob_parts)
    if not blob:
        return None
    frames = re.findall(r'File "([^"]+)", line \d+', blob)
    if not frames:
        return None
    module_set = {str(module) for module in modules}
    if not module_set:
        return None

    def _norm(path_text: str) -> str:
        return path_text.replace("\\", "/").lstrip("./")

    module_frames = [
        f for f in frames if any(_norm(f).endswith(m) for m in module_set)
    ]
    if not module_frames:
        return None
    return (
        "the failure traceback's frames live in the module(s) the "
        f"test exercises ({', '.join(sorted(module_set))}) -- the "
        "implementation raised the failure the test reported"
    )


_SKELETON_PROMPT_TOKEN_BUDGET = _PLANNER_NUM_CTX - 2048


def _estimate_prompt_tokens(system_prompt: str, user_prompt: str) -> int:
    """Conservative prompt-token estimate (chars / 3.5, rounded up).

    Calibration: the planner's own Gemma measurements put dense
    source at ~4.25 chars/token (api.py: 10,000 chars ~= 2,350
    tokens, build #30 note); dividing by 3.5 over-estimates by
    ~20% against that density, so a prompt that passes this gate
    has margin against the real tokenizer. No tokenizer
    dependency is taken: the models/ tokenizer is not importable
    from every worktree this code runs in.
    """
    total = len(system_prompt) + len(user_prompt)
    return -(-total * 2 // 7)


def _brief_with_tail_diagnostics(
    brief: dict[str, Any], *, tail_chars: int = 800
) -> dict[str, Any]:
    """A brief copy whose failed-node diagnostics keep only tails."""
    trimmed = dict(brief)
    nodes: list[Any] = []
    for node in brief.get("failed_nodes") or []:
        if isinstance(node, dict):
            node = dict(node)
            diagnostics = node.get("diagnostics")
            if isinstance(diagnostics, str) and len(diagnostics) > tail_chars:
                node["diagnostics"] = (
                    "... [diagnostics compacted to the tail by the "
                    "skeleton prompt budget gate]\n"
                    + diagnostics[-tail_chars:]
                )
        nodes.append(node)
    trimmed["failed_nodes"] = nodes
    return trimmed


def _replan_diagnostics(
    brief: dict[str, Any],
    root: Path,
    *,
    has_spec: bool,
    spec_paths: Collection[str] = (),
    compact: bool = False,
) -> tuple[str, dict[str, dict[str, Any]]]:
    """The re-plan prompt's diagnostics block + the suspect map.

    ("", {}) when the brief names no failing tests — a re-plan
    whose failure was not a test run prompts exactly as before. The
    suspect map (per failing test: its file on disk, the produced
    modules it exercises) is returned for the caller to stamp back
    into the brief; the block renders the same facts plus the
    test's bounded source and the precedence rule.
    """
    failing = [str(test) for test in brief.get("failing_tests") or []]
    if not failing:
        return "", {}
    produced = brief.get("produced_files") or []
    suspect_map: dict[str, dict[str, Any]] = {}
    lines = [
        "Re-plan diagnostics (system — computed from this run's "
        "measurements and the files on disk, not from a model's "
        "account of them):"
    ]
    for test_id in failing[:_SUSPECT_TEST_CAP]:
        entry: dict[str, Any] = {"file": None, "modules": []}
        located = _locate_failing_test(test_id, root)
        lines.append(f"Failing test {test_id}:")
        if located is not None:
            path, method = located
            entry["file"] = _root_relative(str(path), root)
            entry["modules"] = _test_file_exercised_modules(
                path, root, produced
            )
            lines.append(f"  defined in {entry['file']}:")
            # BACKLOG #146 budget gate, compaction level 4: the
            # per-test method excerpts are the diagnostics block's
            # largest component; a compact rebuild keeps the
            # names, files, modules and suspect verdicts and drops
            # the excerpts.
            excerpt = None if compact else _test_method_source(path, method)
            if excerpt:
                lines.extend(
                    f"    {line}" for line in excerpt.splitlines()
                )
            modules = entry["modules"]
            lines.append(
                "  exercises produced modules: "
                + (", ".join(modules) if modules else "(none identified)")
            )
            # BACKLOG #146: surface a test-suspect BEFORE the
            # re-plan (diagnosis #145 run 3: the guidance arrived
            # only inside the terminal stagnation rejection, after
            # two deltas aimed at a file that could never fix it).
            suspect_reason = _test_suspect_evidence(
                brief, path, entry["file"], modules
            )
            if suspect_reason is None:
                # BACKLOG #162 (B3): when the evidence
                # affirmatively clears the test, say so in the
                # brief -- silence read as permission in run 30,
                # whose planner edited correct tests in three
                # consecutive versions while the implementation's
                # frames sat in the diagnostics.
                negative_reason = _test_not_suspect_evidence(
                    brief, entry["file"], modules
                )
                if negative_reason is not None:
                    # The "test_suspect" KEY stays absent -- its
                    # presence is the suspect signal consumers
                    # read (#146/#148 pin exactly that).
                    entry["not_test_suspect_reason"] = negative_reason
                    lines.append(
                        f"  NOT TEST-SUSPECT (system): {entry['file']} "
                        "was evaluated by the system's test-suspect "
                        "machinery and was NOT judged defective -- "
                        f"{negative_reason}. The test is correct; "
                        "repair the implementation, not the tests. "
                        f"Do not edit {entry['file']}."
                    )
            if suspect_reason is not None:
                entry["test_suspect"] = True
                entry["test_suspect_reason"] = suspect_reason
                lines.append(
                    f"  TEST SUSPECT (system): {entry['file']} is a "
                    f"PRIMARY suspect target for this failure — "
                    f"{suspect_reason}. Fix the test where it "
                    "contradicts HTTP semantics / the governing "
                    "spec; do not keep editing only the exercised "
                    "module(s)."
                )
                lines.append(
                    "  WIDEN-OR-DIE GATE RULE (system): the "
                    "stagnation gate rejects a delta confined to "
                    "the files the last change touched when the "
                    "same tests keep failing. A delta that does "
                    f"not include {entry['file']} (a never-revised "
                    "suspect) risks terminal rejection as "
                    "stagnation — widen the write set to include "
                    "the test file, or carry a substantive change "
                    "to a different suspect."
                )
        else:
            lines.append(
                "  (its source was not located in this repo — it may "
                "live outside the produced files)"
            )
        suspect_map[test_id] = entry
    if has_spec:
        names = ", ".join(spec_paths) or "the goal-named spec"
        lines.append(
            f"Precedence (system): {names} is the authoritative "
            "specification for this goal. Tests produced during this "
            "run are derived artifacts: where a produced test "
            "contradicts the spec, the test is wrong — fix the test, "
            "not the code. Where a failing test exercises a module, "
            "the module AND the test are both suspects."
        )
    else:
        lines.append(
            "Precedence (system): no external spec governs this run; "
            "the goal text governs. Tests produced during this run "
            "are derived artifacts and can themselves be wrong: where "
            "a produced test contradicts the goal, fix the test, not "
            "the code. Where a failing test exercises a module, the "
            "module AND the test are both suspects."
        )
    return "\n".join(lines), suspect_map


def _probe_repair_diagnostics(
    brief: dict[str, Any],
    *,
    has_spec: bool,
    spec_paths: Collection[str] = (),
) -> tuple[str, dict[str, dict[str, Any]], list[str]]:
    """Probe-derived diagnostics + suspect map for the seams (#12).

    The counterpart of _replan_diagnostics for a brief whose
    failure named no failing tests — the timeout class: the plan's
    own test node hung, so there are no test IDs to locate, and
    both repair seams declined in every arm-#21 cycle for exactly
    that absence. The loop's contract probes, though, recorded
    precise per-flow failures against the produced file they
    exercised. When those failures name exactly one file
    (contract_clauses.probe_suspect_map, over the loop-stamped
    brief["probe_suspect"] when present, else derived here from
    the brief's verbatim probe failures), the failed flows stand
    in for failing tests: each flow becomes one synthetic failing
    entry ("probe:<flow>") whose exercised module is the suspect
    file, and the block below is the diagnostics the seam's model
    reads. Returns ("", {}, []) when no single suspect exists —
    the seams then decline exactly as before this build.
    """
    suspect = brief.get("probe_suspect")
    if not isinstance(suspect, dict) or not suspect:
        suspect = probe_suspect_map(brief.get("contract_probe_failures") or [])
    if not suspect:
        return "", {}, []
    target = suspect.get("file")
    flows = suspect.get("flows") or []
    if not isinstance(target, str) or not target or not flows:
        return "", {}, []
    lines = [
        "Probe diagnostics (system — the loop's own contract "
        "probes exercised the produced file below against the "
        "contract and recorded these flow failures; computed from "
        "the run's probe records, not from a model's account of "
        "them):"
    ]
    failing: list[str] = []
    suspect_map: dict[str, dict[str, Any]] = {}
    for entry in flows:
        if not isinstance(entry, dict):
            continue
        flow = str(entry.get("flow") or "flow")
        probe_id = f"probe:{flow}"
        if probe_id in suspect_map:
            continue
        failing.append(probe_id)
        suspect_map[probe_id] = {"file": None, "modules": [target]}
        lines.append(f"Failing probe flow {probe_id}:")
        lines.append(f"  exercised produced file: {target}")
        lines.append(f"  {entry.get('detail') or ''}")
    if not failing:
        return "", {}, []
    if has_spec:
        names = ", ".join(spec_paths) or "the goal-named spec"
        lines.append(
            f"Precedence (system): {names} is the authoritative "
            "specification for this goal, and these records are "
            "the system's own probes against it — the suspect is "
            "the produced file, not the probe. Fix the file so "
            "the recorded flows behave as the contract pins."
        )
    else:
        lines.append(
            "Precedence (system): no external spec governs this "
            "run; the goal text governs, and these records are "
            "the system's own probes — the suspect is the "
            "produced file, not the probe."
        )
    return "\n".join(lines), suspect_map, failing


def _test_file_from_test_id(test_id: str) -> str | None:
    """The test file a failing-test identifier names, when it names one.

    Pytest form (``tests/test_x.py::Cls::test_y``) carries the path
    verbatim. The unittest dotted form
    (``tests.test_x.Cls.test_y``) names the module first: the file
    is the dotted prefix ending at the component that looks like a
    test module (``test_*`` / ``*_test``). A bare method name names
    no file.
    """
    if "::" in test_id:
        head = test_id.split("::", 1)[0]
        return head if head.endswith(".py") else None
    parts = test_id.split(".")
    for idx, part in enumerate(parts[:-1]):
        if part.startswith("test_") or part.endswith("_test"):
            return "/".join(parts[: idx + 1]) + ".py"
    return None


def _failing_test_exercised_clause_ids(brief: dict[str, Any]) -> set[str]:
    """Clauses the brief's failing tests exercise (BACKLOG #149 Fix A).

    Maps each failing test to its test file, then to the clauses
    that file's verification declares -- read off the brief's
    failed nodes: the node whose command runs that test file
    (tier 1), else a failed node whose captured output names the
    file or the test (tier 2), else -- the diagnosis's fallback --
    every failed node's verifies list. Empty when the brief names
    no failing tests.

    Oscillation guard (2026-12-20): a loader failure
    (``unittest.loader._FailedTest.*``) names no test file and no
    test -- it is a verify-attribution failure, not a measurement
    against any clause's implementation. A loader entry must not
    exercise a clause whose ``clause_system_facts`` show its
    implementation passed and no probe failed it
    (implement_passed=true, probe_failed=false): such clauses
    stay verify-only per the #143 facts pass. The guard applies
    to every attribution path in this function, not only the
    tier-fallback: on the preserved runs-35/36 briefs the failed
    verifier's captured stderr literally contains the loader id
    (``test_notes (unittest.loader._FailedTest.test_notes)``),
    so tier 2's test-id-in-text match fires and a fallback-only
    guard never engages there (measured on the preserved briefs
    during the build). Clauses whose facts do not show the
    clearance (implement_passed=false, a probe failure, or no
    facts) are still exercised, and real named failing tests
    keep anchoring must-implement exactly as before.
    """
    failing = [str(t) for t in brief.get("failing_tests") or []]
    if not failing:
        return set()
    failed_nodes = [
        entry for entry in brief.get("failed_nodes") or []
        if isinstance(entry, dict)
    ]

    def _verifies(entry: dict[str, Any]) -> set[str]:
        inputs = entry.get("inputs") or {}
        clauses = inputs.get("clauses") or {}
        if not isinstance(clauses, dict):
            return set()
        return {str(v) for v in clauses.get("verifies") or []}

    def _text(entry: dict[str, Any], *, command_only: bool) -> str:
        inputs = entry.get("inputs") or {}
        parts = [str(inputs.get("command") or inputs.get("cmd") or "")]
        if not command_only:
            parts.append(str(entry.get("diagnostics") or ""))
            for key in ("stderr", "stdout"):
                value = inputs.get(key)
                if isinstance(value, str):
                    parts.append(value)
        return "\n".join(parts)

    exercised: set[str] = set()
    for test_id in failing:
        test_file = _test_file_from_test_id(test_id)
        dotted = (
            test_file[: -len(".py")].replace("/", ".") if test_file else None
        )
        matched: set[str] = set()
        for command_only in (True, False):
            for entry in failed_nodes:
                text = _text(entry, command_only=command_only)
                if test_file and (
                    test_file in text or (dotted is not None and dotted in text)
                ):
                    matched |= _verifies(entry)
                elif not command_only and test_id in text:
                    matched |= _verifies(entry)
            if matched:
                break
        if test_id.startswith("unittest.loader._FailedTest"):
            # Oscillation guard (see docstring): a loader entry
            # cannot exercise a clause the system facts clear.
            facts_raw = brief.get("clause_system_facts")
            facts = facts_raw if isinstance(facts_raw, dict) else {}
            kept: set[str] = set()
            for clause_id in matched:
                fact = facts.get(clause_id)
                if (
                    isinstance(fact, dict)
                    and fact.get("implement_passed")
                    and not fact.get("probe_failed")
                ):
                    continue
                kept.add(clause_id)
            matched = kept
        exercised |= matched
    if not exercised:
        # Tier-fallback (see docstring): every failed node's
        # verifies list -- except that a loader-only failure set
        # cannot exercise a clause the system facts clear
        # (implementation passed, no probe failure).
        loader_only = bool(failing) and all(
            t.startswith("unittest.loader._FailedTest")
            for t in failing
        )
        facts_raw = brief.get("clause_system_facts")
        facts = facts_raw if isinstance(facts_raw, dict) else {}
        for entry in failed_nodes:
            for clause_id in _verifies(entry):
                if loader_only:
                    fact = facts.get(clause_id)
                    if (
                        isinstance(fact, dict)
                        and fact.get("implement_passed")
                        and not fact.get("probe_failed")
                    ):
                        continue
                exercised.add(clause_id)
    return exercised


def _replan_required_clause_split(
    brief: dict[str, Any], clauses: list[dict[str, Any]]
) -> tuple[list[str], list[str]]:
    """Split the re-plan required set: (must-implement, verify-only) (#124B).

    A clause is verify-only when it is open solely because its
    verification never completed: its uncovered reasons carry no
    probe failure, no missing implementation, and no all-verifiers-
    failed signal, AND the brief carries timeout evidence (timeout
    diagnostics, a converted escalation, or an explicitly stamped
    ``verify_only_clauses`` / entry ``state == "unverified"``).
    Probe-failed clauses are always must-implement. Without timeout
    evidence the historical rule stands: everything must-implement.

    BACKLOG #135 collateral rule: a clause whose ONLY disqualifier
    is "every verification node failed", which is named by no probe,
    and which shares an in-scope verification node with another
    required clause, is verify-only — the shared verifier's failure
    is owned by the sibling that stays must-implement (the first
    such clause in frozen order for each verifier group, or any
    sibling must-implement for another reason), so the collateral
    clause's obligation is re-verification, not re-implementation.
    Task C at 99411ee runs 1/4 is why: one failing verifier stamped
    C08+C09+C10 failed; the repair declared C08 and the delta rule
    rejected the plan over collateral C09/C10.

    BACKLOG #143 Bundle 2 (diagnosis #142, item C): the collateral
    rule above trusts brief-entry fields (verify_nodes) and exact
    reasons spellings, and Task C run 2 at ba672f1 arrived in a form
    that matching does not recognise — C01-C07 stayed must-implement
    although nothing had faulted the store's implementation, so an
    honest verifies-only declaration was rejected and the honest
    implements declaration (a store.py node) was rejected as
    scope_widening. When the brief carries ``clause_system_facts``
    (stamped by the judge from the failed plan version's own clause
    declarations and node outcomes), classification is system-side:
    a required clause whose implementation node(s) all PASSed,
    which no probe failed, and whose failed verifier is shared with
    another required clause is verify-only — regardless of the
    reasons-string spelling or the entry's verify-node fields.

    BACKLOG #149 Fix A: after every pass above, a clause the
    brief's failing tests exercise is pulled back out of
    verify-only (see _failing_test_exercised_clause_ids). The
    passes above key on clause STATE, and at 470f8fa the live
    briefs carried no "failed" state at all — monolithic
    verifiers cannot attribute, so the anchor guarantee never
    engaged. Failing tests are measurements, not state: a clause
    they exercise stays must-implement regardless of entry state.

    Oscillation guard (2026-12-20): the Fix A pull-back above
    does not engage for a loader-only failing set
    (``unittest.loader._FailedTest.*``) on clauses whose facts
    show implement_passed=true and probe_failed=false -- a
    test-module loader failure (runs 35/36 at cef3965) converted
    via the tier-fallback into a must-implement obligation for
    every clause the failed verifier touched, and the honest
    verify-only delta then oscillated against #155. Those
    clauses stay verify-only; loader + implement_passed=false
    still anchors, as do real named failing tests.

    Clause-coverage clearance (2026-12-20, suite-reloc smoke
    diagnosis): the #143 facts pass only settles a clause whose
    failed verifier is shared with a sibling. A clause whose
    facts show implement_passed=true and probe_failed=false but
    whose verifier never failed -- open only as unverified, the
    C04 shape in the a6bd6a0 smoke (runs 50/51, node-5) -- met
    none of the earlier passes, stayed must-implement, and drew
    clause_coverage rejections until its policy switch blocked
    the branch. (Its facts carry no failed verifier either: a
    solo failed verifier owns the failure, #144.) Such a clause
    is verify-only for the re-plan
    under the same clearance condition the oscillation guard
    uses. The pass runs before the Fix A pull-back and the #151
    timeout door, so exercised clauses and both anchors still
    bind, and it never clears the #147 facts anchor.

    Clause-coverage clearance v2 (2026-12-20, clausecov smoke
    diagnosis): the live C04 shape at 1b89202 never met the
    clearance above -- its facts always carry NON-empty
    failed_verify_nodes (shared verify nodes that failed for
    sibling reasons), and in the blocked runs C04 was itself
    the #147 facts anchor (entry state "failed"; in run 54 no
    earlier pass even anchored it, since none of its failed
    verifiers is shared), so the eligibility set was empty in
    10/10 live briefs and the clearance converted nothing.
    One narrow exception: a clause that is the SOLE remaining
    must-implement clause, whose facts show implement_passed=
    true and probe_failed=false, and at least one of whose
    verifiers is shared with another required clause that was
    settled independently (its entry state is not "failed" --
    it is verify-only on its own, not through this anchor
    group), is verify-only for the re-plan. (In the live
    briefs the sharing verifier is node-5, failed for C01-C03
    and C04 alike in run 53, and node-4, a passing verifier
    shared by all four clauses in run 54, whose C04 failed
    verifiers node-1/node-6 verify no other clause.) The #147
    anchor's purpose is preventing an all-verify-only split
    with no anchor; here the anchor itself is the already-green
    clause and the re-plan's verify-only node re-verifies it.
    The exception does NOT engage when every clause sharing
    the anchor's failed verifiers is itself in "failed" state
    (the #147 run-4 shape: one shared verifier failed the
    whole group, so the anchor still owns a real obligation),
    and a clause whose verifiers are exclusively its own
    (no shared verifier at all) never clears (#144).

    BACKLOG #151: Fix A's anchor keys on failing tests, and a
    version that fails by TIMEOUT attributes none — run 1 of
    the #149 verification at 34121c8 timed out on its
    server-test node, briefed failing_tests [], and the split
    went all-verify-only behind a delta that implemented
    nothing. When the brief names no failing tests but carries
    the judge's non-attribution stamps (timeout diagnostics or
    a converted escalation) and the failed version left failed
    nodes, the clauses those nodes were verifying are exercised
    by the failure in the same sense: the first such clause
    (frozen order) of each failed node's verifies group anchors
    in must-implement, mirroring the #147/#135 anchor pattern,
    so the split cannot go all-verify-only after a non-clean
    version while sibling clauses keep verify-only. Briefs with
    neither stamp are untouched (the 470f8fa control shape: its
    measurements WERE attributable, and its all-verify-only
    split stands until failing tests anchor it).
    """
    required = _replan_required_clause_ids(brief, clauses)
    probe_ids = {
        str(r.get("clause_id"))
        for r in brief.get("contract_probe_failures") or []
        if isinstance(r, dict) and r.get("clause_id")
    }
    explicit = {
        str(v) for v in brief.get("verify_only_clauses") or [] if isinstance(v, str)
    }
    has_timeout = bool(
        brief.get("timeout_diagnostics")
        or brief.get("escalation_conversion")
        or explicit
    )
    entries = {
        str(e.get("id")): e
        for e in brief.get("uncovered_clauses") or []
        if isinstance(e, dict) and e.get("id")
    }
    verify_only: list[str] = []
    for clause_id in required:
        if clause_id in probe_ids:
            continue
        if clause_id in explicit:
            verify_only.append(clause_id)
            continue
        if not has_timeout:
            continue
        entry = entries.get(clause_id) or {}
        reasons = " ".join(str(r) for r in entry.get("reasons") or [])
        if (
            "no implementation node" in reasons
            or "probe" in reasons
            or "every verification node failed" in reasons
        ):
            continue
        if entry.get("state") in (None, "unverified") or "has not passed" in reasons or "never ran" in reasons or "timed out" in reasons:
            verify_only.append(clause_id)
    # BACKLOG #143 Bundle 2: system-side classification from the
    # judge-stamped clause_system_facts (see docstring). Runs before
    # the #135 collateral pass, whose anchor logic then only sees
    # clauses the facts did not already settle.
    facts_raw = brief.get("clause_system_facts")
    facts = facts_raw if isinstance(facts_raw, dict) else {}

    def _fact(cid: str) -> dict[str, Any]:
        entry = facts.get(cid)
        return entry if isinstance(entry, dict) else {}

    facts_anchored: set[str] = set()
    if facts:
        # BACKLOG #147 anchor guarantee: this pass must leave at
        # least one clause per shared failed-verifier group in the
        # must-implement set. Without an anchor, Task C run 4 at
        # e96a252 classified C08+C09+C10 ALL verify-only (shared
        # verifier node-9, implementations passed, no probe failure)
        # and the delta validator then accepted a one-node
        # verify-only plan with implements [] everywhere -- a
        # degenerate re-plan that spent budget verifying nothing
        # new. The first clause (frozen order) of each verifier
        # group anchors it, exactly as the #135 pass below anchors
        # its own groups.
        anchored_verifiers: set[str] = set()
        for clause_id in required:
            if clause_id in verify_only or clause_id in probe_ids:
                continue
            fact = _fact(clause_id)
            failed_verifiers = {
                str(n) for n in fact.get("failed_verify_nodes") or []
            }
            if (
                not fact.get("implement_passed")
                or fact.get("probe_failed")
                or not failed_verifiers
            ):
                continue
            shared = any(
                other != clause_id
                and failed_verifiers
                & {str(n) for n in _fact(other).get("verify_nodes") or []}
                for other in required
            )
            if not shared:
                continue
            # The anchor binds only FAILED clauses -- clauses an
            # IN-SCOPE verifier failed (run 4: node-9 module run,
            # state "failed"). A clause merely UNVERIFIED because
            # its only verifier was a full-suite node (out-of-scope
            # evidence, #143 run-2 shape: state "unverified") keeps
            # the #143 behaviour -- verify-only with no anchor --
            # because nothing has faulted its implementation and
            # the suite failure is not its failure at all.
            entry_state = (entries.get(clause_id) or {}).get("state")
            if entry_state != "failed":
                verify_only.append(clause_id)
            elif failed_verifiers & anchored_verifiers:
                verify_only.append(clause_id)
            else:
                anchored_verifiers |= failed_verifiers
                facts_anchored.add(clause_id)
    # BACKLOG #135 collateral pass (see docstring): sole-disqualifier
    # clauses sharing a failed verifier with a must-implement sibling.
    def _verify_nodes(cid: str) -> set[str]:
        entry = entries.get(cid) or {}
        nodes = (
            entry.get("verify_nodes")
            or entry.get("verification_nodes")
            or entry.get("verifier_nodes")
            or []
        )
        return {str(n) for n in nodes if isinstance(n, str) and n}

    def _sole_verifier_failure(cid: str) -> bool:
        entry = entries.get(cid) or {}
        raw = [str(r) for r in entry.get("reasons") or []]
        return bool(raw) and all(
            r == "every verification node failed" for r in raw
        )

    candidates = [
        cid
        for cid in required
        if cid not in verify_only
        and cid not in facts_anchored
        and cid not in probe_ids
        and _sole_verifier_failure(cid)
        and _verify_nodes(cid)
    ]
    if candidates:
        candidate_set = set(candidates)
        # Anchor: a candidate stays must-implement when no sibling
        # outside the candidate set shares its verifier and it is
        # the first candidate (frozen order) of its verifier group.
        anchored: set[str] = set()
        seen_verifiers: set[str] = set()
        non_candidates = [c for c in required if c not in candidate_set]
        for cid in candidates:
            nodes = _verify_nodes(cid)
            if any(nodes & _verify_nodes(other) for other in non_candidates):
                continue  # a true must-implement sibling owns it
            if nodes & seen_verifiers:
                continue  # an earlier candidate anchors this group
            anchored.add(cid)
            seen_verifiers |= nodes
        for cid in candidates:
            if cid not in anchored:
                verify_only.append(cid)
    # Clause-coverage clearance (2026-12-20; see docstring):
    # a clause the judge-stamped facts clear -- implementation
    # PASSed (implement_passed=true), no probe failure
    # (probe_failed=false), and no failed verifier in its facts
    # (a SOLO failed verifier owns the failure of its clause
    # and stays must-implement, per the #144 guard; a shared
    # failed verifier is the #143 pass above) -- is
    # verify-only for this re-plan
    # whether or not an earlier pass settled it. Mirrors the
    # oscillation guard clearance condition exactly. Runs
    # before the Fix A pull-back and the #151 timeout door
    # below, so a clause the failing tests exercise, or that
    # either anchor pulls back, stays must-implement; the #147
    # facts anchor (facts_anchored) is never cleared.
    if facts:
        for clause_id in required:
            if (
                clause_id in verify_only
                or clause_id in probe_ids
                or clause_id in facts_anchored
            ):
                continue
            fact = _fact(clause_id)
            if (
                fact.get("implement_passed")
                and not fact.get("probe_failed")
                and not fact.get("failed_verify_nodes")
            ):
                verify_only.append(clause_id)
        # Clause-coverage clearance v2 (2026-12-20; see
        # docstring): the sole-remaining must-implement clause
        # whose implementation is already green and which shares
        # at least one verifier (a failed one, where one is
        # shared) with an independently settled
        # (non-"failed"-state) required clause clears to
        # verify-only. This covers both live sub-shapes: run
        # 53's C04, the #147 facts anchor itself (a failed
        # verifier, node-5, shared with the settled siblings),
        # and run 54's C04, which no earlier pass anchored --
        # none of its failed verifiers is shared, but its
        # passing verifier node-4 is shared with every settled
        # sibling. Any clause that is not sole-remaining stays
        # must-implement, and a clause whose verifiers are
        # exclusively its own (no shared verifier at all) never
        # clears (#144 solo guard).
        _remaining = [c for c in required if c not in verify_only]
        if len(_remaining) == 1 and _remaining[0] not in probe_ids:
            _anchor_id = _remaining[0]
            _anchor_fact = _fact(_anchor_id)
            _anchor_failed = {
                str(n)
                for n in _anchor_fact.get("failed_verify_nodes") or []
            }
            _anchor_verifiers = _anchor_failed | {
                str(n)
                for n in _anchor_fact.get("verify_nodes") or []
            }
            _independently_shared = any(
                node
                in {
                    str(n)
                    for n in _fact(other).get("verify_nodes") or []
                }
                | {
                    str(n)
                    for n in _fact(other).get("failed_verify_nodes")
                    or []
                }
                and (entries.get(other) or {}).get("state") != "failed"
                for other in required
                if other != _anchor_id
                for node in _anchor_verifiers
            )
            if (
                _anchor_fact.get("implement_passed")
                and not _anchor_fact.get("probe_failed")
                and _independently_shared
            ):
                verify_only.append(_anchor_id)
    # BACKLOG #149 Fix A: anchor on failing tests, not clause
    # state. Task C at 470f8fa: in all 4 runs every re-plan brief
    # clause was state "unverified" (monolithic verifiers cannot
    # attribute clause state, and #147's shared_partial converted
    # failed -> unverified for the whole shared group), so every
    # pass above classified the entire required set verify-only
    # and the delta validator accepted 0-implements plans in every
    # run. When the brief names failing tests, verify-only
    # classification is unavailable for the clauses those tests
    # exercise (see _failing_test_exercised_clause_ids): a clause
    # with a measured failing test against it is an implementation
    # obligation, whatever its entry state says.
    failing_exercised = _failing_test_exercised_clause_ids(brief)
    if failing_exercised:
        verify_only = [c for c in verify_only if c not in failing_exercised]
    # BACKLOG #151: the timeout door (see docstring). Engages
    # only when Fix A cannot: no failing tests to anchor on, but
    # the brief stamps the version as a non-attributed failure
    # (timeout diagnostics or a converted escalation) and failed
    # nodes name the clauses their verification exercised.
    if not brief.get("failing_tests") and (
        brief.get("timeout_diagnostics") or brief.get("escalation_conversion")
    ):
        anchored_groups: set[frozenset[str]] = set()
        for entry in brief.get("failed_nodes") or []:
            if not isinstance(entry, dict):
                continue
            inputs = entry.get("inputs") or {}
            declaration = inputs.get("clauses") or {}
            if not isinstance(declaration, dict):
                continue
            group = frozenset(
                str(v) for v in declaration.get("verifies") or []
            )
            if not group or group in anchored_groups:
                continue
            anchored_groups.add(group)
            for clause_id in required:
                if clause_id in group and clause_id in verify_only:
                    verify_only.remove(clause_id)
                    break
    must = [c for c in required if c not in verify_only]
    return must, verify_only


def _replan_target_signature_block(
    brief: dict[str, Any],
    repo_root: str | Path | None,
    *,
    include_bodies: bool = True,
) -> str:
    """Anchored signatures + verbatim bodies for re-plan targets.

    The scoped-edit fabrications (``class Handler`` for the real
    ``class LogStreamHandler``) happen because the re-plan prompt
    never shows the target's real anchors (#124B: signature lines).
    Bundle #143 (diagnosis #142 B): signature lines alone still
    left the model reconstructing bodies from memory — most
    non-trivial search texts it emitted occurred 0 times in the
    file as it stands. So a target at or under
    REPLAN_TARGET_BODY_CAP (12 KB) now rides VERBATIM in full,
    and every search text can be copied from the actual content;
    larger targets keep the signature-lines grounding.
    """
    targets: list[str] = []
    suspect = brief.get("suspect_map") or {}
    if isinstance(suspect, dict):
        for entry in suspect.values():
            if isinstance(entry, dict):
                if isinstance(entry.get("file"), str):
                    targets.append(entry["file"])
                for mod in entry.get("modules") or []:
                    if isinstance(mod, str):
                        targets.append(mod)
    probe_suspect = brief.get("probe_suspect") or {}
    if isinstance(probe_suspect, dict) and isinstance(probe_suspect.get("file"), str):
        targets.append(probe_suspect["file"])
    root_path = resolve_repo_root(repo_root)
    lines: list[str] = []
    for target in dict.fromkeys(targets):
        try:
            text = _resolve_plan_target(target, root_path).read_text(encoding="utf-8", errors="replace")
            tree = ast.parse(text)
        except (OSError, SyntaxError, ValueError):
            continue
        sigs: list[str] = []
        for node in tree.body:
            if isinstance(node, ast.ClassDef):
                sigs.append(f"class {node.name}:")
                for sub in node.body:
                    if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        sigs.append(f"    def {sub.name}(...):")
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                sigs.append(f"def {node.name}(...):")
        if sigs:
            lines.append(f"Anchored signatures in {target} (copy search text from these lines exactly):")
            lines.extend(f"  {s}" for s in sigs[:40])
        if include_bodies and len(text) <= REPLAN_TARGET_BODY_CAP:
            lines.append(
                f"Verbatim current content of {target} "
                "(copy search text from this exactly):"
            )
            lines.append("---")
            lines.append(text)
            lines.append("---")
    return "\n".join(lines)


def _replan_required_clause_ids(
    brief: dict[str, Any], clauses: list[dict[str, Any]]
) -> list[str]:
    """The brief's open-clause set, in frozen-list order (build #7).

    The union of the judge's uncovered clauses (every clause the
    current plan version leaves unverified or failed) and the
    clause IDs in the loop-stamped probe failures — both computed
    by the system from the frozen list, never from model output.
    Intersected with the frozen list: an ID the list does not
    carry cannot be required of the delta. This set is the delta
    rule's assignment: each of these clauses must be implemented
    and verified somewhere in the re-plan.
    """
    named: set[str] = set()
    for entry in brief.get("uncovered_clauses") or []:
        if isinstance(entry, dict) and isinstance(entry.get("id"), str):
            named.add(entry["id"])
    for record in brief.get("contract_probe_failures") or []:
        if isinstance(record, dict) and isinstance(
            record.get("clause_id"), str
        ):
            named.add(record["clause_id"])
    return [
        str(clause["id"])
        for clause in clauses
        if str(clause["id"]) in named
    ]


def replan_from_brief(
    brief: dict[str, Any],
    settings: LLMSettings | None = None,
    *,
    max_repairs: int = 2,
    repo_root: str | Path | None = None,
    seed_forbidden: list[str] | None = None,
    attempt_sink: Callable[[dict[str, Any]], None] | None = None,
) -> list[PlanNode]:
    """Produce delta-plan nodes from a judge's re-plan brief (M1).

    Campaign build #9: ``attempt_sink``, when given, is installed
    as the planner attempt sink for this call (see
    planner_attempt_sink) — every re-plan skeleton and
    content-fill attempt is recorded to it as well as to stdout.
    A sink already installed by an outer scope (a run's) is
    restored on exit. The rest of this docstring is the body's.
    """
    if attempt_sink is None:
        return _replan_from_brief(
            brief,
            settings,
            max_repairs=max_repairs,
            repo_root=repo_root,
            seed_forbidden=seed_forbidden,
        )
    with planner_attempt_sink(attempt_sink):
        return _replan_from_brief(
            brief,
            settings,
            max_repairs=max_repairs,
            repo_root=repo_root,
            seed_forbidden=seed_forbidden,
        )


def _replan_from_brief(
    brief: dict[str, Any],
    settings: LLMSettings | None = None,
    *,
    max_repairs: int = 2,
    repo_root: str | Path | None = None,
    seed_forbidden: list[str] | None = None,
) -> list[PlanNode]:
    """Produce delta-plan nodes from a judge's re-plan brief (M1).

    The brief carries the unchanged goal contract, the failed measurements,
    relevant memory, and the remaining budget. The LLM's response is parsed
    and normalized exactly like an initial plan; the caller (the loop) runs
    the judge's duplicate-approach validation before accepting it.

    Campaign build #7: when the goal named a contract, the parse
    runs the DELTA clause rule (clause_mode="delta"), not the
    initial planner's full-coverage rule: every emitted node must
    declare inputs.clauses, and the brief's open clauses
    (_replan_required_clause_ids) must be implemented and verified
    within the delta. The rule runs inside this call's repair
    cycle, so a clause-blind output is re-asked with the coverage
    errors named — arm #16's wholesale terminal rejection (24
    full-coverage errors, no v2) is the failure this removes. On
    success the delta's declared coverage is written back into
    the brief under "replan_clause_coverage" (the
    rejected_approaches channel), for the loop to stamp into the
    new plan version's metadata.

    ``seed_forbidden`` (or the brief's "seed_forbidden" key, which the loop
    fills from the initial plan's metadata) carries the approaches rejected
    in initial planning into this replan call — retry #20: without it the
    replan starts with a fresh forbidden list and Flask, rejected in
    initial planning, came back as the replan's third attempt. The
    accumulated rejected-approaches list is written back into the brief
    under "rejected_approaches" so the loop can carry it into the next
    replan's seed.

    Campaign build #9: emission is two-phase, mirroring build
    #5's split in plan_task_intent. Phase 1 emits the delta
    SKELETON (structure, targets, deps, criteria, content
    intents, clause declarations — no file contents) through the
    same repair cycle, judged by build #7's delta rule at this
    phase (the rule, the anchoring facts, and the re-ask
    machinery all live in that cycle; the repair budget is
    unchanged at 2). Phase 2 fills each content-less write node
    through the shared _fill_plan_contents — the same per-node
    validators and build #8 shape-repair blocks as the initial
    planner — and the filled delta is assembled through the
    ordinary full parse under the delta rule and the contract
    pin, so the result is indistinguishable in shape from a
    single-shot re-plan output. Arm #18 is why: its re-plan had
    to rewrite server.py wholesale — not a small response — and
    the single-shot emission died at raw JSON validity before
    the delta rule could judge anything (the second arm running
    build #7 went unmeasured). The accepted emission is written
    back into the brief under "plan_emission", on the same
    write-back channel as "replan_clause_coverage".

    Campaign build #27: the brief's verbatim probe failures also
    ride this call into the prompt's clauses block and the delta
    rule's coverage errors (clause_probe_failures), so a
    probe-gated open clause is named with its probe, its failing
    flows, and the file a repair must target — arm #35's re-plan
    declared the store clauses verified-only and died on a
    coverage error that never said what implementing them meant.
    """

    index = build_repo_index(repo_root)
    context = format_repo_context(index, workspace=brief.get("workspace"))
    # Spec grounding (2026-11-23), as in plan_task_intent: a fresh
    # planning call gets the goal-named spec verbatim again — the
    # initial call's grounding does not transfer through the brief.
    specs = goal_named_specs(
        _goal_text_from_brief(brief), resolve_repo_root(repo_root), index
    )
    spec_section = ""
    if specs:
        spec_section = f"\n\n{format_spec_context(specs)}"
    # Contract clauses (campaign build #3; delta rule, build #7):
    # the frozen list is re-extracted from the same spec text (the
    # contract does not change mid-run, so the list is identical
    # to the one stamped into the accepted plan's metadata). The
    # prompt carries the re-plan block — the frozen list, the
    # per-node declaration rule, and the brief's open clauses as
    # the delta's assigned targets — and parse validates the
    # delta's declarations under the delta rule inside the repair
    # cycle (see the docstring). Build #3 judged the delta by the
    # full-coverage rule in this same slot; arm #16 measured what
    # that costs (a wholesale rejection no repair round could
    # answer, because the demand itself was the wrong shape for a
    # delta). The backstop for coverage a delta drops is
    # per-version and unchanged: the verdict gate and the next
    # brief recompute every clause's state from the new version's
    # own nodes, so a dropped clause re-opens instead of passing.
    # BACKLOG #113 Fix A: the frozen list is the one stamped into
    # the accepted plan's metadata and carried on the brief by the
    # loop — NOT a re-extraction against the current worktree. A
    # run that creates a goal-named file (v1 wrote DECISIONS.md)
    # otherwise turns a single-spec contract into a multi-spec one
    # at re-plan time and every clause id gains a stem prefix, so
    # the verdict gate (which judges the stamped bare list) finds
    # no coverage at all (#112). Fall back to re-extraction only
    # when no stamped list rides the brief.
    stamped_clauses = clauses_from_metadata(brief)
    clauses = stamped_clauses if stamped_clauses else clauses_for_specs(specs)
    required_clause_ids = _replan_required_clause_ids(brief, clauses)
    # BACKLOG #124B: split into must-implement vs verify-only; the
    # required set passed to the delta rule is unchanged, the
    # verify-only subset relaxes only the implements demand.
    _must_ids, verify_only_clause_ids = _replan_required_clause_split(brief, clauses)
    if verify_only_clause_ids:
        brief["replan_verify_only_clauses"] = list(verify_only_clause_ids)
    clauses_section = ""
    if clauses:
        clauses_section = (
            "\n\n"
            + format_replan_clauses_block(
                clauses,
                required_clause_ids,
                probe_failures=brief.get("contract_probe_failures"),
                verify_only_ids=verify_only_clause_ids,
            )
        )
    # Existing-file inventory (campaign build #4), as in
    # plan_task_intent: a re-plan writes into the same tree, and a
    # delta that scaffolds an existing file the brief never named
    # is the same loss in a later version.
    inventory_section = _existing_files_section(specs, repo_root)
    # Re-plan diagnostics (2026-11-23): the suspect map + precedence
    # block, computed from the brief's judge-stamped failing tests
    # and the files on disk. The map is stamped back into the brief
    # on the same write-back channel as rejected_approaches, so the
    # loop's delta validation can name the exercised modules in a
    # stagnation rejection. Empty for a brief without failing tests:
    # the prompt then renders exactly as before.
    diagnostics_text, suspect_map = _replan_diagnostics(
        brief,
        resolve_repo_root(repo_root),
        has_spec=bool(specs),
        spec_paths=[spec.path for spec in specs],
    )
    if suspect_map:
        brief["suspect_map"] = suspect_map
    # BACKLOG #156: the test-suspect determinations in this map
    # are the system's own judgment that a generated test is
    # defective; derive the repair-note authorization set from
    # them ({test file: recorded reason}) so parse can stamp the
    # system's repair note onto a delta confined to a judged
    # file -- the legal path run 1 at 65e6feb did not have.
    test_suspect_files = {
        str(entry["file"]): str(entry["test_suspect_reason"])
        for entry in suspect_map.values()
        if entry.get("test_suspect")
        and entry.get("file")
        and entry.get("test_suspect_reason")
    }
    diagnostics_block = f"\n\n{diagnostics_text}" if diagnostics_text else ""
    # BACKLOG #124B: anchored signature excerpts for the delta's
    # edit targets, so scoped-edit search text copies real anchors.
    _sig_block_text = _replan_target_signature_block(brief, repo_root)
    if _sig_block_text:
        diagnostics_block += "\n\n" + _sig_block_text

    shape = _route_goal_shape(_goal_text_from_brief(brief), repo_root)
    shape_block = f"\n\n{shape}" if shape else ""
    # The replan needs the node shape in front of it, not just as a
    # rejection after the fact: retry #9's replan 1 invented a
    # node/action schema and burned the budget before the shape was ever
    # named. The ROUTE GOAL shape is route-scoped; the node shape is
    # general, so it rides along on every replan.
    node_shape_block = f"\n\nNODE SHAPE — {_NODE_SHAPE_EXAMPLE}"
    seed = seed_forbidden if seed_forbidden is not None else brief.get("seed_forbidden")
    if not isinstance(seed, list):
        seed = None
    # Retry #23: the seed was empty in both replan calls because initial
    # planning had zero rejections — so the replan's first attempt was
    # the Flask plan, accepted before the seed was ever shown. Merge the
    # call-history seed with the repo-level known-bad approaches (Flask
    # + placeholder for a route goal), and put the merged seed in the
    # FIRST replan prompt too, not just in repair prompts.
    merged_seed = list(
        dict.fromkeys(
            list(seed or [])
            + _repo_forbidden_approaches(_goal_text_from_brief(brief), index)
        )
    )
    seed_block = _seed_forbidden_block(
        merged_seed, _goal_text_from_brief(brief), repo_root
    )
    # Contract pinning: the loop seeds the accepted plan's module
    # contract into the brief (plan metadata -> brief, the
    # seed_forbidden channel). A malformed value cannot occur from
    # that channel (parse wrote it normalized); if one arrives
    # anyway it is treated as no pin rather than crashing the
    # re-plan.
    pinned_contract, _pin_errors = _normalize_contract(
        brief.get("module_contract")
    )
    # Retry #22: as in plan_task_intent, the ROUTE GOAL shape goes
    # last (after the node shape and the instruction), immediately
    # before "JSON Output:" — it is the decision, not preamble. The
    # seed block goes BEFORE the shape, so the shape stays last.
    def _build_skeleton_prompt(
        prompt_brief: dict[str, Any],
        prompt_spec_section: str,
        prompt_diagnostics_block: str,
        prompt_context: str | None = None,
        prompt_inventory: str | None = None,
    ) -> str:
        # QUEUE #179: this prompt DOES carry the FIELD LENGTHS
        # paragraph, reversing the build #9 omission. The 990f481
        # batch (runs 13-18, 2026-12-16) showed why the repair-cycle
        # channel cannot reach this path: every degenerate re-plan
        # skeleton (51k-80k chars, 73-99% shingles) was a single
        # node whose hypothesis string never closed -- the model
        # expanded it into a rule-by-rule self-audit of the prompt's
        # own rule inventory -- so no field_too_long rejection ever
        # fired to carry the caps in. The initial skeleton prompt,
        # which states the caps up front, accepted at 3.1-3.2k
        # chars in the same runs. The caps text is the shared
        # _prose_caps_contract_text(), so prompt and validator
        # cannot drift.
        return (
            f"{context if prompt_context is None else prompt_context}{prompt_spec_section}{clauses_section}{inventory_section if prompt_inventory is None else prompt_inventory}\n\n{_format_brief_for_prompt(prompt_brief)}{prompt_diagnostics_block}{node_shape_block}\n\n"
            "Produce a NEW delta plan DAG for the brief above. Do NOT repeat, "
            "quote, or echo the brief — it is your input, not your output.\n"
            "\nSPLIT EMISSION (campaign build #9): emit the delta SKELETON "
            "only — no file \"content\", \"edits\", or \"anchor\" in any "
            "node; payloads are filled after acceptance. "
            "Scaffold/file_writer nodes declare inputs "
            "\"content_intent\": \"create\" (NEW file), \"edit\" "
            "(EXISTING file, scoped/anchored edits), or \"whole_file\" "
            "(rewritten whole; requires the overwrite_justification + "
            "impact-check pair). Keep file_path, depends_on, criteria, "
            "and inputs.clauses as in a full delta plan; bash nodes "
            "keep their command.\n"
            "\nFIELD LENGTHS (hard limits): keep each node's "
            f"{_prose_caps_contract_text()} -- no rule-by-rule "
            "self-audit in skeleton fields.\n"
            f"{seed_block}"
            f"{shape_block}\n\n"
            "JSON Output:"
        )

    user_prompt = _build_skeleton_prompt(brief, spec_section, diagnostics_block)
    # BACKLOG #146 (Bundle 3): skeleton prompt budget gate +
    # compaction. Diagnosis #145 run 1: the assembled skeleton
    # prompt measured ~12,070 of 12,288 window tokens (verbatim
    # target bodies + the full spec re-grounding on top of the
    # brief), leaving ~220 tokens to generate with — every attempt
    # truncated. Compact in the diagnosis's order until the
    # conservative estimate fits the budget: (1) verbatim bodies
    # -> signature lines only; (2) spec re-grounding -> the clause
    # block only (spec_section dropped; clauses_section already
    # carries the frozen list); (3) brief diagnostics -> tails.
    # The gate's outcome is stamped into the brief so a run's
    # record shows whether compaction engaged and to what level.
    _skeleton_system = replan_system_prompt()
    _estimated = _estimate_prompt_tokens(_skeleton_system, user_prompt)
    _compaction_level = 0
    if _estimated > _SKELETON_PROMPT_TOKEN_BUDGET:
        _compaction_level = 1
        _sig_compact = _replan_target_signature_block(
            brief, repo_root, include_bodies=False
        )
        _diag_compact = (
            f"\n\n{diagnostics_text}" if diagnostics_text else ""
        )
        if _sig_compact:
            _diag_compact += "\n\n" + _sig_compact
        user_prompt = _build_skeleton_prompt(brief, spec_section, _diag_compact)
        _estimated = _estimate_prompt_tokens(_skeleton_system, user_prompt)
    if _estimated > _SKELETON_PROMPT_TOKEN_BUDGET and _compaction_level == 1:
        _compaction_level = 2
        user_prompt = _build_skeleton_prompt(brief, "", _diag_compact)
        _estimated = _estimate_prompt_tokens(_skeleton_system, user_prompt)
    if _estimated > _SKELETON_PROMPT_TOKEN_BUDGET and _compaction_level == 2:
        _compaction_level = 3
        user_prompt = _build_skeleton_prompt(
            _brief_with_tail_diagnostics(brief), "", _diag_compact
        )
        _estimated = _estimate_prompt_tokens(_skeleton_system, user_prompt)
    if _estimated > _SKELETON_PROMPT_TOKEN_BUDGET and _compaction_level == 3:
        # Level 4 (extension beyond the diagnosis's three steps,
        # needed when many failing tests each carry an excerpt):
        # diagnostics rebuilt compact — names/files/modules and
        # the test-suspect verdicts, without method excerpts.
        _compaction_level = 4
        _diag_text_compact, _ = _replan_diagnostics(
            brief,
            resolve_repo_root(repo_root),
            has_spec=bool(specs),
            spec_paths=[spec.path for spec in specs],
            compact=True,
        )
        _diag_compact = (
            f"\n\n{_diag_text_compact}" if _diag_text_compact else ""
        )
        _sig_compact = _replan_target_signature_block(
            brief, repo_root, include_bodies=False
        )
        if _sig_compact:
            _diag_compact += "\n\n" + _sig_compact
        user_prompt = _build_skeleton_prompt(
            _brief_with_tail_diagnostics(brief), "", _diag_compact
        )
        _estimated = _estimate_prompt_tokens(_skeleton_system, user_prompt)
    if _estimated > _SKELETON_PROMPT_TOKEN_BUDGET and _compaction_level == 4:
        # Level 5: the repo context and existing-file inventory
        # are grounding, not the delta's assignment — drop both;
        # the brief, clauses and diagnostics carry the task.
        _compaction_level = 5
        user_prompt = _build_skeleton_prompt(
            _brief_with_tail_diagnostics(brief),
            "",
            _diag_compact,
            prompt_context="Repository context compacted by the "
            "skeleton prompt budget gate.\n",
            prompt_inventory="",
        )
        _estimated = _estimate_prompt_tokens(_skeleton_system, user_prompt)
    brief["skeleton_prompt_budget"] = {
        "estimated_tokens": _estimated,
        "budget_tokens": _SKELETON_PROMPT_TOKEN_BUDGET,
        "compaction_level": _compaction_level,
    }
    nodes, metadata = _call_llm_with_repair(
        replan_system_prompt(),
        user_prompt,
        settings,
        max_repairs=max_repairs,
        goal_text=_goal_text_from_brief(brief),
        workspace=brief.get("workspace"),
        repo_root=repo_root,
        seed_forbidden=merged_seed or None,
        pinned_contract=pinned_contract,
        clauses=clauses,
        formatter=formatter_settings_from_env(),
        skeleton=True,
        clause_mode="delta",
        clause_required=required_clause_ids if clauses else None,
        clause_probe_failures=brief.get("contract_probe_failures"),
        clause_verify_only=verify_only_clause_ids if clauses else None,
        attempt_phase="replan_skeleton",
        test_suspect_files=test_suspect_files or None,
        clause_facts=brief.get("clause_system_facts"),
        # Diagnosis Slice A.1 (2026-12-23): the brief's
        # produced_files are the run's accumulated writes -- the
        # files earlier plan versions in this run wrote and the
        # run has executed. The unittest-module completion judges
        # against them (a test file an earlier version created
        # grounds the command even when this fragment declares no
        # test file of its own: run 107 inv 2 #1).
        accumulated_written=[
            path
            for path in (brief.get("produced_files") or [])
            if isinstance(path, str)
        ]
        or None,
    )
    # Campaign build #9, phase 2 + assembly: fill each content-less
    # write node of the accepted delta skeleton with its own call
    # (the shared fill machinery — identical per-node validation
    # and shape repair to the initial planner's), then run the
    # filled delta through the ordinary full parse under the same
    # delta clause rule and the same contract pin, so the
    # assembled delta carries exactly the shape and judgments a
    # single-shot re-plan output carried. The contract pin's
    # content-level coherence checks bind here, at assembly, as
    # they do for the initial planner (build #5): a skeleton has
    # no contents for them to judge. A delta the model emitted
    # pre-filled needs neither step — its nodes were judged whole
    # at the skeleton phase. (Build #31 exception: a pre-filled
    # REPAIR node whose carried content is byte-identical to the
    # standing file is rerouted through the fill inside
    # _fill_plan_contents and DOES take both steps — standing
    # unchanged is the one pre-filled shape that was never a
    # repair at all.)
    filled = _fill_plan_contents(
        nodes,
        settings=settings,
        goal_text=_goal_text_from_brief(brief),
        repo_root=repo_root,
        clauses=clauses,
        spec_section=spec_section,
        inventory_section=inventory_section,
        attempt_phase="replan_content_fill",
    )
    if filled is not None:
        (
            filled_dicts,
            fill_attempts,
            prefilled_ids,
            prefilled_rerouted_ids,
        ) = filled
        assembled_nodes, _assembled_metadata = parse_planner_response(
            json.dumps({"nodes": filled_dicts, "metadata": {}}),
            goal_text=_goal_text_from_brief(brief),
            workspace=brief.get("workspace"),
            repo_root=repo_root,
            pinned_contract=pinned_contract,
            clauses=clauses,
            clause_mode="delta",
            clause_required=required_clause_ids if clauses else None,
            clause_probe_failures=brief.get("contract_probe_failures"),
            clause_verify_only=verify_only_clause_ids if clauses else None,
            test_suspect_files=test_suspect_files or None,
            clause_facts=brief.get("clause_system_facts"),
            # W3-S2: the assembled re-plan fragment is judged with
            # the same accumulated writes as its skeleton phase --
            # the brief's produced_files (see the
            # accumulated_written pass in this function above).
            extra_written=[
                path
                for path in (brief.get("produced_files") or [])
                if isinstance(path, str)
            ]
            or None,
        )
        _restamp_no_change_nodes(assembled_nodes, filled_dicts)
        nodes = assembled_nodes
        replan_emission: dict[str, Any] = {
            "phases": ["replan_skeleton", "replan_content_fill"],
            "content_attempts": fill_attempts,
            "prefilled": prefilled_ids,
        }
        if _chunked_emission_enabled():
            replan_emission["chunked_emission"] = {
                "atomic": True,
                "chunks": sorted(fill_attempts),
            }
        if prefilled_rerouted_ids:
            # Campaign build #31: pre-filled repair nodes this
            # delta rerouted through the fill (byte-identical
            # carried content — see _prefilled_reroute_standing).
            replan_emission["prefilled_rerouted"] = (
                prefilled_rerouted_ids
            )
        replan_no_change_ids = _no_change_node_ids(filled_dicts)
        if replan_no_change_ids:
            replan_emission["no_change_nodes"] = replan_no_change_ids
        brief["plan_emission"] = replan_emission
    brief["rejected_approaches"] = metadata.get("rejected_approaches", seed or [])
    if metadata.get("suite_gate_completions"):
        # Command-repair build (2026-12-19): the suite-gate
        # completion counter rides back on the same write-back
        # channel, so the loop can accumulate it into run_state
        # cumulatively -- stamped only on surviving plan versions,
        # a re-plan call whose delta later dies at loop level would
        # otherwise leave no counter record at all.
        brief["suite_gate_completions"] = dict(
            metadata["suite_gate_completions"]
        )
    if metadata.get("unittest_module_completions"):
        # Unittest-module delta completion (2026-12-23): the
        # counter rides back on the same write-back channel as
        # suite_gate_completions, for the same reason -- the loop
        # accumulates it into run_state cumulatively across
        # re-plan calls.
        brief["unittest_module_completions"] = dict(
            metadata["unittest_module_completions"]
        )
    if clauses:
        # Campaign build #7: the accepted delta's declared
        # coverage, written back on the rejected_approaches
        # channel — the loop stamps it into the new plan
        # version's metadata, so which clauses the delta claimed
        # to address is part of the run record.
        brief["replan_clause_coverage"] = {
            "required": required_clause_ids,
            **delta_clause_coverage(
                nodes, clauses, clause_facts=brief.get("clause_system_facts")
            ),
        }
    if metadata.get(CONTRACT_REASK_METADATA_KEY) is not None:
        brief[CONTRACT_REASK_METADATA_KEY] = metadata[
            CONTRACT_REASK_METADATA_KEY
        ]
    if metadata.get(INTENT_CORRECTIONS_METADATA_KEY):
        # Campaign build #11: the delta skeleton's deterministic
        # intent corrections (the skeleton phase parses through
        # the same parse_planner_response as the initial planner,
        # so the correction applies here identically) write back
        # on the same channel — the loop stamps them into the new
        # plan version's metadata, so a delta whose declared
        # intents the system had to correct says so in the run
        # record.
        brief["intent_corrections"] = metadata[
            INTENT_CORRECTIONS_METADATA_KEY
        ]
    # BACKLOG #167 step 4 (blocked-branch design §5): the delta's
    # declared stand-ins ride back on the same write-back channel.
    # A delta node declares a stand-in in its inputs (the
    # inputs["clauses"] precedent for planner-declared structured
    # data); the declarations are collected here so the brief the
    # judge validates — and the run store preserves — names every
    # stand-in the delta carries. The judge's completeness check
    # (validate_delta_plan) reads the brief and the nodes alike;
    # the loop stamps the record itself at acceptance.
    declared_substitutions = [
        {"node_id": node.id, "declaration": node_substitution_declaration(node)}
        for node in nodes
        if node_substitution_declaration(node) is not None
    ]
    if declared_substitutions:
        brief["substitutions"] = declared_substitutions
    if specs:
        brief[SPEC_CONTEXT_METADATA_KEY] = [
            spec.record() for spec in specs
        ]
    return nodes


_WRITE_CLAWS = ("scaffold", "file_writer")


_EXECUTOR_RESIDUE_INPUT_KEYS = (
    "exit_code",
    "stdout",
    "stderr",
    "duration_s",
    "workdir",
    "timeout_s",
)


_TRACEBACK_FRAME_RE = re.compile(r'File "(?P<path>[^"]+\.py)", line (?P<line>\d+)')


def _is_test_file_path(path: str) -> bool:
    """True when a path names a test file (BACKLOG #147).

    Test files are the generated ``test_*.py`` modules, ``*_test.py``
    modules, and anything under a ``tests/`` or ``test/`` directory.
    The local-repair seam guard keys on this: a generated test is
    evidence about the implementation, not the repair target when
    the implementation itself is implicated.
    """
    parts = [part for part in path.replace("\\", "/").split("/") if part]
    if not parts:
        return False
    base = parts[-1]
    return (
        base.startswith("test_")
        or base.endswith("_test.py")
        or "tests" in parts[:-1]
        or "test" in parts[:-1]
    )


_CODE_FENCE_RE = re.compile(r"```(?:python|py)?\n(.*?)```", re.DOTALL)
