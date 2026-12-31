"""Decomposed orchestrator Judge package (T-003).

Re-exports the public Judge types, verdict engine, diagnostics, delta guards,
command-repair helpers, replan-brief bounding, and cross-run repeat assessment.
"""

from __future__ import annotations

from .brief_bounds import (
    _BRIEF_OUTPUT_INPUT_KEYS,
    _REPLAN_FAILED_NODES_MAX_CHARS,
    _REPLAN_MEMORY_MAX_CHARS,
    _REPLAN_SUMMARY_INPUT_VALUE_CHARS,
    _REPLAN_SUMMARY_MAX_ENTRIES,
    _REPLAN_SUMMARY_TEXT_CHARS,
    _bound_failed_entries,
    _bound_memory,
    _brief_summary_entry,
    _brief_truncate_strings,
    _brief_truncate_text,
    _serialized_chars,
)
from .command_repair import (
    _UNITTEST_VALUE_FLAGS,
    _kept_command_nodes,
    _node_command,
    _unittest_target_resolves,
    _unittest_targets,
    command_repair_delta_nodes,
    command_repair_grounding_rejection,
)
from .delta_validation import (
    _UNKNOWN_CONTENT,
    _delta_declared_implements_error,
    _delta_materialized_implements_error,
    _delta_suspect_binding_error,
    _delta_test_write_error,
    _delta_test_write_no_sibling_error,
    _materialized_delta_paths,
    _node_final_content,
    _suspect_path_match,
    _tree_bytes,
)
from .diagnostics import (
    _CHECK_LABEL_CAP,
    _DIAGNOSTIC_LINE_CHARS,
    _DIAGNOSTIC_MAX_CHARS,
    _DIAGNOSTIC_TAIL_LINES,
    _FAILING_TESTS_CAP,
    _PYTEST_FAILURE_RE,
    _REGRESSION_FACTS_CAP,
    _SHELL_OPERATOR_TOKENS,
    _STDLIB_FRAME_MARKERS,
    _TRACEBACK_FRAME_RE_J,
    _UNITTEST_BARE_FAILURE_RE,
    _UNITTEST_FAILURE_RE,
    _VERBOSE_TEST_LINE_RE,
    _diagnostic_fingerprint,
    _failing_test_definition_hashes,
    _failing_test_ids,
    _failure_diagnostics,
    _hanging_test,
    _is_environment_failure,
    _is_implementation_frame,
    _is_test_path_j,
    _is_timeout,
    _is_unmeasurable,
    _named_tests_in_output,
    _node_output_text,
    _test_file_from_test_id_j,
    _test_id_class_and_method,
    _unittest_invocation,
    _varied_timeout_retry_command,
    check_states,
    implementation_traceback,
    regressed_checks,
    timeout_diagnostics,
)
from .engine import Judge
from .repeat import RepeatAssessment, assess_approach_repeat
from .types import (
    BranchDecision,
    BranchDecisionSet,
    Decision,
    JudgeDecision,
    ProgressTracker,
)

__all__ = [
    "BranchDecision",
    "BranchDecisionSet",
    "Decision",
    "Judge",
    "JudgeDecision",
    "ProgressTracker",
    "RepeatAssessment",
    "assess_approach_repeat",
    "check_states",
    "command_repair_delta_nodes",
    "command_repair_grounding_rejection",
    "implementation_traceback",
    "regressed_checks",
    "timeout_diagnostics",
]
