"""The 47 gates in scope (design section 2), enumerated from the code.

Each entry names the gate's file/symbol (the changed-file -> gate map
of design section 4.1 is mechanical from the ``file`` field), the
adapter that exercises its deterministic seam, and -- for validator
gates -- the PlanError codes that belong to it. Cliff-severity gates
carry ``cliff=True`` (design 2.3: double the invalid fixture minimum;
design 4.4: any single new cliff false-accept is a regression).
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Gate:
    gate_id: str
    title: str
    file: str
    symbol: str
    adapter: str
    codes: tuple[str, ...] = ()
    cliff: bool = False
    has_threshold: bool = False


_PLAN = "freetalon/orchestrator/planner.py"
_CC = "freetalon/orchestrator/contract_clauses.py"
_MEASURE = "freetalon/orchestrator/measure.py"
_JUDGE = "freetalon/orchestrator/judge.py"
_GROUND = "freetalon/orchestrator/grounding.py"
_CRITIC = "freetalon/orchestrator/critic.py"

# adapter "collect": run planner._collect_plan_error_records over the
# fixture's plan nodes; the gate rejects iff one of its codes appears.
GATES: tuple[Gate, ...] = (
    Gate("PV-01", "Node schema", _PLAN, "planner.py:_validate_raw_nodes", "raw_nodes_schema", ("node_schema",)),
    Gate("PV-02", "Structural: duplicate ids / dependencies", _PLAN, "planner.py:normalize_plan_nodes", "normalize", ("duplicate_node_ids", "dependency_cycle", "self_dependency", "unknown_dependency")),
    Gate("PV-03", "Duplicate JSON keys", _PLAN, "planner.py:_duplicate_key_errors", "duplicate_keys", ("duplicate_keys",)),
    Gate("PV-04", "Unknown claw / tool assignment", _PLAN, "planner.py:_claw_error", "collect", ("unknown_claw",)),
    Gate("PV-05", "Criterion usability", _PLAN, "planner.py:_criteria_errors", "collect", ("criteria", "criterion", "unusable_criterion", "hardcoded_measured")),
    Gate("PV-06", "Command validity", _PLAN, "planner.py:_command_errors", "collect", ("command", "prose_command", "bash_interpreter")),
    Gate("PV-07", "Duplicate code", _PLAN, "_collect_plan_error_records code=duplicate_code", "collect", ("duplicate_code",)),
    Gate("PV-08", "Unwritten-file references", _PLAN, "planner.py:_unwritten_file_errors", "collect", ("unwritten_file",)),
    Gate("PV-09", "Missing target", _PLAN, "planner.py:_missing_target_errors", "collect", ("missing_target",)),
    Gate("PV-10", "Missing directory", _PLAN, "planner.py:_missing_directory_errors", "collect", ("missing_directory",)),
    Gate("PV-11", "Wrong location / framework misuse", _PLAN, "planner.py:_wrong_location_errors", "collect", ("wrong_location", "framework")),
    Gate("PV-12", "Temp-write discipline", _PLAN, "planner.py:_tmp_write_errors", "collect", ("tmp_write",)),
    Gate("PV-13", "Placeholder scaffold", _PLAN, "planner.py:_placeholder_scaffold_errors", "collect", ("placeholder_scaffold", "placeholder_stub")),
    Gate("PV-14", "Placeholder bash", _PLAN, "planner.py:_placeholder_bash_errors", "collect", ("placeholder_bash",)),
    Gate("PV-15", "Placeholder values / ellipsis", _PLAN, "planner.py:_placeholder_value_errors", "collect", ("placeholder_value",)),
    Gate("PV-16", "Stub-only module", _PLAN, "planner.py:_stub_only_module_errors", "collect", ("stub_only_module",)),
    Gate("PV-17", "Elision", _PLAN, "planner.py:_elision_errors", "collect", ("elision",)),
    Gate("PV-18", "Static stand-in", _PLAN, "planner.py:_static_standin_errors", "collect", ("static_standin",)),
    Gate("PV-19", "Code append", _PLAN, "planner.py:_code_append_errors", "collect", ("code_append",)),
    Gate("PV-20", "Scaffold parse / overwrite", _PLAN, "planner.py:_scaffold_parse_errors", "collect", ("scaffold_parse", "scaffold_overwrite", "scaffold_unparseable_binding")),
    Gate("PV-21", "Sed no-op", _PLAN, "planner.py:_sed_noop_errors", "collect", ("sed_noop",)),
    Gate("PV-22", "Sed ban (sed -i on .py)", _PLAN, "planner.py:_sed_ban_errors", "collect", ("sed_ban",), cliff=True),
    Gate("PV-23", "Suite-criterion command", _PLAN, "planner.py:_suite_criterion_command_errors", "collect", ("suite_criterion_command",)),
    Gate("PV-24", "Prose bounds", _PLAN, "planner.py:_prose_length_errors", "collect", ("field_too_long", "repetition_loop"), has_threshold=True),
    Gate("PV-25", "Route engagement", _PLAN, "planner.py:_route_engagement_errors", "collect", ("route_engagement",)),
    Gate("PV-26", "Plan-node grounding", _PLAN, "planner.py:_grounding_error", "collect", ("grounding",)),
    Gate("PV-27", "Module-contract coherence", _PLAN, "planner.py:_contract_error_records", "collect", ("contract_missing", "contract_changed", "contract_incoherence", "contract_shape")),
    Gate("PV-28", "Clause coverage (full + delta)", _CC, "contract_clauses.py:clause_coverage_errors", "clause_coverage", ("clause_coverage",)),
    Gate("PV-29", "Gated authorship", _PLAN, "planner.py:_skeleton_intent_errors", "collect", ("skeleton_intent", "whole_file_modify", "suite_placement")),
    Gate("PV-30", "Fill-phase candidate validity / no-change", _PLAN, "planner.py:_filled_candidate_errors", "filled_candidate", ("no_change",)),
    Gate("PV-31", "Fill-phase method surface + import grounding", _PLAN, "planner.py:_fill_method_surface_errors", "fill_surface", ("method_surface",)),
    Gate("PV-32", "Grounding module", _GROUND, "grounding.py:edit_grounding_violations", "grounding_module", ()),
    Gate("EJ-01", "exit_code criterion", _MEASURE, "measure.py:_eval_exit_code", "criterion", (), has_threshold=True),
    Gate("EJ-02", "file_exists criterion", _MEASURE, "measure.py:_eval_file_exists", "criterion", ()),
    Gate("EJ-03", "file_matches criterion", _MEASURE, "measure.py:_eval_file_matches", "criterion", ()),
    Gate("EJ-04", "metric criterion (incl. exact ==)", _MEASURE, "measure.py:_eval_metric/_compare", "criterion", (), has_threshold=True),
    Gate("EJ-05", "tests_pass criterion", _MEASURE, "measure.py:_eval_tests_pass", "criterion", ()),
    Gate("EJ-06", "custom_check criterion", _MEASURE, "measure.py:_eval_custom_check", "criterion", ()),
    Gate("EJ-07", "Node verdict aggregation", _MEASURE, "measure.py:measure_node", "measure_node", (), cliff=True),
    Gate("EJ-08", "Contract probes", _CC, "contract_clauses.py:run_contract_probes", "contract_probes", ()),
    Gate("EJ-09", "Clause states / uncovered clauses", _CC, "contract_clauses.py:clause_states", "clause_states", ()),
    Gate("EJ-10", "Judge decision classification", _JUDGE, "judge.py:Judge.decide", "judge_decide", ()),
    Gate("EJ-11", "Check-state tracking + regression detection", _JUDGE, "judge.py:check_states/regressed_checks", "check_states", ()),
    Gate("EJ-12", "Delta-plan repeat gate (in-run)", _JUDGE, "judge.py:Judge.validate_delta_plan", "delta_repeat", (), cliff=True),
    Gate("EJ-13", "Cross-run repeat substance check", _JUDGE, "judge.py:assess_approach_repeat", "approach_repeat", (), cliff=True),
    Gate("EJ-14", "Stagnation gate", _JUDGE, "judge.py:Judge._stagnation_gate_error", "stagnation", ()),
    Gate("EJ-15", "Critic deterministic hollow-evidence seam", _CRITIC, "critic.py:deterministic_hollow_evidence", "hollow_evidence", ()),
)

GATES_BY_ID = {g.gate_id: g for g in GATES}

# Design 2.3 fixture minimums.
MIN_VALID = 3
MIN_INVALID = 3
MIN_MUTATIONS = 5
MIN_SURFACE_NOISE = 1


def minimums(gate: Gate) -> tuple[int, int, int]:
    """(min valid, min invalid, min mutations) for a gate."""
    invalid = MIN_INVALID * 2 if gate.cliff else MIN_INVALID
    return (MIN_VALID, invalid, MIN_MUTATIONS)


def gates_for_changed_file(path: str) -> list[str]:
    """Design 4.1: changed-file -> affected-gates map (mechanical)."""
    return [g.gate_id for g in GATES if g.file == path]
